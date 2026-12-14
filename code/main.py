"""Generate SpendSense plans for explicitly selected requests."""

import argparse
import csv
import hashlib
import json
import operator
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR
from pathlib import Path

from creative_approval import VIDEO_TYPES, CreativeApprover
from decision_gates import clean_routing_gate, documented_disjoint_arm, requires_clean_routing
from followups import requested_followup
from request_evidence import explain_requested_details
from objectives import (
    OBJECTIVES, booking_mode, contribution_per_outcome, historical_value, project_booking,
    rollout_priority, signed_booking, signed_unit_values,
)
from secondary_bounds import authorize_pending_secondary_bounds


ROOT = Path(__file__).resolve().parents[1]
SAMPLE_OUTPUT = ROOT / "sample_objectives.csv"
MEDIA_REVIEWS = Path(__file__).with_name("reviewed_media.json")
DATABASES = (
    "case_scopes", "delivery_report", "ads", "outcome_reports",
    "secondary_reports", "ad_limits", "ab_tests", "video_segment_metrics",
)
CSV_FIELDS = (
    "case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
    "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale",
)
OUTCOME_LABELS = {
    "first_fulfilled_attributed_app_order": "fulfilled first orders",
    "confirmed_eligible_kit_request": "confirmed eligible kit requests",
    "four_distinct_lines_active_and_ports_complete": "qualifying households",
    "net_fulfilled_featured_apple_unit": "net fulfilled featured units",
    "retained_eligible_playset_order": "retained eligible playset orders",
    "unique_confirmed_ai_factory_guide_download": "confirmed guide downloads",
}
OPERATORS = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt,
             "=": operator.eq, "==": operator.eq}

DELIVERIES_AT_CUTOFF = """
    SELECT d.delivery_id, d.ad_id, d.scope_id, d.spend_usd,
           s.region, s.channel, s.age_band, s.audience, s.eligible, s.max_spend_usd AS scope_cap,
           a.media_path, a.ad_copy, a.cta,
           o.report_id AS outcome_report_id, o.count AS outcomes, o.settles_on AS outcomes_settle_on,
           r.report_id AS secondary_report_id, r.numerator AS secondary_numerator,
           r.denominator AS secondary_denominator, r.window_days, r.settles_on AS secondary_settles_on
    FROM case_scopes s
    JOIN delivery_report d USING (scope_id)
    JOIN ads a USING (ad_id)
    LEFT JOIN outcome_reports o ON o.report_id = (
        SELECT report_id FROM outcome_reports
        WHERE delivery_id = d.delivery_id AND event = :success_event
          AND stage = 'outcome' AND reported_on <= :as_of
        ORDER BY reported_on DESC LIMIT 1
    )
    LEFT JOIN secondary_reports r ON r.report_id = (
        SELECT report_id FROM secondary_reports
        WHERE delivery_id = d.delivery_id AND metric = :secondary_metric AND reported_on <= :as_of
        ORDER BY reported_on DESC LIMIT 1
    )
    WHERE s.case_id = :case_id AND d.delivery_date <= :as_of
      AND a.campaign_id = :campaign_id AND a.ad_source = 'campaign'
    ORDER BY d.delivery_id
"""


def ratio(numerator, denominator, settles_on, as_of, multiplier=1):
    if settles_on and settles_on > as_of:
        return None, "pending"
    if numerator is None or not denominator:
        return None, "unavailable"
    return Decimal(str(numerator)) * multiplier / denominator, "confirmed"


def variant(delivery):
    return {"ad_variant_id": delivery["ad_id"], "scope": {"scope_id": delivery["scope_id"]}}


