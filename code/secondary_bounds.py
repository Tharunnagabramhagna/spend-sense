"""Evaluate the cutoff-only authorization rule for a fixed routing audit."""

import re
from decimal import Decimal, ROUND_FLOOR


_NUMBER_WORDS = {word: number for number, word in enumerate("zero one two three four five six seven eight nine ten".split())}
_NUMBER = r"(\d+|" + "|".join(_NUMBER_WORDS) + ")"
_AUDIT_LANGUAGE = re.compile(r"\brouting audit for the ([a-z-]+) delivery\b", re.IGNORECASE)
_AUTHORIZATION = re.compile(
    r"\brequire the ([a-z-]+) variant['’]s worst[- ]case rate to be at or below "
    r"(?:the )?(\d+(?:\.\d+)?)% limit before spending\b",
    re.IGNORECASE,
)
_COHORT = re.compile(
    rf"\bfixed {_NUMBER}[- ]checkout cohort:\s*{_NUMBER} (?:have|has) been adjudicated "
    rf"and {_NUMBER} (?:are|is) unresolved\b",
    re.IGNORECASE,
)
_RECONCILIATION = re.compile(
    rf"\beach unresolved checkout can add at most {_NUMBER} misroutes? "
    rf"and (?:that )?the denominator stays {_NUMBER}\b",
    re.IGNORECASE,
)
_HANDOFF = re.compile(
    rf"\baudit handoff records {_NUMBER} misroutes? among the {_NUMBER} adjudicated checkouts\b",
    re.IGNORECASE,
)
_TREATMENT = re.compile(r"\bthis is the [^.]*\btreatment\b", re.IGNORECASE)
_COPY_CHANGE = re.compile(r"\bcopy language from [a-z-]+ to ([a-z-]+)\b", re.IGNORECASE)


def _parse_count(token):
    return int(token) if token.isdecimal() else _NUMBER_WORDS[token.casefold()]


def _authorized_audit(request):
    if request["secondary_metric"] != "live_mode_misrouting_rate" or request["secondary_operator"] != "<=":
        return None

    question = request["question"]
    matches = [pattern.findall(question) for pattern in (
        _AUDIT_LANGUAGE, _AUTHORIZATION, _COHORT, _RECONCILIATION, _HANDOFF,
    )]
    if any(len(match) != 1 for match in matches):
        return None
    language, authorization, cohort, reconciliation, handoff = (match[0] for match in matches)
    limit = Decimal(request["secondary_limit_pct"])
    if authorization[0].casefold() != language.casefold() or Decimal(authorization[1]) != limit:
        return None

    denominator, adjudicated, unresolved = map(_parse_count, cohort)
    max_per_checkout, reconciled_denominator = map(_parse_count, reconciliation)
    known_events, handoff_adjudicated = map(_parse_count, handoff)
    if (denominator <= 0 or denominator != adjudicated + unresolved or denominator != reconciled_denominator
            or adjudicated != handoff_adjudicated or known_events > adjudicated or max_per_checkout != 1
            or not 0 <= limit <= 100):
        return None

    return language.casefold(), denominator, known_events, unresolved, limit


def language_treatment(assignments, language):
    comparisons = set()
    for comparison_id, changed_element in assignments:
        target_language = _COPY_CHANGE.search(changed_element)
        if _TREATMENT.search(changed_element) and target_language and target_language[1].casefold() == language:
            comparisons.add(comparison_id)
    return next(iter(comparisons)) if len(comparisons) == 1 else None


def authorize_pending_secondary_bounds(db, request, scored):
    """Set an authorization bound for the one pending delivery the request can substantiate."""
    def assignments(delivery_id):
        return db.execute("""SELECT comparison_id, changed_element FROM ab_tests
            WHERE delivery_id = ? AND reported_on <= ?""", (delivery_id, request["as_of"]))

    apply_pending_secondary_bounds(request, scored, assignments)


def apply_pending_secondary_bounds(request, scored, assignments):
    audit = _authorized_audit(request)
    if audit is None:
        return
    language, denominator, known_events, unresolved, limit = audit

    # The cutoff-filtered report must be pending for the exact cohort, and the
    # available comparison must identify the delivery as the requested language arm.
    matches = []
    for delivery in scored:
        if (delivery["eligible"] and delivery["secondary_status"] == "pending"
                and delivery["secondary_report_id"] and delivery["secondary_numerator"] is None
                and delivery["secondary_denominator"] == denominator):
            comparison = language_treatment(assignments(delivery["delivery_id"]), language)
            if comparison is not None:
                matches.append((delivery, comparison))
    if len(matches) != 1:
        return

    delivery, comparison = matches[0]
    worst_count = known_events + unresolved
    max_events = int((limit * denominator / 100).to_integral_value(rounding=ROUND_FLOOR))
    remaining_headroom = max_events - known_events
    delivery["secondary_bounds"] = {
        "best_case_pct": float(Decimal(known_events * 100) / denominator),
        "worst_case_pct": float(Decimal(worst_count * 100) / denominator),
        "known_events": known_events,
        "unresolved_count": unresolved,
        "denominator": denominator,
        "max_additional_events": remaining_headroom if remaining_headroom >= 0 else None,
        "required_resolution_count": max(0, unresolved - remaining_headroom) if remaining_headroom >= 0 else None,
        "comparison_id": comparison,
        "authorization": "worst_case_at_cutoff",
    }
    delivery["meets_limit"] = worst_count <= max_events
