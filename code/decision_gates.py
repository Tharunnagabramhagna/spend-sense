"""Evidence rules shared by the planner and scored-run audit."""

import re


def requires_clean_routing(request):
    return bool(re.search(r"\brequire\b[^.]*\bzero live[- ]mode misroutes\b", request["question"], re.I))


def clean_routing_gate(report, cutoff):
    settled = bool(report and report["numerator"] is not None and report["denominator"]
                   and (not report["settles_on"] or report["settles_on"] <= cutoff))
    return {
        "name": "live_mode_misrouting_rate", "required_events": 0,
        "source_id": report["report_id"] if report else None,
        "numerator": report["numerator"] if settled else None,
        "denominator": report["denominator"] if report else None,
        "meets_limit": report["numerator"] == 0 if settled else None,
    }


def documented_disjoint_arm(assignments):
    return bool(assignments) and all(
        "matched audit window" in row["held_fixed"].casefold()
        and ("passed deduplication" in row["assignment_method"].casefold()
             or "disjoint subjects" in row["assignment_method"].casefold())
        for row in assignments
    )