def score_deliveries(db, request, mode):
    scored = []
    limit = Decimal(request["secondary_limit_pct"])
    check = OPERATORS[request["secondary_operator"]]
    terms = signed_unit_values(request)
    clean_audit = requires_clean_routing(request)
    for source in db.execute(DELIVERIES_AT_CUTOFF, request):
        delivery = dict(source)
        delivery["limits"] = list(db.execute(
            """SELECT * FROM ad_limits WHERE scope_id = ? AND ad_id = ?
               AND effective_on <= ? AND reported_on <= ?
               ORDER BY effective_on DESC, reported_on DESC, limit_id""",
            (delivery["scope_id"], delivery["ad_id"], request["as_of"], request["as_of"]),
        ))
        booking = signed_booking(delivery["limits"], mode)
        delivery["booking"] = booking
        delivery["contribution"] = contribution_per_outcome(request, delivery["ad_id"], terms)
        value, primary_status = historical_value(delivery, request)
        rate, secondary_status = ratio(
            delivery["secondary_numerator"], delivery["secondary_denominator"], delivery["secondary_settles_on"],
            request["as_of"], multiplier=100,
        )
        meets_limit = check(rate, limit) if secondary_status == "confirmed" else None
        delivery.update(primary_value=value, primary_status=primary_status, rate=rate,
                        secondary_status=secondary_status, meets_limit=meets_limit)
        delivery["projection"] = project_booking(delivery, request) if mode else None
        if clean_audit:
            report = db.execute("""SELECT * FROM secondary_reports WHERE delivery_id = ?
                AND metric = 'live_mode_misrouting_rate' AND reported_on <= ?
                ORDER BY reported_on DESC, report_id LIMIT 1""",
                (delivery["delivery_id"], request["as_of"])).fetchone()
            delivery["additional_safety_gates"] = [clean_routing_gate(report, request["as_of"])]
        scored.append(delivery)
    authorize_pending_secondary_bounds(db, request, scored)
    return scored


def pool_delivered_arms(db, rows, request, mode):
    """One decision row per placement when the experiment documents a disjoint pooled arm."""
    placements = defaultdict(list)
    for row in rows:
        placements[(row["scope_id"], row["ad_id"])].append(row)
    result = []
    for deliveries in placements.values():
        if len(deliveries) == 1:
            result.extend(deliveries)
            continue
        groups = defaultdict(list)
        for row in deliveries:
            for assignment in db.execute("SELECT * FROM ab_tests WHERE delivery_id = ? AND reported_on <= ?",
                                         (row["delivery_id"], request["as_of"])):
                groups[assignment["comparison_id"], assignment["arm_id"]].append(assignment)
        distinct = {row["delivery_id"] for row in deliveries}
        matched = [assignments for assignments in groups.values()
                   if {row["delivery_id"] for row in assignments} == distinct and documented_disjoint_arm(assignments)]
        pooled = dict(deliveries[0], delivery_ids=sorted(distinct))
        if (mode or len(matched) != 1 or any(row.get("secondary_bounds")
                or row.get("additional_safety_gates") or row.get("creative_approval") for row in deliveries)
                or not all(row["primary_status"] == row["secondary_status"] == "confirmed"
                           for row in deliveries)):
            result.extend(dict(row, pooling_status="unverified") for row in deliveries)
            continue
        for field in ("outcomes", "secondary_numerator", "secondary_denominator"):
            pooled[field] = sum(row[field] for row in deliveries)
        pooled["spend_usd"] = sum(Decimal(str(row["spend_usd"])) for row in deliveries)
        pooled["primary_value"], pooled["primary_status"] = historical_value(pooled, request)
        pooled["rate"] = Decimal(pooled["secondary_numerator"] * 100) / pooled["secondary_denominator"]
        pooled["meets_limit"] = OPERATORS[request["secondary_operator"]](
            pooled["rate"], Decimal(request["secondary_limit_pct"]))
        pooled["pooling_status"] = "verified"
        result.append(pooled)
    return result


def describe_secondary_bounds(bounds):
    summary = (f"The cutoff audit gives a best-case rate of {bounds['best_case_pct']:g}% and a "
               f"worst-case rate of {bounds['worst_case_pct']:g}% from {bounds['known_events']} known events "
               f"and {bounds['unresolved_count']} unresolved in {bounds['denominator']} reviews.")
    if bounds["max_additional_events"] is None:
        return summary + " The known events already exceed the limit."
    return summary + f" The limit can tolerate at most {bounds['max_additional_events']} additional events."


