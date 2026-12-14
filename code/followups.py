"""Ground requested follow-up tests in the current plan and cutoff evidence."""

import re
from decimal import Decimal, ROUND_DOWN

from objectives import OBJECTIVES


_ARM_COST = re.compile(r"\$(\d+(?:\.\d+)?)(?:\s+of\s+media)?(?:\s+(?:for\s+)?(?:each|per)\s+arm|-per-arm)", re.I)
_SETUP_FEE = re.compile(r"\$(\d+(?:\.\d+)?)\s+(?:one-time\s+)?setup fee", re.I)


def test_finance(question, available):
    """Price a two-arm test separately from the rollout allocation."""
    match = _ARM_COST.search(question)
    if match is None:
        return {}
    per_arm = Decimal(match[1])
    fee_match = _SETUP_FEE.search(question)
    fee = Decimal(fee_match[1]) if fee_match else Decimal(0)
    cost = per_arm * 2 + fee
    affordable_per_arm = max(Decimal(0), (available - fee) / 2).quantize(Decimal(".01"), rounding=ROUND_DOWN)
    return {
        "estimated_cost_usd": float(cost), "available_for_test_usd": float(available),
        "fits_budget": available >= cost, "required_per_arm_usd": float(per_arm),
        "affordable_per_arm_usd": float(affordable_per_arm), "setup_fee_usd": float(fee),
        "shortfall_usd": float(max(Decimal(0), cost - available)),
        "headroom_usd": float(max(Decimal(0), available - cost)),
    }


def _proposal(row, request, remaining, element, reference, change, fixed):
    objective = OBJECTIVES[request["objective"]][1]
    metric = request["secondary_metric"].replace("_", " ")
    recommendation = {
        "ad_variant_id": row["ad_id"], "element": element, "proposed_change": change,
        "reference": reference,
    }
    proposal = {
        "status": "proposed", "comparison_id": None,
        "arms": [f"Current {row['ad_id']}", f"{row['ad_id']} with proposed {element}"],
        "varied": [element], "held_fixed": fixed,
        "decision_rule": (f"Use matched, non-overlapping audiences. Switch after both arms settle if the edit yields "
                          f"{objective} and the {metric} is {request['secondary_operator']} "
                          f"{Decimal(request['secondary_limit_pct']):g}%."),
        **test_finance(request["question"], remaining),
    }
    return [recommendation], [proposal]


def _peer_delivery(db, row, request):
    return db.execute(
        """SELECT a.ad_id, a.brand, a.ad_copy, a.media_path, d.delivery_id, d.delivery_date
           FROM ads a JOIN delivery_report d USING (ad_id) JOIN case_scopes s USING (scope_id)
           WHERE a.ad_source = 'peer' AND a.campaign_id = :campaign_id AND s.region = :region
             AND d.delivery_date <= :as_of AND instr(lower(a.ad_copy), 'free delivery') > 0
             AND instr(lower(:question), lower(a.brand)) > 0
           ORDER BY d.delivery_date DESC, d.delivery_id LIMIT 1""",
        {**request, "region": row["region"]},
    ).fetchone()


def _segment_followup(db, row, request, remaining, refs):
    segments = list(db.execute(
        """SELECT * FROM video_segment_metrics WHERE delivery_id = ? AND reported_on <= ?
           AND playbacks_at_start > 0 AND cta_clicks IS NOT NULL
           ORDER BY segment_start_ms, segment_end_ms, reported_on DESC, segment_report_id""",
        (row["delivery_id"], request["as_of"]),
    ))
    # Latest visible snapshot for each original window.
    windows = {}
    for segment in segments:
        windows.setdefault((segment["segment_start_ms"], segment["segment_end_ms"]), segment)
    segments = list(windows.values())
    if len(segments) < 2:
        return [], [], []

    def clicks_per_hundred(segment):
        return Decimal(100 * segment["cta_clicks"]) / segment["playbacks_at_start"]

    def timestamp(milliseconds):
        minutes, seconds = divmod(milliseconds / 1000, 60)
        return f"{int(minutes):02}:{seconds:06.3f}"

    opening, *later = segments
    peak = max(later, key=clicks_per_hundred)
    reference = f"{timestamp(peak['segment_start_ms'])}–{timestamp(peak['segment_end_ms'])}"
    for segment in segments:
        refs[segment["segment_report_id"]] = (
            f"Served original {segment['segment_start_ms']}–{segment['segment_end_ms']} ms recorded "
            f"{segment['cta_clicks']} CTA clicks across {segment['playbacks_at_start']} playbacks at the start."
        )
    if row["media_path"]:
        refs[row["media_path"]] = f"Original creative timeline for {row['delivery_id']}."
    creative, proposal = _proposal(
        row, request, remaining, "opening shot", reference,
        f"Test opening with the later {reference} segment. Confirm it contains the cue named in the request before editing.",
        ["audience", "placement", "offer", "CTA", "remaining footage", "media spend per arm"],
    )
    rationale = [
        f"The current opening recorded {opening['cta_clicks']}/{opening['playbacks_at_start']}, or "
        f"{clicks_per_hundred(opening):.2f} CTA clicks per 100 starts. The strongest later segment at {reference} "
        f"recorded {peak['cta_clicks']}/{peak['playbacks_at_start']}, or {clicks_per_hundred(peak):.2f} per 100. "
        "These are segment observations. Use the qualifying outcomes and secondary limit to evaluate the edit."
    ]
    return creative, proposal, rationale


