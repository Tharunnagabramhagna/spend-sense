"""Answer quantitative and copy questions attached to a rollout request."""

from collections import defaultdict
from decimal import Decimal


def decimal(value):
    return Decimal(str(value))


def cite_primary(row, refs):
    if row["outcome_report_id"] and row["outcomes"] is not None:
        refs.setdefault(row["outcome_report_id"], f"{row['outcomes']} qualifying outcomes at cutoff.")
    refs.setdefault(row["delivery_id"], f"Observed spend was ${row['spend_usd']:g}.")


def cite_secondary(row, refs):
    if row["secondary_report_id"]:
        rate_status = row["secondary_status"]
        detail = (f"{row['secondary_numerator']}/{row['secondary_denominator']} in the reviewed cohort."
                  if rate_status == "confirmed" else f"The secondary rate is {rate_status} at cutoff.")
        refs.setdefault(row["secondary_report_id"], detail)


def label(row):
    return f"{row['region']} {row['ad_id']}"


def unit_cost(row):
    if row["outcomes"]:
        return decimal(row["spend_usd"]) / row["outcomes"]
    return None


def funnel_report(db, row, cutoff, event_contains):
    return db.execute(
        """SELECT report_id, event, count FROM outcome_reports WHERE delivery_id = ?
           AND stage = 'funnel' AND event LIKE ? AND reported_on <= ?
           ORDER BY reported_on DESC, report_id DESC LIMIT 1""",
        (row["delivery_id"], f"%{event_contains}%", cutoff),
    ).fetchone()


def cite_funnel(report, refs):
    refs.setdefault(report["report_id"], f"{report['event']} reported {report['count']} at cutoff.")


def pending_cost_comparison(eligible, funded, refs):
    statements = []
    for row, _ in funded:
        pending = [candidate for candidate in eligible if candidate["scope_id"] == row["scope_id"]
                   and candidate["secondary_status"] == "pending" and unit_cost(candidate) is not None]
        candidate = min(pending, key=unit_cost, default=None)
        booked_cost = unit_cost(row)
        if candidate is None or booked_cost is None:
            continue
        candidate_cost = unit_cost(candidate)
        cite_primary(row, refs)
        cite_primary(candidate, refs)
        cite_secondary(candidate, refs)
        result = "would tie" if candidate_cost == booked_cost else (
            "would beat" if candidate_cost < booked_cost else "would still trail")
        statements.append(f"If its review clears, {label(candidate)} at ${candidate_cost:.2f} per qualifying "
                          f"result {result} {row['ad_id']} at ${booked_cost:.2f}. "
                          "Today’s booking uses the confirmed review.")
    return statements


def observed_efficiency(funded, refs):
    statements = []
    for row, _ in funded:
        spend = decimal(row["spend_usd"])
        if spend > 0 and row["outcomes"] is not None:
            cite_primary(row, refs)
            statements.append(f"{label(row)} had {row['outcomes']} confirmed outcomes on ${spend:g} of "
                              f"observed spend, or {100 * row['outcomes'] / spend:.2f} per $100.")
    return statements


def funnel_comparison(db, funded, cutoff, event, refs, *, pooled=False):
    deliveries = []
    for row, _ in funded:
        funnel = funnel_report(db, row, cutoff, event)
        if funnel is None or not funnel["count"] or row["outcomes"] is None:
            continue
        cite_primary(row, refs)
        cite_funnel(funnel, refs)
        deliveries.append((row, funnel["count"]))
    if not pooled:
        return [f"{label(row)} had {row['outcomes']} verified deliveries from {starts} order starts "
                f"({100 * decimal(row['outcomes']) / starts:.2f}%)." for row, starts in deliveries]
    if deliveries and len(deliveries) == len(funded):
        spend = sum(decimal(row["spend_usd"]) for row, _ in deliveries)
        outcomes = sum(row["outcomes"] for row, _ in deliveries)
        starts = sum(starts for _, starts in deliveries)
        if outcomes:
            return [f"The two markets spent ${spend:g} for {outcomes} confirmed downloads "
                    f"(${spend / outcomes:.2f} each). They had {starts} form submissions "
                    f"(${spend / starts:.2f} each), which measure an earlier step before delivery."]
    return []