def record_evidence(rows, request, refs):
    for delivery in rows:
        eligibility = "Eligible" if delivery["eligible"] else "Ineligible"
        refs[delivery["scope_id"]] = (
            f"{eligibility} {delivery['region']} {delivery['channel']} placement for "
            f"{delivery['audience']} (age {delivery['age_band'] or 'unspecified'})."
        )
        if delivery["scope_cap"] is not None:
            refs[delivery["scope_id"]] += f" Placement cap is ${delivery['scope_cap']:g}."
        media = delivery["media_path"] or "text only"
        refs[delivery["ad_id"]] = f"Campaign ad catalog lists {media}."
        refs[delivery["delivery_id"]] = (
            f"Recorded ${delivery['spend_usd']:g} for {delivery['ad_id']} in {delivery['scope_id']}."
        )
        if delivery["outcome_report_id"]:
            refs[delivery["outcome_report_id"]] = (
                f"{request['success_event']}: {delivery['outcomes']} confirmed outcomes."
                if delivery["outcomes"] is not None else f"Qualifying outcome is {delivery['primary_status']} at cutoff."
            )
        if delivery["secondary_report_id"]:
            refs[delivery["secondary_report_id"]] = (
                f"{request['secondary_metric']}: {delivery['secondary_numerator']}/{delivery['secondary_denominator']} "
                f"in the {delivery['window_days']}-day review window."
                if delivery["rate"] is not None else
                f"{request['secondary_metric']} is {delivery['secondary_status']} at cutoff."
            )
            if bounds := delivery.get("secondary_bounds"):
                refs[delivery["secondary_report_id"]] += " " + describe_secondary_bounds(bounds)
        if booking := delivery["booking"]:
            source_id = booking["source_id"]
            refs[source_id] = next(limit["reason"] for limit in delivery["limits"] if limit["limit_id"] == source_id)
        for gate in delivery.get("additional_safety_gates", ()):
            if gate["source_id"]:
                refs[gate["source_id"]] = (f"Independent zero-misroute gate for {delivery['delivery_id']}. "
                                           f"Observed events: {gate['numerator']} of {gate['denominator']}.")


def allocate(scored, request, refs, mode):
    remaining = Decimal(request["budget_usd"])
    scope_spend = defaultdict(Decimal)
    allocations = []
    funded = []
    objective = request["objective"]
    candidates = []
    for row in scored:
        approval = row.get("creative_approval")
        if (row["eligible"] and row["meets_limit"] is True and row.get("pooling_status") != "unverified"
                and all(gate["meets_limit"] is True for gate in row.get("additional_safety_gates", ()))
                and (approval is None or approval["decision"] == "match")):
            projection = row["projection"]
            if mode:
                priority = projection["value"] if projection and projection["value"] > 0 else None
            else:
                priority = rollout_priority(row, objective) if row["primary_status"] == "confirmed" else None
            if priority is not None:
                candidates.append((priority, row))
    for _, row in sorted(candidates, key=lambda pair: (-pair[0], pair[1]["scope_id"], pair[1]["ad_id"])):
        constraints = [remaining]
        if row["scope_cap"] is not None:
            constraints.append(Decimal(str(row["scope_cap"])) - scope_spend[row["scope_id"]])
        for limit in row["limits"]:
            if limit["limit_id"] in (row.get("creative_approval") or {}).get("superseded_rule_ids", ()):
                continue
            # Signed prices and their superseded quotes describe whole offers, not spend ceilings.
            if mode and limit["reason"].casefold().startswith((
                "signed indivisible booking", "signed account finance terms",
                "earlier provisional booking quote", "next-cycle finance revision",
            )):
                continue
            refs[limit["limit_id"]] = limit["reason"]
            if limit["max_spend_usd"] is not None:
                constraints.append(Decimal(str(limit["max_spend_usd"])))
            if limit["remaining_capacity"] is not None:
                spend = Decimal(str(row["spend_usd"]))
                capacity = spend * limit["remaining_capacity"] / row["outcomes"] if row["outcomes"] else Decimal(0)
                constraints.append(capacity)
        amount = min(constraints).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if mode:
            price = row["projection"]["price"]
            if price > amount or (mode == "reservation" and price != Decimal(request["budget_usd"])):
                continue
            amount = price
        if amount > 0:
            allocations.append({**variant(row), "allocation_usd": float(amount)})
            funded.append((row, amount))
            scope_spend[row["scope_id"]] += amount
            remaining -= amount
            if mode:
                break
    return allocations, funded, remaining