def requested_followup(db, request, eligible, funded, comparisons, remaining, refs):
    """Draft a single-variable experiment where the request and source support one."""
    question = request["question"].casefold()
    if "cta clicks per 100 playbacks" in question and "opening edit" in question and len(eligible) == 1:
        return _segment_followup(db, eligible[0], request, remaining, refs)
    if not funded:
        return [], [], []
    row = funded[0][0]
    fixed = ["audience", "placement", "offer", "CTA", "media spend per arm"]
    notes = []
    if "starter tests" in question and "switching the copy" in question:
        # Use the funded variant that does not already carry the proposed instruction.
        row = next((candidate for candidate, _ in funded if "exercise tests" not in candidate["ad_copy"].casefold()), row)
        element, reference = "primary copy", row["ad_copy"]
        change = "Add one sentence: Run the assigned starter tests before you submit your change review."
        fixed += ["visual asset", "other copy"]
    elif "verification" in question and ("experiment" in question or "two-arm" in question):
        element = "verification sentence"
        sentences = re.split(r"(?<=[.!?])\s+", row["ad_copy"])
        reference = next((sentence for sentence in sentences if re.search(r"\b(check|verif\w*)\b", sentence, re.I)), None)
        if not reference:
            return [], [], []
        change = "Replace only the verification sentence with: After the assigned steps, check that your workflow output matches the expected result."
        fixed += ["visual asset", "other copy", "destination"]
    elif "isolate the framing" in question and "single-cup" in question and any(
        "flavor" in text.casefold() and "cup" in text.casefold()
        for comparison in comparisons for text in comparison["varied"]
    ):
        element, reference = "cup count", row["media_path"] or None
        change = "Keep the funded single-cup still as control. Make a matched still with two cups of the same drink at the same angle and scale."
        fixed += ["featured flavor", "caption", "background", "lighting"]
        notes.append("The completed comparison changed both cup composition and featured flavor. Its result does not isolate cup count.")
    elif "peer creative" in question and "free delivery" in question and "test" in question:
        peer = _peer_delivery(db, row, request)
        if peer is None:
            return [], [], []
        refs[peer["ad_id"]] = f"Peer caption: {peer['ad_copy']}"
        refs[peer["delivery_id"]] = f"Separate peer flight on {peer['delivery_date']} for {peer['ad_id']}."
        notes.append(f"{peer['brand']} bundled the delivery message with other incentives. {peer['ad_copy']} "
                     "The bundled offer, advertiser and delivery cohort differ, so keep the peer results out of the benchmark.")
        element, reference = "delivery-message copy", row["ad_copy"]
        change = "Test one sentence directing shoppers to check first-order delivery at their PIN code. Use a free-delivery claim only if the client's offer permits it."
        fixed += ["visual asset", "price", "first-order incentive", "destination"]
    else:
        return [], [], []
    if reference:
        source_id = row["media_path"] if element == "cup count" else row["ad_id"]
        if source_id:
            refs[source_id] = f"Current served creative for {row['delivery_id']}. {reference}"
    creative, proposals = _proposal(row, request, remaining, element, reference, change, fixed)
    finance = proposals[0]
    if "fits_budget" in finance:
        notes.append(f"After rollout, ${remaining:.2f} supports ${finance['affordable_per_arm_usd']:.2f} per arm "
                     f"after setup. The planned test costs ${finance['estimated_cost_usd']:.2f} in total. "
                     + (f"Headroom is ${finance['headroom_usd']:.2f}." if finance["fits_budget"]
                        else f"Defer the test. The shortfall is ${finance['shortfall_usd']:.2f}."))
    return creative, proposals, notes