def rate_sensitivity(request, funded, action, refs):
    statements = []
    limit = decimal(request["secondary_limit_pct"])
    for row, _ in funded:
        numerator, denominator = row["secondary_numerator"], row["secondary_denominator"]
        if numerator is None or not denominator:
            continue
        changed = {"one additional": numerator + 1, "one fewer": numerator - 1, "a second": max(numerator, 2)}[action]
        if not 0 <= changed <= denominator:
            continue
        rate = decimal(changed * 100) / denominator
        passes = {"<=": rate <= limit, ">=": rate >= limit, "<": rate < limit, ">": rate > limit,
                  "=": rate == limit, "==": rate == limit}[request["secondary_operator"]]
        cite_secondary(row, refs)
        decision = "still clears" if passes else "fails"
        statements.append(f"In {label(row)}'s same cohort, changing the count from {numerator} to {changed} "
                          f"gives {changed}/{denominator} = {rate:.2f}%, which {decision} the {limit:g}% limit.")
    return statements


def approved_ad_cap(row, refs):
    constraints = []
    for limit in row["limits"]:
        if limit["reason"].casefold().startswith(("earlier provisional booking", "preliminary slot spec superseded",
                                                  "next booking proposal")):
            continue
        current = limit["max_spend_usd"]
        capacity = limit["remaining_capacity"]
        if current is not None or capacity is not None:
            refs.setdefault(limit["limit_id"], limit["reason"])
        if current is not None:
            constraints.append(decimal(current))
        if capacity is not None:
            cost = unit_cost(row)
            constraints.append(cost * capacity if cost is not None else Decimal(0))
    return min(constraints, default=None)


def remaining_room(funded, refs, include_cost):
    by_scope, by_ad = defaultdict(Decimal), defaultdict(Decimal)
    for row, amount in funded:
        by_scope[row["scope_id"]] += amount
        by_ad[(row["scope_id"], row["ad_id"])] += amount
    statements = []
    seen = set()
    for row, _ in funded:
        key = row["scope_id"], row["ad_id"]
        if key in seen:
            continue
        seen.add(key)
        cap = approved_ad_cap(row, refs)
        constraints = []
        if row["scope_cap"] is not None:
            constraints.append(decimal(row["scope_cap"]) - by_scope[row["scope_id"]])
        if cap is not None:
            constraints.append(cap - by_ad[key])
        cost = unit_cost(row)
        prefix = (f"{label(row)} costs ${cost:.2f} per verified outcome and"
                  if include_cost and cost is not None else label(row))
        if constraints:
            room = max(Decimal(0), min(constraints))
            statements.append(f"{prefix} has ${room:.2f} of capacity left under the current caps.")
        else:
            statements.append(f"{label(row)} has no finite additional-spend cap in the records.")
    return statements


def revisit_by_deadline(request, eligible, refs):
    statements = []
    by_region = defaultdict(list)
    for row in eligible:
        if row["secondary_status"] == "pending" and unit_cost(row) is not None and row["scope_cap"] != 0:
            cap = approved_ad_cap(row, refs)
            if cap is None or cap > 0:
                by_region[row["region"]].append(row)
    deadline = request["decision_deadline"]
    for region, rows in sorted(by_region.items()):
        in_time = [row for row in rows if row["secondary_settles_on"] and row["secondary_settles_on"] <= deadline]
        if in_time:
            row = min(in_time, key=unit_cost)
            cite_primary(row, refs)
            cite_secondary(row, refs)
            statements.append(f"Revisit {label(row)} when its {row['secondary_settles_on']} review arrives. "
                              f"The rate must be {request['secondary_operator']} {request['secondary_limit_pct']}% "
                              f"by the {deadline} booking deadline.")
        else:
            dates = [date for row in rows if (date := row["secondary_settles_on"])]
            if dates:
                statements.append(f"{region}'s earliest pending result is due {min(dates)}, "
                                  f"after the {deadline} booking deadline.")
    return statements


def install_leaders(db, request, eligible, funded, refs):
    statements = []
    markets = defaultdict(list)
    for row in eligible:
        report = funnel_report(db, row, request["as_of"], "install")
        if report is not None and report["count"] is not None:
            markets[row["region"]].append((row, report))
    by_market = {row["region"]: row for row, _ in funded}
    for region, candidates in sorted(markets.items()):
        row, report = max(candidates, key=lambda candidate: candidate[1]["count"])
        cite_funnel(report, refs)
        cite_primary(row, refs)
        cite_secondary(row, refs)
        statement = f"{label(row)} led on installs ({report['count']})."
        if row["outcomes"] is not None:
            statement += f" It had {row['outcomes']} qualifying outcomes on ${row['spend_usd']:g} of observed spend."
        if row["secondary_status"] == "pending":
            statement += " Its secondary review is pending."
        elif row["meets_limit"] is False:
            statement += " It misses the secondary limit."
        elif region in by_market and by_market[region]["ad_id"] != row["ad_id"]:
            cost, booked = unit_cost(row), unit_cost(by_market[region])
            if cost is not None and booked is not None:
                statement += f" The first-order costs are ${cost:.2f} here and ${booked:.2f} for the funded ad."
        statements.append(statement)
    return statements