def metric_output(row, request):
    objective = request["objective"]
    unit, _ = OBJECTIVES[objective]
    result = {
        **variant(row),
        "spend_usd": float(row["spend_usd"]),
        "qualifying_outcomes": row["outcomes"],
        "primary": {
            "name": request["objective"], "unit": unit, "status": row["primary_status"],
            "value": float(round(row["primary_value"], 2)) if row["primary_value"] is not None else None,
        },
        "secondary": {
            "name": request["secondary_metric"], "unit": "percent", "status": row["secondary_status"],
            "value": float(round(row["rate"], 2)) if row["rate"] is not None else None,
            "operator": request["secondary_operator"], "limit": float(request["secondary_limit_pct"]),
            "meets_limit": row["meets_limit"],
            "numerator": row["secondary_numerator"], "denominator": row["secondary_denominator"],
        },
    }
    if objective == "net_value" and row["primary_value"] is not None and row["spend_usd"] > 0:
        result["net_value_per_observed_dollar"] = float(round(row["primary_value"] / Decimal(str(row["spend_usd"])), 2))
    if projection := row["projection"]:
        result["booking_forecast"] = {"allocation_usd": float(projection["price"]),
                                      "qualifying_outcomes": projection["outcomes"],
                                      "primary": {"name": objective, "value": float(projection["value"]),
                                                  "unit": unit, "status": "projected"}}
    if bounds := row.get("secondary_bounds"):
        result["secondary"]["bounds"] = bounds
    for field in ("delivery_ids", "pooling_status", "additional_safety_gates"):
        if field in row:
            result[field] = row[field]
    if approval := row.get("creative_approval"):
        result["creative_approval"] = {key: approval[key] for key in (
            "decision", "rule_id", "source_id", "location", "timestamp_ms", "observation", "reason"
        ) if key in approval}
    return result


