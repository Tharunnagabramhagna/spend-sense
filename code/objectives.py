"""Historical metrics and booking estimates from the request's objective."""

import re
from decimal import Decimal, ROUND_DOWN


OBJECTIVES = {
    "cost_per_outcome": ("USD", "lower cost per qualifying outcome"),
    "max_confirmed_outcomes": ("count", "more qualifying outcomes"),
    "net_value": ("USD", "higher net contribution"),
}

_SIGNED_CLAUSE = re.compile(
    r"signed contribution terms published and effective on (?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:\s+(?:are|is)\s+|\s*:\s*)(?P<prices>(?:[^.;]|\.(?=\d))+)"
    r"[.;]\s*these amounts already reflect returns and offer credits\b",
    re.I,
)
_SIGNED_UNIT = re.compile(r"\$(\d+(?:\.\d+)?)(?: per qualifying (?:unit|order))? for (ad_\d+)\b", re.I)
_BLOCK = re.compile(r"^Signed indivisible booking for the next flight: \$(\d+(?:\.\d+)?) total\b", re.I)
_RESERVATION = re.compile(
    r"^Signed account finance terms for this full \$(\d+(?:\.\d+)?) booking\. "
    r"Contribution is \$(\d+(?:\.\d+)?) per qualifying order\b.*before the per-order incentive",
    re.I,
)


def booking_mode(request):
    question = request["question"].casefold()
    if request["objective"] == "max_confirmed_outcomes" and "no partial blocks" in question:
        return "block"
    if request["objective"] == "net_value" and "full-budget alternatives" in question:
        return "reservation"
    return None


def signed_unit_values(request):
    """Use the request's dated, per-ad terms that already include offer credits."""
    if request["objective"] != "net_value":
        return {}
    clauses = sorted(_SIGNED_CLAUSE.finditer(request["question"]), key=lambda clause: clause["date"])
    values = {}
    for clause in clauses:
        if clause["date"] <= request["as_of"]:
            values.update({ad_id.lower(): Decimal(amount) for amount, ad_id in _SIGNED_UNIT.findall(clause["prices"])})
    return values


def signed_booking(limits, mode):
    """Return the newest visible quote with an explicit price and, if needed, contribution."""
    if mode is None:
        return None
    pattern = _BLOCK if mode == "block" else _RESERVATION
    for limit in limits:
        match = pattern.search(limit["reason"])
        if match and limit["max_spend_usd"] is not None:
            price = Decimal(match[1])
            if price > 0 and price == Decimal(str(limit["max_spend_usd"])):
                return {"source_id": limit["limit_id"], "price": price,
                        "contribution": Decimal(match[2]) if mode == "reservation" else None}
    return None


def contribution_per_outcome(request, ad_id, request_terms):
    if request["objective"] != "net_value":
        return None
    if ad_id in request_terms:
        return request_terms[ad_id]
    value = Decimal(request["outcome_value_usd"]) if request["outcome_value_usd"] else None
    return value - Decimal(request["incentive_cost_usd"] or "0") if value is not None else None


def outcome_status(row, request):
    if row["outcomes_settle_on"] and row["outcomes_settle_on"] > request["as_of"]:
        return "pending"
    return "unavailable" if row["outcomes"] is None else "confirmed"


def historical_value(row, request):
    status = outcome_status(row, request)
    if status != "confirmed":
        return None, status

    objective = request["objective"]
    spend = Decimal(str(row["spend_usd"]))
    outcomes = Decimal(row["outcomes"])
    if objective == "cost_per_outcome":
        return (spend / outcomes, "confirmed") if outcomes else (None, "unavailable")
    if objective == "max_confirmed_outcomes":
        return outcomes, "confirmed"
    if row["contribution"] is None:
        return None, "unavailable"
    return outcomes * row["contribution"] - spend, "confirmed"


def rollout_priority(row, objective):
    """Rank divisible placements by marginal yield at the observed rate."""
    value = row["primary_value"]
    if value is None:
        return None
    if objective == "cost_per_outcome":
        return -value
    if row["spend_usd"] <= 0 or value <= 0:
        return None
    return value / Decimal(str(row["spend_usd"]))


def project_booking(row, request):
    booking = row["booking"]
    if not booking or outcome_status(row, request) != "confirmed" or row["spend_usd"] <= 0:
        return None
    price = booking["price"]
    count = int((price * row["outcomes"] / Decimal(str(row["spend_usd"]))).to_integral_value(rounding=ROUND_DOWN))
    value = Decimal(count)
    if request["objective"] == "net_value":
        contribution = booking["contribution"] - Decimal(request["incentive_cost_usd"] or "0")
        value = count * contribution - price
    return {"price": price, "outcomes": count, "value": value}
