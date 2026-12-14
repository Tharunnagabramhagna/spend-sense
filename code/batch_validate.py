"""Validate a bounded batch and capture its decision and model traces."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import csv
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import time

from creative_approval import CreativeApprover, IMAGE_TYPES, MANDATORY_REQUEST, VIDEO_TYPES, _applicable_notes
from evaluation.sample_audit import Evidence, audit_plan
from main import CSV_FIELDS, ROOT, build_plan, write_sample


REQUEST_FILES = {"sample": "sample_marketing_requests.csv", "scored": "marketing_requests.csv"}


def select_requests(path, case_ids):
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    requests = {row["case_id"]: row for row in rows}
    if "" in requests or len(requests) != len(rows):
        raise ValueError("Request case IDs must be present and unique.")
    if len(set(case_ids)) != len(case_ids):
        raise ValueError("Select each case once.")
    unknown = set(case_ids) - requests.keys()
    if unknown:
        raise ValueError(f"Unknown case IDs in {path.name}: {', '.join(sorted(unknown))}")
    selected = [requests[case_id] for case_id in case_ids] if case_ids else rows
    if not selected:
        raise ValueError("Select at least one request.")
    return selected


def count_creative_metadata(data_dir, requests):
    by_case = {row["case_id"]: row for row in requests}
    mandatory_cases = set()
    cases_with_call_candidates = set()
    candidates = Counter()
    preflight_holds = Counter()
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for table in ("case_scopes", "delivery_report", "ads", "ad_limits"):
            uri = (data_dir / f"{table}.sqlite").resolve().as_uri() + "?mode=ro"
            db.execute(f"ATTACH DATABASE ? AS {table}", (uri,))
        limits = defaultdict(list)
        for note in db.execute("SELECT * FROM ad_limits"):
            limits[note["scope_id"], note["ad_id"]].append(note)
        for row in db.execute("""
            SELECT s.case_id, s.scope_id, a.ad_id, a.campaign_id, a.media_path, d.delivery_date
            FROM case_scopes s JOIN delivery_report d USING (scope_id) JOIN ads a USING (ad_id)
            WHERE s.eligible = 1 AND a.ad_source = 'campaign'
        """):
            request = by_case.get(row["case_id"])
            if (request is None or row["campaign_id"] != request["campaign_id"]
                    or row["delivery_date"] > request["as_of"]):
                continue
            notes = _applicable_notes(limits[row["scope_id"], row["ad_id"]], request["as_of"])
            if not notes and not MANDATORY_REQUEST.search(request["question"]):
                continue
            mandatory_cases.add(row["case_id"])
            if not notes:
                preflight_holds["missing_cutoff_note"] += 1
            elif len({note["reason"] for note in notes}) > 1:
                preflight_holds["conflicting_cutoff_notes"] += 1
            elif not row["media_path"] or not (data_dir / row["media_path"]).is_file():
                preflight_holds["missing_asset"] += 1
            elif re.search(r"\bonly cleared render .{0,120}top\s+\d+(?:\.\d+)?%|\bapproved placement crop\b",
                           notes[0]["reason"], re.I):
                preflight_holds["crop_only"] += 1
            else:
                extension = Path(row["media_path"]).suffix.casefold()
                if extension in IMAGE_TYPES or extension in VIDEO_TYPES:
                    candidates["image" if extension in IMAGE_TYPES else "video"] += 1
                    cases_with_call_candidates.add(row["case_id"])
                else:
                    preflight_holds["unsupported_asset"] += 1
    opening_cases = {row["case_id"] for row in requests
                     if "opening" in row["question"].casefold() and "test" in row["question"].casefold()}
    return {
        "requests": len(requests), "mandatory_review_requests": len(mandatory_cases),
        "requests_with_potential_calls": len(cases_with_call_candidates),
        "potential_mandatory_calls": dict(candidates), "preflight_holds": dict(preflight_holds),
        "opening_test_requests": len(opening_cases), "requests_with_either_signal": len(mandatory_cases | opening_cases),
    }


def plan_findings(plan, request):
    if set(plan) != set(CSV_FIELDS) or plan.get("case_id") != request["case_id"]:
        return ["Output fields or case ID do not match the request contract."]
    for field in CSV_FIELDS:
        if field.endswith("_json"):
            values = plan[field]
            if not isinstance(values, list) or any(not isinstance(value, dict) for value in values):
                return [f"{field} must be an array of objects."]
    try:
        spend = [Decimal(str(item["allocation_usd"])) for item in plan["allocations_json"]]
        unallocated = Decimal(str(plan["unallocated_budget_usd"]))
        budget = Decimal(request["budget_usd"])
    except (InvalidOperation, KeyError):
        return ["Allocation, unallocated budget, or request budget is invalid."]
    if (not all(amount.is_finite() and amount > 0 for amount in spend)
            or not unallocated.is_finite() or unallocated < 0
            or not budget.is_finite() or sum(spend) + unallocated != budget):
        return ["Allocation and unallocated budget do not reconcile to the request budget."]
    try:
        json.dumps(plan, allow_nan=False)
    except (TypeError, ValueError):
        return ["The plan contains data that cannot be represented as JSON."]
    return []


def read_new_events(path, offset):
    events = []
    invalid = 0
    with path.open("rb") as source:
        source.seek(offset)
        for line in source:
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("Trace event must be an object.")
            except (UnicodeError, ValueError):
                invalid += 1
                continue
            events.append(event)
        return events, source.tell(), invalid


def model_totals(events):
    models = {}
    for event in events:
        name = event.get("model")
        if not isinstance(name, str) or not name:
            name = "unknown"
        model = models.setdefault(name, {
            "calls": 0, "unverified": 0, "calls_with_usage": 0, "elapsed_seconds": 0.0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        })
        model["calls"] += 1
        model["unverified"] += event.get("decision") not in ("match", "mismatch")
        seconds = event.get("elapsed_seconds")
        if type(seconds) in (int, float) and seconds >= 0:
            model["elapsed_seconds"] += seconds
        usage = event.get("usage")
        if isinstance(usage, dict):
            counts = {
                "prompt_tokens": usage.get("prompt_tokens", usage.get("input_tokens")),
                "completion_tokens": usage.get("completion_tokens", usage.get("output_tokens")),
                "total_tokens": usage.get("total_tokens"),
            }
            if counts["total_tokens"] is None and all(type(counts[key]) is int for key in
                                                      ("prompt_tokens", "completion_tokens")):
                counts["total_tokens"] = counts["prompt_tokens"] + counts["completion_tokens"]
            counts = {key: value for key, value in counts.items() if type(value) is int and value >= 0}
            if counts:
                model["calls_with_usage"] += 1
                for key, value in counts.items():
                    model[key] += value
    for model in models.values():
        model["elapsed_seconds"] = round(model["elapsed_seconds"], 3)
    return models


def vision_findings(plan, events, case_id, invalid):
    findings = []
    if invalid:
        findings.append(f"Vision trace has {invalid} unreadable record(s).")
    for event in events:
        if event.get("case_id") != case_id:
            findings.append("Out-of-scope case in the vision trace.")
        elif event.get("decision") not in ("match", "mismatch"):
            reason = event.get("reason") or "No verified model disposition."
            findings.append(f"Vision unverified for {event.get('ad_id')} ({event.get('source_id')}) — {reason}")
    for row in plan.get("decision_metrics_json", []):
        approval = row.get("creative_approval") or {}
        if approval.get("decision") == "unknown":
            reason = approval.get("reason") or "No verified artwork clearance."
            findings.append(f"Artwork clearance unverified for {row.get('ad_variant_id')} — {reason}")
        if row.get("pooling_status") == "unverified":
            findings.append(f"Arm pooling unverified for {row.get('ad_variant_id')}.")
    return findings


def publish_csv(path, plans):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as temp:
        draft = Path(temp.name)
    try:
        write_sample(draft, plans)
        draft.replace(path)
    finally:
        draft.unlink(missing_ok=True)


def write_reports(trace_dir, summary):
    lines = ["# Per-case evaluator results", ""]
    with (trace_dir / "verdicts.jsonl").open(encoding="utf-8") as verdicts:
        for line in verdicts:
            row = json.loads(line)
            detail = " ".join(row["findings"]) or "All configured checks passed."
            lines.append(f"- `{row['case_id']}` **{row['verdict']}** — {detail}")
    (trace_dir / "evaluation.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    requested = summary["requests"]
    models = summary["models"]
    observed_tokens = sum(row["total_tokens"] for row in models.values())
    usage = ["# Model usage", "", f"Requests processed: {requested}",
             f"Elapsed wall time: {summary['elapsed_seconds']} seconds", f"Reported total tokens: {observed_tokens}",
             f"Reported tokens per request: {observed_tokens / requested:.2f}",
             "Missing usage is excluded from token totals. Local Ollama has no metered API charge. "
             "Local computing cost is unmeasured.", ""]
    for model, data in models.items():
        usage.extend([f"## {model}", "", *(f"- {key}: {value}" for key, value in data.items()), ""])
    (trace_dir / "usage_report.md").write_text("\n".join(usage) + "\n", encoding="utf-8")


def run_batch(data_dir, request_file, case_ids, output_path, trace_dir, *, audit_sources=False):
    requests = select_requests(data_dir / request_file, case_ids)
    trace_dir.mkdir(parents=True, exist_ok=False)
    creative_path = trace_dir / "creative.jsonl"
    creative_path.touch()
    approver = CreativeApprover.from_env(creative_path)
    evidence = Evidence(data_dir) if audit_sources else None
    started = time.monotonic()
    counts = Counter()
    plans = []
    all_events = []
    offset = 0
    with (trace_dir / "verdicts.jsonl").open("x", encoding="utf-8", newline="\n") as verdicts:
        for request in requests:
            case_id = request["case_id"]
            case_started = time.monotonic()
            try:
                plan = build_plan(data_dir, case_id, request_file=request_file, creative_approver=approver)
                issues = plan_findings(plan, request)
                if evidence is not None and not issues:
                    issues.extend(audit_plan(plan, request, evidence)["issues"])
            except Exception as error:
                plan = {}
                issues = [f"Planning failed ({type(error).__name__}): {error}"]
            events, offset, invalid = read_new_events(creative_path, offset)
            all_events.extend(events)
            needs_review = vision_findings(plan if not issues else {}, events, case_id, invalid)
            verdict = "failed" if issues else "needs_review" if needs_review else "passed"
            counts[verdict] += 1
            if not issues:
                plans.append(plan)
            verdicts.write(json.dumps({
                "case_id": case_id, "as_of": request["as_of"], "verdict": verdict,
                "elapsed_seconds": round(time.monotonic() - case_started, 3),
                "findings": issues + needs_review, "models": model_totals(events),
            }, ensure_ascii=False) + "\n")
            verdicts.flush()
    published = len(plans) == len(requests)
    if published:
        publish_csv(output_path, plans)
    csv_hash = None
    if published:
        with output_path.open("rb") as output:
            csv_hash = file_digest(output, "sha256").hexdigest()
    summary = {
        "requests": len(requests), "passed": counts["passed"], "needs_review": counts["needs_review"],
        "failed": counts["failed"], "elapsed_seconds": round(time.monotonic() - started, 3),
        "verdict_checks": ["schema", "case_id", "budget_reconciliation", "vision_runtime"]
                          + (["cutoff_evidence", "source_metrics", "allocation_authorization"] if evidence else []),
        "csv": str(output_path) if published else None, "csv_sha256": csv_hash, "models": model_totals(all_events),
    }
    write_reports(trace_dir, summary)
    (trace_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", choices=REQUEST_FILES, default="sample")
    parser.add_argument("--count-creative", action="store_true", help="Count creative signals from metadata without planning.")
    parser.add_argument("--all-scored", action="store_true", help="Authorize planning every scored request.")
    parser.add_argument("--output", type=Path, help="Separate ignored CSV at the repository root.")
    parser.add_argument("--trace-dir", type=Path, help="Fresh directory under the repository's traces directory.")
    parser.add_argument("case_ids", nargs="*")
    args = parser.parse_args()
    data_dir = ROOT / "dataset"
    request_file = REQUEST_FILES[args.requests]
    if args.count_creative:
        try:
            requests = select_requests(data_dir / request_file, args.case_ids)
            print(json.dumps(count_creative_metadata(data_dir, requests), indent=2))
        except (ValueError, OSError, sqlite3.Error) as error:
            parser.error(str(error))
        return 0
    if args.all_scored and (args.requests != "scored" or args.case_ids):
        parser.error("Use --all-scored with --requests scored and no case IDs.")
    if args.requests == "scored" and not (args.case_ids or args.all_scored):
        parser.error("Provide explicit case IDs or --all-scored.")
    if args.output is None or args.trace_dir is None:
        parser.error("Provide --output and --trace-dir to validate a batch.")
    output_path = args.output.resolve()
    if (output_path.parent != ROOT or output_path.suffix.casefold() != ".csv"
            or output_path.name.casefold() == "output.csv"):
        parser.error("Use a separate ignored CSV at the repository root.")
    trace_dir = args.trace_dir.resolve()
    if trace_dir == ROOT / "traces" or not trace_dir.is_relative_to(ROOT / "traces"):
        parser.error("Use a fresh directory under traces/.")
    try:
        if args.all_scored and len(select_requests(data_dir / request_file, ())) != 500:
            parser.error("The scored input must contain 500 unique IDs.")
        summary = run_batch(data_dir, request_file, args.case_ids, output_path, trace_dir, audit_sources=True)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 2 if summary["failed"] or summary["needs_review"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