def completed_comparisons(db, scored, request, refs):
    comparisons = defaultdict(list)
    for row in scored:
        for arm in db.execute(
            "SELECT * FROM ab_tests WHERE delivery_id = ? AND reported_on <= ?",
            (row["delivery_id"], request["as_of"]),
        ):
            comparisons[arm["comparison_id"]].append((arm, row))

    results = []
    for comparison_id, entries in sorted(comparisons.items()):
        entries.sort(key=lambda entry: entry[0]["arm_id"])
        if len({arm["arm_id"] for arm, _ in entries}) < 2:
            continue
        findings = []
        outcome = OUTCOME_LABELS.get(request["success_event"], "qualifying outcomes")
        metric = request["secondary_metric"].replace("_", " ")
        objective = request["objective"]
        for arm, row in entries:
            value = row["primary_value"]
            if value is None:
                primary = f"a {row['primary_status']} {objective.replace('_', ' ')} result"
                if row["primary_status"] == "pending" and row["outcomes_settle_on"]:
                    primary += f" with verification due {row['outcomes_settle_on']}"
            elif objective == "cost_per_outcome":
                primary = f"${row['spend_usd']:g} / {row['outcomes']} {outcome} = ${value:.2f} per outcome"
            elif objective == "max_confirmed_outcomes":
                primary = f"{row['outcomes']} {outcome} at ${row['spend_usd']:g} in observed spend"
            else:
                primary = (f"${value:.2f} net contribution from {row['outcomes']} {outcome} "
                           f"at ${row['contribution']:g} each less ${row['spend_usd']:g} in spend")
            secondary = f"{metric} {row['secondary_status']}"
            if bounds := row.get("secondary_bounds"):
                secondary += f". {describe_secondary_bounds(bounds)}"
            elif row["meets_limit"] is not None:
                verdict = "passes the limit" if row["meets_limit"] else "fails the limit"
                secondary = (f"{metric} of {row['secondary_numerator']}/{row['secondary_denominator']} = "
                             f"{row['rate']:.2f}% ({verdict})")
            deliveries = ", ".join(row.get("delivery_ids", [row["delivery_id"]]))
            findings.append(f"{arm['arm_id']} {row['region']} {row['ad_id']} ({deliveries}) had "
                            f"{primary}, with {secondary}.")
        if len(entries) == 2:
            first, second = (row for _, row in entries)
            if first["spend_usd"] == second["spend_usd"] and all(
                row["primary_status"] == "confirmed" and row["outcomes"] is not None for row in (first, second)
            ):
                higher, lower = sorted((first, second), key=lambda row: row["outcomes"], reverse=True)
                difference = higher["outcomes"] - lower["outcomes"]
                if difference:
                    relative = (f" ({Decimal(100 * difference) / lower['outcomes']:.2f}% more)"
                                if lower["outcomes"] else "")
                    findings.append(f"At matched spend, {higher['ad_id']} recorded {difference} more "
                                    f"{outcome} than {lower['ad_id']}{relative}.")
        design = entries[0][0]
        refs[comparison_id] = "Reported A/B design and delivery IDs for the completed arms."
        results.append({
            "status": "analyzed", "comparison_id": comparison_id,
            "arms": list(dict.fromkeys(arm["arm_id"] for arm, _ in entries)),
            "varied": [entries[-1][0]["changed_element"].rsplit(". ", 1)[-1].rstrip(".")],
            "held_fixed": [design["held_fixed"].split(". ", 1)[0].rstrip(".")],
            "finding": " ".join(findings),
        })
    return results


def opening_test(db, data_dir, funded, request, refs):
    reviews = json.loads(MEDIA_REVIEWS.read_text(encoding="utf-8"))
    for row, _ in funded:
        if not row["media_path"]:
            continue
        clip = data_dir / row["media_path"]
        review = reviews.get(row["media_path"])
        if not review or not clip.is_file() or hashlib.sha256(clip.read_bytes()).hexdigest() != review["sha256"]:
            continue
        timestamp = review["reference"]
        recommendation = {
            "ad_variant_id": row["ad_id"], "element": "video opening", "reference": timestamp,
            "proposed_change": review["proposed_change"],
        }
        refs[row["media_path"]] = review["observation"]
        for segment in db.execute(
            """SELECT * FROM video_segment_metrics WHERE delivery_id = ? AND reported_on <= ?
               AND segment_start_ms = ? AND segment_end_ms = ? ORDER BY segment_report_id""",
            (row["delivery_id"], request["as_of"], review["start_ms"], review["end_ms"]),
        ):
            if segment["cta_clicks"] is not None:
                refs[segment["segment_report_id"]] = f"The {timestamp} segment recorded {segment['cta_clicks']} CTA clicks."
        proposal = {
            "status": "proposed", "comparison_id": None,
            "arms": ["current opening", review["edited_arm"]], "varied": ["opening shot"],
            "held_fixed": [f"{row['region']} audience", "copy", "CTA", "offer", "placement", "spend per arm"],
            "decision_rule": f"Switch after both arms settle if the edit yields {OBJECTIVES[request['objective']][1]} "
                             f"and {request['secondary_metric'].replace('_', ' ')} is {request['secondary_operator']} "
                             f"{Decimal(request['secondary_limit_pct']):g}%.",
        }
        return [recommendation], [proposal]
    return [], []


def volume_leaders(rows):
    leaders = {}
    for row in rows:
        region = row["region"]
        count = row["outcomes"]
        if count is not None and (region not in leaders or count > leaders[region]["outcomes"]):
            leaders[region] = row
    return leaders