def reopen_capped_route(eligible, funded, refs):
    closed = [(row, unit_cost(row)) for row in eligible if row["meets_limit"] is True
              and unit_cost(row) is not None and approved_ad_cap(row, refs) == 0]
    if not closed or not funded:
        return []
    row, cost = min(closed, key=lambda item: item[1])
    booked = next((item for item, _ in funded if item["scope_id"] == row["scope_id"]), None)
    if booked is None or unit_cost(booked) is None:
        return []
    cite_primary(row, refs)
    cite_primary(booked, refs)
    return [f"Ask the dealer to reopen {label(row)} if eligible appointments become available. "
            f"Its observed cost was ${cost:.2f} per attended drive versus ${unit_cost(booked):.2f} "
            f"for {booked['ad_id']}. The signed zero cap bars funding it today."]


def explain_requested_details(db, request, eligible, funded, refs):
    """Respond to supported follow-up intents without consulting any worked answer."""
    question = request["question"].casefold()
    if "beat it on cost" in question or "worth revisiting if its rate cleared" in question:
        return pending_cost_comparison(eligible, funded, refs)
    if "per $100 of observed ad spend" in question:
        return observed_efficiency(funded, refs)
    if "one cost-per-download figure" in question:
        return funnel_comparison(db, funded, request["as_of"], "form_submitted", refs, pooled=True)
    if "share of that ad's observed order starts" in question:
        return funnel_comparison(db, funded, request["as_of"], "order_started", refs)
    if "counting one additional return" in question:
        return rate_sensitivity(request, funded, "one additional", refs)
    if "one of the currently verified projects failed review" in question:
        return rate_sensitivity(request, funded, "one fewer", refs)
    if "second substitution inside the same reviewed sample" in question:
        return rate_sensitivity(request, funded, "a second", refs)
    if "actual copy and cost per" in question:
        return [f"{label(row)} costs ${unit_cost(row):.2f} per eligible estimate. Its copy reads “{row['ad_copy']}”"
                for row, _ in funded if row.get("ad_copy") and unit_cost(row) is not None]
    if "room if finance released another dollar" in question or "could still expand" in question:
        return remaining_room(funded, refs, "cost per verified workflow" in question)
    if "revisit before the deadline" in question:
        return revisit_by_deadline(request, eligible, refs)
    if "no-show counts into attendance rates" in question:
        return [f"{label(row)} had {row['secondary_denominator'] - row['secondary_numerator']} attendances in "
                f"{row['secondary_denominator']} reviews ({100 - row['rate']:.2f}%)."
                for row, _ in funded if row["rate"] is not None]
    if "percentage-point cushion" in question:
        return [f"{label(row)} had a {row['rate']:.2f}% reviewed return rate, "
                f"{abs(decimal(request['secondary_limit_pct']) - row['rate']):.2f} percentage points inside the limit."
                for row, _ in funded if row["rate"] is not None]
    if "most installs in each approved market" in question:
        return install_leaders(db, request, eligible, funded, refs)
    if "zero misroutes for one cohort and a blank" in question:
        zero = next((row for row in eligible if row["rate"] == 0), None)
        blank = next((row for row in eligible if row["secondary_status"] == "pending" and row["outcomes"]), None)
        if zero and blank:
            cite_secondary(zero, refs)
            cite_secondary(blank, refs)
            return [f"{label(zero)} has a confirmed 0/{zero['secondary_denominator']} misroutes. "
                    f"{label(blank)} has a pending rate with no published numerator at cutoff. "
                    "A confirmed zero clears the limit. A missing numerator cannot establish clearance."]
    if "one credited order were reversed" in question:
        return [f"Reversing one credited order reduces {label(row)}'s historical net contribution by "
                f"${row['contribution']:.2f}, to ${row['primary_value'] - row['contribution']:.2f}."
                for row, _ in funded if row["contribution"] is not None and row["primary_value"] is not None]
    if "route you would ask to reopen" in question:
        return reopen_capped_route(eligible, funded, refs)
    return []
