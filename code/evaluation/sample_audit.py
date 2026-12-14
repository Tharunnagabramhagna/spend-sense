"""Audit a generated sample CSV using read-only evidence and optional worked answers."""

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
if not __package__:
    sys.path.insert(0, str(ROOT / "code"))

from decision_gates import clean_routing_gate, documented_disjoint_arm, requires_clean_routing
from creative_approval import MANDATORY_REQUEST, _applicable_notes, catalog_format_mismatch
from objectives import booking_mode, project_booking, signed_booking
from secondary_bounds import apply_pending_secondary_bounds

CSV_FIELDS = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)
DATA_TABLES = {
    "ads": ("ads", "ad_id"),
    "case_scopes": ("case_scopes", "scope_id"),
    "delivery_report": ("delivery_report", "delivery_id"),
    "outcome_reports": ("outcome_reports", "report_id"),
    "secondary_reports": ("secondary_reports", "report_id"),
    "ad_limits": ("ad_limits", "limit_id"),
    "ab_tests": ("ab_tests", "comparison_id"),
    "video_segment_metrics": ("video_segment_metrics", "segment_report_id"),
}
STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        return tuple(reader.fieldnames or ()), list(reader)


def number(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("expected a finite number")
    return result


def money(value):
    result = number(value)
    if result != result.quantize(Decimal("0.01")):
        raise ValueError("expected a currency amount in cents")
    return result


def decode_row(row):
    if None in row or any(row.get(column) is None for column in CSV_FIELDS):
        raise ValueError("incorrect number of CSV cells")
    result = dict(row)
    for column in CSV_FIELDS:
        if not column.endswith("_json"):
            continue
        payload = json.loads(row[column], parse_float=Decimal)
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ValueError(f"{column} must be a JSON array of objects")
        result[column] = payload
    result["unallocated_budget_usd"] = money(row["unallocated_budget_usd"])
    if not result["rationale"].strip():
        raise ValueError("missing rationale")
    return result


class Evidence:
    """Index the supplied source records without mutating the store or opening worked answers."""

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).resolve()
        self.records = defaultdict(list)
        self.deliveries = defaultdict(list)
        self.case_deliveries = defaultdict(list)
        self.outcomes = defaultdict(list)
        self.secondary = defaultdict(list)
        self.limits = defaultdict(list)
        self.assignments = defaultdict(list)
        self.media = set()
        for file, (table, source_key) in DATA_TABLES.items():
            uri = (self.data_dir / f"{file}.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                db.row_factory = sqlite3.Row
                for row in db.execute(f"SELECT * FROM {table}"):
                    record = dict(row)
                    self.records[record[source_key]].append(record)
                    if file == "delivery_report":
                        self.deliveries[(row["scope_id"], row["ad_id"])].append(record)
                        scope = self.records[row["scope_id"]][0]
                        if scope["eligible"]:
                            self.case_deliveries[scope["case_id"]].append(record)
                    elif file == "outcome_reports" and row["stage"] == "outcome":
                        self.outcomes[(row["delivery_id"], row["event"])].append(record)
                    elif file == "secondary_reports":
                        self.secondary[(row["delivery_id"], row["metric"])].append(record)
                    elif file == "ad_limits":
                        self.limits[(row["scope_id"], row["ad_id"])].append(record)
                    elif file == "ab_tests":
                        self.assignments[row["delivery_id"]].append(record)
                    elif file == "ads" and row["media_path"]:
                        self.media.add(row["media_path"])
        self.sample_ids = {row["case_id"] for row in read_csv(self.data_dir / "sample_marketing_requests.csv")[1]}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def at_cutoff(self, record, as_of):
        return all(not record.get(field) or record[field] <= as_of
                   for field in ("delivery_date", "reported_on", "effective_on"))

    def newest(self, records, as_of):
        return max((record for record in records if self.at_cutoff(record, as_of)),
                   key=lambda record: record["reported_on"], default=None)

    def approval_limits(self, key, as_of):
        return [record for record in self.limits[key] if self.at_cutoff(record, as_of)]

    def cite(self, source_id, request):
        if source_id == request["case_id"] or source_id == request["campaign_id"]:
            return None
        if source_id in self.media:
            return None if (self.data_dir / source_id).is_file() else f"missing media {source_id}"
        records = self.records.get(source_id)
        if not records:
            return f"unknown source {source_id}"
        visible = False
        for record in records:
            if not self.at_cutoff(record, request["as_of"]):
                continue
            delivery_id = record.get("delivery_id")
            if delivery_id and delivery_id != source_id and self.records.get(delivery_id):
                delivery = self.records[delivery_id][0]
                if not self.at_cutoff(delivery, request["as_of"]):
                    continue
            else:
                delivery = record
            scope_id = delivery.get("scope_id")
            if scope_id and self.records.get(scope_id):
                scope_case = self.records[scope_id][0]["case_id"]
                if scope_case not in (request["case_id"], None):
                    continue
            visible = True
        return None if visible else f"source {source_id} is outside the request scope or cutoff"


def key_for(item):
    return item["scope"]["scope_id"], item["ad_variant_id"]


def measured_value(record, as_of, *fields):
    if record is None:
        return None, "unavailable"
    if record.get("settles_on") and record["settles_on"] > as_of:
        return None, "pending"
    if any(record.get(field) is None for field in fields):
        return None, "unavailable"
    return tuple(record[field] for field in fields), "confirmed"


def meets_limit(value, rule, limit):
    if rule == "<=":
        return value <= limit
    if rule == ">=":
        return value >= limit
    if rule == "<":
        return value < limit
    if rule == ">":
        return value > limit
    if rule in ("=", "=="):
        return value == limit
    raise ValueError(f"unknown secondary operator {rule}")


def metrics_from_sources(evidence, delivery, request):
    as_of = request["as_of"]
    delivery_id = delivery["delivery_id"]
    outcome = evidence.newest(evidence.outcomes[(delivery_id, request["success_event"])], as_of)
    secondary = evidence.newest(evidence.secondary[(delivery_id, request["secondary_metric"])], as_of)
    count, primary_status = measured_value(outcome, as_of, "count")
    counts, secondary_status = measured_value(secondary, as_of, "numerator", "denominator")
    observed_value = None
    if count is not None:
        count = count[0]
        if request["objective"] == "max_confirmed_outcomes":
            observed_value = Decimal(count)
        elif request["objective"] == "cost_per_outcome" and count > 0:
            observed_value = number(delivery["spend_usd"]) / count
        elif request["objective"] == "net_value" and request["outcome_value_usd"]:
            contribution = number(request["outcome_value_usd"]) - number(request["incentive_cost_usd"] or 0)
            observed_value = count * contribution - number(delivery["spend_usd"])
        else:
            primary_status = "unavailable"
    rate, passes = None, None
    if counts is not None:
        numerator, denominator = counts
        if denominator:
            rate = Decimal(numerator * 100) / denominator
            passes = meets_limit(rate, request["secondary_operator"], number(request["secondary_limit_pct"]))
        else:
            secondary_status = "unavailable"
    return delivery_id, outcome, secondary, count, observed_value, primary_status, rate, secondary_status, passes


def matches_reported(value, actual):
    if value is None:
        return actual is None
    return actual is not None and abs(value - number(actual)) <= Decimal("0.005")


def same_backed_metrics(metric, request, delivery, sourced):
    _, _, _, count, value, status, rate, rate_status, passes = sourced
    if metric.get("spend_usd") is not None and number(metric["spend_usd"]) != number(delivery["spend_usd"]):
        return False
    if "qualifying_outcomes" in metric and metric["qualifying_outcomes"] != count:
        return False
    primary, secondary = metric["primary"], metric["secondary"]
    if request["objective"] != "net_value" or request["outcome_value_usd"]:
        if primary["status"] != status or not matches_reported(value, primary["value"]):
            return False
    return (secondary["status"] == rate_status and matches_reported(rate, secondary["value"])
            and (secondary.get("bounds") or secondary["meets_limit"] is passes))


def pooled_metrics(evidence, deliveries, request):
    ids = {row["delivery_id"] for row in deliveries}
    groups = defaultdict(list)
    for delivery_id in ids:
        for row in evidence.assignments[delivery_id]:
            if evidence.at_cutoff(row, request["as_of"]):
                groups[row["comparison_id"], row["arm_id"]].append(row)
    if sum({row["delivery_id"] for row in group} == ids and documented_disjoint_arm(group)
           for group in groups.values()) != 1:
        raise ValueError("missing a unique, documented disjoint arm")
    rows = [metrics_from_sources(evidence, delivery, request) for delivery in deliveries]
    if not all(row[5] == row[7] == "confirmed" for row in rows):
        raise ValueError("pooled arm has an unsettled source")
    spend = sum(number(delivery["spend_usd"]) for delivery in deliveries)
    count = sum(row[3] for row in rows)
    rate = Decimal(sum(row[2]["numerator"] for row in rows) * 100) / sum(row[2]["denominator"] for row in rows)
    objective = request["objective"]
    if objective == "cost_per_outcome":
        value = spend / count
    elif objective == "max_confirmed_outcomes":
        value = Decimal(count)
    else:
        value = sum(row[4] for row in rows)
    backed = (None, None, None, count, value, "confirmed", rate, "confirmed",
              meets_limit(rate, request["secondary_operator"], number(request["secondary_limit_pct"])))
    required = ids | {row["report_id"] for sourced in rows for row in sourced[1:3]}
    return {"spend_usd": spend}, backed, required


def metric_contract(metric, request):
    primary, secondary = metric["primary"], metric["secondary"]
    for value, name in ((primary, request["objective"]), (secondary, request["secondary_metric"])):
        if value["name"] != name or value["status"] not in STATUSES or not value["unit"]:
            return False
        if value["status"] in ("pending", "unavailable") and value["value"] is not None:
            return False
        if value["status"] == "confirmed" and value["value"] is None:
            return False
    return (secondary["operator"] == request["secondary_operator"]
            and number(secondary["limit"]) == number(request["secondary_limit_pct"])
            and (secondary["meets_limit"] is None or type(secondary["meets_limit"]) is bool))


def audit_plan(plan, request, evidence):
    """Check one plan against cutoff-visible inputs. Supports sample and selected scored requests."""
    issues, warnings = [], []
    if plan.get("case_id") != request["case_id"]:
        issues.append("plan case ID does not match the request")
    ids = set()
    for entry in plan["evidence_refs_json"]:
        source_id = entry.get("source_id")
        if not isinstance(source_id, str) or not isinstance(entry.get("detail"), str) or not entry["detail"].strip():
            issues.append("an evidence citation lacks a source ID or explanation")
            continue
        ids.add(source_id)
        if error := evidence.cite(source_id, request):
            issues.append(error)

    metrics, backed = {}, {}
    as_of = request["as_of"]
    mode = booking_mode(request)
    if mode and len(plan["allocations_json"]) > 1:
        issues.append("whole-booking mode authorizes at most one placement")
    bound_rows = []
    if any(metric.get("secondary", {}).get("bounds") for metric in plan["decision_metrics_json"]):
        for delivery in evidence.case_deliveries[request["case_id"]]:
            if not evidence.at_cutoff(delivery, as_of):
                continue
            report = evidence.newest(evidence.secondary[(delivery["delivery_id"], request["secondary_metric"])], as_of)
            if report is not None and (report["settles_on"] or "") > as_of:
                bound_rows.append({"delivery_id": delivery["delivery_id"], "eligible": True,
                                   "secondary_status": "pending", "secondary_report_id": report["report_id"],
                                   "secondary_numerator": report["numerator"], "secondary_denominator": report["denominator"]})
        apply_pending_secondary_bounds(request, bound_rows, lambda delivery_id: (
            (item["comparison_id"], item["changed_element"]) for item in evidence.assignments[delivery_id]
            if evidence.at_cutoff(item, as_of)
        ))
    for metric in plan["decision_metrics_json"]:
        try:
            key = key_for(metric)
            if not metric_contract(metric, request):
                issues.append(f"invalid primary or secondary metric fields for {key}")
                continue
            metrics[key] = metric
            deliveries = [delivery for delivery in evidence.deliveries[key] if evidence.at_cutoff(delivery, as_of)]
            if pooled_ids := metric.get("delivery_ids"):
                if set(pooled_ids) != {delivery["delivery_id"] for delivery in deliveries} or len(pooled_ids) < 2:
                    issues.append(f"incomplete or invalid pool for {key}")
                    continue
                delivery, sourced, required = pooled_metrics(evidence, deliveries, request)
                if not same_backed_metrics(metric, request, delivery, sourced) or not required <= ids:
                    issues.append(f"unreconciled or uncited pooled metrics for {key}")
                    continue
                backed[key] = (delivery, sourced)
                continue
            matches = []
            for delivery in deliveries:
                sourced = metrics_from_sources(evidence, delivery, request)
                if same_backed_metrics(metric, request, delivery, sourced):
                    matches.append((delivery, sourced))
            if not matches:
                issues.append(f"unreconciled source metrics for {key}")
                continue
            # Same variant and placement can have multiple historical deliveries. At least one
            # source combination must match both output values and the actual citation set.
            needed = [{delivery["delivery_id"], *(r["report_id"] for r in sourced[1:3] if r)}
                      for delivery, sourced in matches]
            if not any(required <= ids for required in needed):
                issues.append(f"uncited cutoff delivery or metric reports for {key}")
            backed[key] = matches[0]
            if bounds := metric["secondary"].get("bounds"):
                backed_bounds = next((row for row in bound_rows if row["delivery_id"] == matches[0][0]["delivery_id"]), {})
                if (bounds != backed_bounds.get("secondary_bounds")
                        or metric["secondary"]["meets_limit"] is not backed_bounds.get("meets_limit")):
                    issues.append(f"unsupported pending authorization bounds for {key}")
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            issues.append(f"invalid metric entry ({error})")

    scope_spend, ad_spend = defaultdict(Decimal), defaultdict(Decimal)
    for placement in plan["allocations_json"]:
        try:
            key = key_for(placement)
            amount = money(placement["allocation_usd"])
            scope_spend[key[0]] += amount
            ad_spend[key] += amount
            if amount <= 0:
                issues.append(f"nonpositive allocation for {key}")
        except (KeyError, TypeError, ValueError, InvalidOperation) as error:
            issues.append(f"invalid allocation entry ({error})")

    for (scope_id, ad_id), spent in ad_spend.items():
        key = (scope_id, ad_id)
        scopes, ads = evidence.records.get(scope_id), evidence.records.get(ad_id)
        if not scopes or scopes[0]["case_id"] != request["case_id"] or scopes[0]["eligible"] != 1:
            issues.append(f"funded ineligible or unknown scope {scope_id}")
        elif scopes[0]["max_spend_usd"] is not None and scope_spend[scope_id] > number(scopes[0]["max_spend_usd"]):
            issues.append(f"scope cap exceeded for {scope_id}")
        if not ads or ads[0]["campaign_id"] != request["campaign_id"] or ads[0]["ad_source"] != "campaign":
            issues.append(f"funded non-campaign ad {ad_id}")
        metric = metrics.get(key)
        if metric is None:
            issues.append(f"funded placement has no decision metrics {key}")
        elif metric["secondary"]["meets_limit"] is not True:
            issues.append(f"funded placement fails or cannot establish its metric limit {key}")
        notes = _applicable_notes(evidence.approval_limits(key, as_of), as_of)
        if (notes or MANDATORY_REQUEST.search(request["question"])) and (
                not metric or metric.get("creative_approval", {}).get("decision") != "match"):
            issues.append(f"funded placement lacks required creative approval {key}")
        if ads and any(catalog_format_mismatch(ads[0], note) for note in notes):
            issues.append(f"funded placement has a catalog format that violates its signed clearance {key}")
        if len([row for row in evidence.deliveries[key] if evidence.at_cutoff(row, as_of)]) > 1 and (
                not metric or not metric.get("delivery_ids") or key not in backed):
            issues.append(f"funded placement lacks a verified complete arm {key}")
        if requires_clean_routing(request):
            delivery = backed.get(key, ({}, None))[0]
            report = evidence.newest(evidence.secondary[(delivery.get("delivery_id"), "live_mode_misrouting_rate")], as_of)
            gate = clean_routing_gate(report, as_of)
            if gate["meets_limit"] is not True or gate["source_id"] not in ids or (
                    not metric or gate not in metric.get("additional_safety_gates", ())):
                issues.append(f"funded placement lacks a cutoff-valid zero-misroute audit {key}")
        if mode:
            limits = sorted(evidence.approval_limits(key, as_of),
                            key=lambda item: (item["effective_on"], item["reported_on"]), reverse=True)
            quote = signed_booking(limits, mode)
            delivery, sourced = backed.get(key, ({}, None))
            projected = project_booking({**delivery, "outcomes_settle_on": None, "outcomes": sourced[3],
                                         "booking": quote}, request) if sourced else None
            if (not projected or spent != projected["price"] or projected["value"] <= 0 or quote["source_id"] not in ids
                    or (mode == "reservation" and spent != money(request["budget_usd"]))):
                issues.append(f"funded placement lacks a feasible signed whole-booking quote {key}")
        for limit in evidence.approval_limits(key, as_of):
            if limit["reason"].casefold().startswith(("earlier provisional booking", "preliminary slot spec superseded")):
                continue
            if limit["max_spend_usd"] is not None and spent > number(limit["max_spend_usd"]):
                issues.append(f"funded placement exceeds {limit['limit_id']}")
            if limit["remaining_capacity"] is not None and key in backed:
                delivery, sourced = backed[key]
                count = sourced[3]
                if not count or spent * count > number(delivery["spend_usd"]) * limit["remaining_capacity"]:
                    issues.append(f"funded placement exceeds capacity in {limit['limit_id']}")
    try:
        unallocated = money(plan["unallocated_budget_usd"])
        budget = money(request["budget_usd"])
        committed = sum(ad_spend.values(), Decimal(0))
        if unallocated < 0 or committed + unallocated != budget:
            issues.append(f"budget fails reconciliation ({committed} spent + {unallocated} remaining != {budget})")
    except (ValueError, InvalidOperation) as error:
        issues.append(f"invalid budget ({error})")

    for comparison in plan["comparisons_json"]:
        comparison_id = comparison.get("comparison_id")
        if comparison.get("status") == "analyzed":
            if not comparison_id or comparison_id not in ids:
                issues.append("analyzed comparison has no cited source")
                continue
            arms = comparison.get("arms", [])
            if len(arms) < 2 or len(set(arms)) != len(arms):
                warnings.append(f"analyzed comparison {comparison_id} lacks distinct arms")
        elif comparison.get("status") != "proposed" or comparison_id is not None:
            issues.append("invalid comparison status or ID")
    return {"case_id": request["case_id"], "verdict": "fail" if issues else "pass",
            "issues": sorted(set(issues)), "warnings": sorted(set(warnings))}


def comparison_shape(item):
    shape = {field: item.get(field) for field in ("status", "comparison_id")}
    if item.get("status") == "analyzed":
        shape["arms"] = sorted(item.get("arms", []))
    for field in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_deadline"):
        if field in item:
            shape[field] = item[field]
    return shape


def compare_plans(plan, worked, verdict, request):
    findings = []
    def add(field, classification, detail, actual=None, expected=None):
        findings.append({"field": field, "classification": classification, "detail": detail,
                         "actual": actual, "expected": expected})

    actual = [(key_for(item), money(item["allocation_usd"])) for item in plan["allocations_json"]]
    expected = [(key_for(item), money(item["allocation_usd"])) for item in worked["allocations_json"]]
    same_allocation = Counter(actual) == Counter(expected)
    if not same_allocation:
        add("allocations_json", "bug" if verdict["issues"] else "review_required",
            "Different amounts or placements require review against the request and source evidence.", actual, expected)
    elif actual != expected:
        # Ordering can carry business meaning when the buyer asks for a sequence.
        requested_order = any(phrase in request["question"].lower() for phrase in
                              ("order in which", "booking order", "first booking", "call first", "spending order"))
        add("allocations_json", "review_required" if requested_order else "formatting_only",
            "The allocations have the same placements and amounts in a different order.", actual, expected)
    same_remaining = money(plan["unallocated_budget_usd"]) == money(worked["unallocated_budget_usd"])
    if not same_remaining:
        add("unallocated_budget_usd", "bug" if verdict["issues"] else "review_required",
            "Balance differs from the worked plan.", plan["unallocated_budget_usd"], worked["unallocated_budget_usd"])

    actual = {key_for(item): item for item in plan["decision_metrics_json"]}
    expected = {key_for(item): item for item in worked["decision_metrics_json"]}
    substantive_count = 0
    for key, item in expected.items():
        if key not in actual:
            substantive_count += 1
            add("decision_metrics_json", "review_required", f"Worked placement {key} omitted from the metrics.")
            continue
        generated = actual[key]
        for field in ("value", "status", "operator", "limit", "meets_limit", "name", "unit"):
            for metric in ("primary", "secondary"):
                a, e = generated[metric].get(field), item[metric].get(field)
                if field not in item[metric] or a == e:
                    continue
                substantive_count += 1
                add(f"decision_metrics_json.{metric}.{field}", "bug" if verdict["issues"] else "review_required",
                    f"Different metric at {key}.", a, e)
        for field in ("spend_usd", "qualifying_outcomes"):
            if field in item and generated.get(field) != item[field]:
                substantive_count += 1
                add(f"decision_metrics_json.{field}", "bug" if verdict["issues"] else "review_required",
                    f"Different supporting value at {key}.", generated.get(field), item[field])
        for field in ("numerator", "denominator"):
            if field in item["secondary"] and generated["secondary"].get(field) != item["secondary"][field]:
                add(f"decision_metrics_json.secondary.{field}",
                    "formatting_only" if field not in generated["secondary"] else "review_required",
                    f"Secondary count is represented differently at {key}. Check the cited report.",
                    generated["secondary"].get(field), item["secondary"][field])
    if extra := sorted(set(actual) - set(expected)):
        add("decision_metrics_json", "bug" if verdict["issues"] else "justified_alternative",
            "Additional in-scope metrics are backed by the source audit.", extra)

    have = {item["source_id"] for item in plan["evidence_refs_json"]}
    exemplar = {item["source_id"] for item in worked["evidence_refs_json"]}
    if missing := sorted(exemplar - have):
        add("evidence_refs_json", "review_required", "Worked source IDs omitted. Verify the associated claims.",
            sorted(have - exemplar), missing)
    elif extra := sorted(have - exemplar):
        add("evidence_refs_json", "bug" if verdict["issues"] else "justified_alternative",
            "Additional source references pass the independent cutoff and scope checks.", extra)

    for field in ("creative_recommendations_json", "comparisons_json"):
        actual, expected = plan[field], worked[field]
        if len(actual) < len(expected):
            add(field, "bug", "The plan omits a requested creative edit or comparison.", actual, expected)
        elif field == "comparisons_json":
            current = [comparison_shape(item) for item in actual]
            reference = [comparison_shape(item) for item in expected]
            if any(item not in current for item in reference):
                add(field, "review_required", "Comparison arm, feasibility, or identity differs.", current, reference)
            elif actual != expected:
                add(field, "review_required", "Comparison identity and feasibility match. Review the comparison details.")
        elif actual != expected:
            add(field, "review_required", "Creative proposal text or supporting fields differ. Review the proposal.")

    return {"allocation_matches": same_allocation and same_remaining, "metrics_match": substantive_count == 0,
            "findings": findings}


def audit_input(path, data_dir, *, compare_worked=True, request_file="sample_marketing_requests.csv"):
    path, data_dir = Path(path), Path(data_dir)
    header, rows = read_csv(path)
    requests = {row["case_id"]: row for row in read_csv(data_dir / request_file)[1]}
    counts = Counter(row.get("case_id") for row in rows)
    schema = {"actual_count": len(rows), "expected_count": len(requests), "exact_header": header == CSV_FIELDS,
              "duplicate_case_ids": sorted(str(key) for key, count in counts.items() if count > 1),
              "missing_case_ids": sorted(set(requests) - set(counts)),
              "unexpected_case_ids": sorted(str(key) for key in set(counts) - set(requests))}
    worked = {}
    if compare_worked:
        worked = {row["case_id"]: decode_row(row) for row in read_csv(data_dir / "sample_output.csv")[1]}
    results = []
    with Evidence(data_dir) as evidence:
        for row in rows:
            key = row.get("case_id")
            if key not in requests:
                continue
            try:
                plan = decode_row(row)
                verdict = audit_plan(plan, requests[key], evidence)
                if compare_worked:
                    verdict.update(compare_plans(plan, worked[key], verdict, requests[key]))
            except (KeyError, TypeError, ValueError, InvalidOperation) as error:
                verdict = {"case_id": key, "verdict": "fail", "issues": [f"invalid row ({error})"], "warnings": []}
            results.append(verdict)
    duplicate, missing, unexpected = (schema[field] for field in ("duplicate_case_ids", "missing_case_ids", "unexpected_case_ids"))
    return {"input": str(path), "schema": schema,
            "schema_pass": schema["exact_header"] and not (duplicate or missing or unexpected),
            "counts": {"independent_pass": sum(item["verdict"] == "pass" for item in results),
                       "allocation_matches": sum(item.get("allocation_matches", False) for item in results),
                       "metrics_match": sum(item.get("metrics_match", False) for item in results),
                       "worked_findings": dict(Counter(finding["classification"] for item in results
                                                      for finding in item.get("findings", [])))},
            "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_csv", type=Path)
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--without-worked", action="store_true")
    parser.add_argument("--scored", action="store_true", help="Validate all scored IDs without worked examples.")
    parser.add_argument("--verdicts", type=Path, help="Require one passing runtime verdict for every candidate row.")
    args = parser.parse_args()
    if args.scored and not args.verdicts:
        parser.error("A final scored audit requires --verdicts from the same run.")
    result = audit_input(args.input_csv, args.dataset, compare_worked=not (args.without_worked or args.scored),
                         request_file="marketing_requests.csv" if args.scored else "sample_marketing_requests.csv")
    if args.scored and result["schema"]["expected_count"] != 500:
        result["schema_pass"] = False
    if args.verdicts:
        with args.verdicts.open(encoding="utf-8") as source:
            runtime = [json.loads(line) for line in source if line.strip()]
        expected = Counter(case["case_id"] for case in result["cases"])
        with args.input_csv.open("rb") as candidate:
            candidate_hash = file_digest(candidate, "sha256").hexdigest()
        summary_path = args.verdicts.with_name("summary.json")
        summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
        result["same_run_candidate"] = summary.get("csv_sha256") == candidate_hash
        result["runtime_counts"] = dict(Counter(row["verdict"] for row in runtime))
        result["runtime_pass"] = (result["same_run_candidate"]
                                  and Counter(row["case_id"] for row in runtime) == expected
                                  and all(row["verdict"] == "passed" for row in runtime))
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    print(json.dumps({key: result[key] for key in ("schema", "counts", "same_run_candidate",
                      "runtime_counts", "runtime_pass") if key in result}, indent=2))
    if (not result["schema_pass"] or not result.get("runtime_pass", True)
            or any(case["verdict"] == "fail" for case in result["cases"])):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