def attach_observed_video_windows(db, request, rows):
    for row in rows:
        if Path(row["media_path"] or "").suffix.casefold() not in VIDEO_TYPES:
            continue
        segments = list(db.execute(
            """SELECT * FROM video_segment_metrics WHERE delivery_id = ? AND reported_on <= ?
               ORDER BY segment_start_ms, segment_end_ms, reported_on DESC, segment_report_id""",
            (row["delivery_id"], request["as_of"]),
        ))
        if not segments:
            continue
        start = end = segments[0]["segment_start_ms"]
        for segment in segments:
            if segment["segment_start_ms"] > end:
                break
            end = max(end, segment["segment_end_ms"])
        if end > start:
            row["served_window_ms"] = (start, end)
            row["served_window_source_id"] = segments[0]["segment_report_id"]
            row["served_segments"] = [segment for segment in segments if segment["segment_start_ms"] < end]


def review_mandatory_creatives(data_dir, request, eligible, approver, refs):
    for row in eligible:
        approval = approver.review(data_dir, request, row)
        if approval is None:
            continue
        row["creative_approval"] = approval
        rule_id = approval["rule_id"]
        if rule_id is not None:
            refs[rule_id] = next(limit["reason"] for limit in row["limits"] if limit["limit_id"] == rule_id)
        for segment in row.get("served_segments", ()):
            refs[segment["segment_report_id"]] = (f"{row['delivery_id']} served original video from "
                                                 f"{segment['segment_start_ms']} to {segment['segment_end_ms']} ms.")
        if approval["decision"] == "unknown":
            continue
        if "timestamp_ms" in approval:
            location = f"at {approval['timestamp_ms'] / 1000:.3f}s in the original clip"
        elif "location" in approval:
            location = f"at the normalized image box {approval['location']}"
        else:
            refs[approval["source_id"]] = f"{approval['observation']} Applied {rule_id}."
            continue
        refs[approval["source_id"]] = f"{approval['observation']} Observed {location} for {rule_id}."


def explain(eligible, leaders, excluded, funded, remaining, request, missing_creative, mode):
    metric = request["secondary_metric"].replace("_", " ")
    outcomes = OUTCOME_LABELS.get(request["success_event"], "qualifying outcomes")
    bookings = [f"${amount:.2f} for {row['region']} {row['ad_id']} ({row['scope_id']})"
                for row, amount in funded]
    sentences = [f"Book {' then '.join(bookings)} within the applicable limits." if bookings
                 else "Hold spending until a placement clears the eligibility and evidence requirements."]
    if funded:
        count = sum(row["outcomes"] for row, _ in funded)
        if all(row["secondary_status"] == "confirmed" for row, _ in funded):
            numerator = sum(row["secondary_numerator"] for row, _ in funded)
            denominator = sum(row["secondary_denominator"] for row, _ in funded)
            pooled_rate = Decimal(numerator) * 100 / denominator
            sentences.append(f"The booked historical cohorts recorded {count} {outcomes} and a combined "
                             f"{metric} of {numerator}/{denominator} = {pooled_rate:.2f}%.")
        else:
            sentences.append(f"The booked historical cohorts recorded {count} {outcomes}.")
    objective = request["objective"]
    for row, _ in funded:
        if projection := row["projection"]:
            forecast = f"{row['ad_id']} projects {projection['outcomes']} {outcomes} for the full booking"
            if objective == "net_value":
                forecast += f" and ${projection['value']:.2f} in net contribution"
            sentences.append(forecast + ".")
        elif objective == "net_value":
            efficiency = rollout_priority(row, objective)
            sentences.append(f"{row['region']} {row['ad_id']} produced ${row['primary_value']:.2f} net "
                             f"from ${row['spend_usd']:g} in observed spend, or ${efficiency:.2f} per ad dollar.")
    if objective == "net_value" and mode is None and any(row["contribution"] is None for row in eligible):
        sentences.append("Placements without documented contribution terms have unavailable net value.")
    if mode and not funded:
        sentences.append("No signed whole booking clears the evidence, budget, and metric requirements.")
    for row in excluded:
        age = f", age {row['age_band']}" if row["age_band"] else ""
        sentences.append(f"{row['delivery_id']} recorded {row['outcomes']} {outcomes} in {row['region']} "
                         f"{row['scope_id']} ({row['audience']}{age}). That placement is ineligible.")
    limit = Decimal(request["secondary_limit_pct"])
    for leader in leaders.values():
        if leader["meets_limit"] is False and leader["rate"] is not None:
            rate = leader["rate"]
            direction = "below" if rate < limit else "above"
            sentences.append(f"The {leader['region']} volume leader {leader['ad_id']} ({leader['delivery_id']}) "
                             f"recorded {leader['outcomes']} {outcomes} with a {rate:.2f}% {metric}, "
                             f"{abs(rate - limit):.2f} percentage points {direction} the {limit:g}% limit.")
            if objective == "max_confirmed_outcomes" and request["secondary_operator"] in ("<", "<="):
                denominator = leader["secondary_denominator"]
                allowed = limit * denominator / 100
                if request["secondary_operator"] == "<":
                    allowed = allowed.to_integral_value(rounding=ROUND_CEILING) - 1
                else:
                    allowed = allowed.to_integral_value(rounding=ROUND_FLOOR)
                sentences.append(f"The {limit:g}% ceiling allows at most {int(max(0, allowed))} of "
                                 f"{denominator} reviews to count toward that rate. "
                                 f"The report records {leader['secondary_numerator']}.")
    pending = [f"{row['region']} {row['ad_id']} ({row['secondary_settles_on']})"
               for row in eligible if row["secondary_status"] == "pending" and not row.get("secondary_bounds")]
    if pending:
        sentences.append(f"The {metric} remains pending at the {request['as_of']} cutoff for "
                         f"{', '.join(pending)}. Those placements require a settled report to qualify.")
    for row in eligible:
        if bounds := row.get("secondary_bounds"):
            sentences.append(f"{row['ad_id']} has a pending measured {metric}. {describe_secondary_bounds(bounds)}")
            if row["meets_limit"]:
                sentences.append("The request authorizes funding at this worst-case rate.")
            elif bounds["required_resolution_count"] is not None:
                sentences.append(f"The worst-case rate exceeds the limit. At least "
                                 f"{bounds['required_resolution_count']} unresolved reviews would need to clear "
                                 "without an additional event for the remaining worst case to pass.")
        if approval := row.get("creative_approval"):
            rule = approval["rule_id"] or "the placement brief"
            if approval["decision"] == "match":
                sentences.append(f"{row['ad_id']} matches the artwork required by {rule}.")
            elif approval["decision"] == "mismatch":
                sentences.append(f"{row['ad_id']} fails the artwork clearance in {rule}.")
            else:
                sentences.append(f"{row['ad_id']} is on hold until artwork clearance is verified for "
                                 f"{rule}. {approval.get('reason', '')}".strip())
    closed = {row["scope_id"]: row["region"] for row in eligible if row["scope_cap"] == 0}
    for scope, region in closed.items():
        sentences.append(f"{region} ({scope}) has a $0 placement cap.")
    for row in eligible:
        if any(limit["max_spend_usd"] == 0 for limit in row["limits"]):
            sentences.append(f"The ad-level cap blocks {row['ad_id']} in {row['region']}. "
                             f"Its current copy reads {row['ad_copy']!r}.")
    sentences.append(f"Leave ${remaining:.2f} unallocated after applying the supported spending caps.")
    if missing_creative:
        sentences.append("A matching reviewed video could not be verified for an opening-shot recommendation.")
    return " ".join(sentences)


def build_plan(data_dir, case_id, *, request_file="sample_marketing_requests.csv", creative_approver=None):
    with (data_dir / request_file).open(encoding="utf-8-sig", newline="") as source:
        request = next((row for row in csv.DictReader(source) if row["case_id"] == case_id), None)
    if request is None:
        raise ValueError(f"Unknown request {case_id} in {request_file}.")
    if request["objective"] not in OBJECTIVES:
        raise ValueError(f"Unsupported objective {request['objective']}.")
    refs = {case_id: f"The request sets the {request['as_of']} cutoff, qualifying outcome, budget, and metric limit."}
    if request["outcome_value_usd"]:
        refs[case_id] += f" The request sets a value of ${Decimal(request['outcome_value_usd']):g} per outcome."
    if request["incentive_cost_usd"]:
        refs[case_id] += f" Each projected outcome carries a ${Decimal(request['incentive_cost_usd']):g} incentive."
    mode = booking_mode(request)
    question = request["question"].casefold()
    wants_opening_test = "opening" in question and "test" in question
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.row_factory = sqlite3.Row
        for name in DATABASES:
            uri = (data_dir / f"{name}.sqlite").resolve().as_uri() + "?mode=ro"
            db.execute(f"ATTACH DATABASE ? AS {name}", (uri,))
        scored = score_deliveries(db, request, mode)
        eligible = [row for row in scored if row["eligible"]]
        leaders = volume_leaders(eligible)
        ineligible = volume_leaders(row for row in scored if not row["eligible"]
                                    and (row["region"] in leaders or "archive" in question))
        excluded = [row for region, row in ineligible.items()
                    if region not in leaders or row["outcomes"] > leaders[region]["outcomes"]]
        record_evidence(eligible + excluded, request, refs)
        for row in eligible:
            for limit in row["limits"]:
                if limit["max_spend_usd"] == 0:
                    refs[limit["limit_id"]] = f"{row['ad_id']} has zero available spend in {row['region']}. {limit['reason']}"
        approver = creative_approver if creative_approver is not None else CreativeApprover.from_env()
        attach_observed_video_windows(db, request, eligible)
        review_mandatory_creatives(data_dir, request, eligible, approver, refs)
        eligible = pool_delivered_arms(db, eligible, request, mode)
        leaders = volume_leaders(eligible)
        allocations, funded, remaining = allocate(eligible, request, refs, mode)
        comparisons = completed_comparisons(db, eligible, request, refs)
        creative, proposal = opening_test(db, data_dir, funded, request, refs) if wants_opening_test else ([], [])
        notes = []
        if not proposal:
            creative, proposal, notes = requested_followup(db, request, eligible, funded, comparisons, remaining, refs)
        notes.extend(explain_requested_details(db, request, eligible, funded, refs))
    return {
        "case_id": case_id,
        "allocations_json": allocations,
        "unallocated_budget_usd": float(remaining),
        "decision_metrics_json": [metric_output(row, request) for row in eligible],
        "creative_recommendations_json": creative,
        "comparisons_json": comparisons + proposal,
        "evidence_refs_json": [{"source_id": source_id, "detail": detail} for source_id, detail in refs.items()],
        "rationale": " ".join([explain(eligible, leaders, excluded, funded, remaining, request,
                                       wants_opening_test and not creative, mode), *notes]),
    }


def write_sample(path, plans):
    rows = [{key: json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
             if key.endswith("_json") else value for key, value in plan.items()} for plan in plans]
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scored", action="store_true", help="Read selected scored requests and print plans as JSON.")
    parser.add_argument("case_ids", nargs="+", metavar="CASE_ID")
    args = parser.parse_args()
    if len(set(args.case_ids)) != len(args.case_ids):
        parser.error("Select each request once.")
    try:
        request_file = "marketing_requests.csv" if args.scored else "sample_marketing_requests.csv"
        approver = CreativeApprover.from_env()
        plans = [build_plan(ROOT / "dataset", case_id, request_file=request_file, creative_approver=approver)
                 for case_id in args.case_ids]
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    if args.scored:
        json.dump(plans, sys.stdout, indent=2, allow_nan=False)
        print()
    else:
        write_sample(SAMPLE_OUTPUT, plans)
        print(f"Wrote {len(plans)} sample plan(s) to {SAMPLE_OUTPUT}")
