from copy import deepcopy

import pytest

from api.intelligence.display_verdict import apply_analysis_verdicts, capture_scored_brains


def candidate(ticker="005930", currency="KRW", grade="BUY"):
    return {
        "ticker": ticker, "currency": currency, "recommendation": "STRONG_BUY",
        "verity_brain": {"grade": grade, "brain_score": 70, "grade_confidence": "firm",
                         "red_flags": {"has_critical": False, "auto_avoid": []}},
    }


def capture(rows):
    results = [{"ticker": s["ticker"], **deepcopy(s["verity_brain"])} for s in rows]
    return capture_scored_brains(rows, results)


def test_failed_row_cannot_keep_a_buy_or_skip_the_following_row():
    broken, good = candidate(), candidate("AAPL", "USD")
    broken["timing"] = ["corrupt"]
    rows = [broken, good]
    assert apply_analysis_verdicts(rows, capture(rows)) == {("AAPL", "USD"): ("BUY", "BUY")}
    assert broken["recommendation"] == broken["display_verdict"]["final"] == "WATCH"
    assert broken["display_verdict"]["gates"] == ["display_verdict_error"]
    assert broken["analyst_view"] == "STRONG_BUY"
    assert good["recommendation"] == "BUY"


def test_failure_after_partial_display_mutation_preserves_analyst_observation():
    stock = candidate()
    stock.update(timing={"action": "SELL"}, technical=["corrupt"])
    assert apply_analysis_verdicts([stock], capture([stock])) == {}
    assert stock["display_verdict"]["owner"] == "unavailable"
    assert stock["display_verdict"]["analyst_view"] == "STRONG_BUY"
    assert stock["recommendation"] == "WATCH"


@pytest.mark.parametrize("change", ["missing_run", "old_score", "duplicate_raw", "duplicate_input",
                                    "duplicate_display", "cross_market", "fallback", "missing_score",
                                    "missing_confidence", "raw_critical", "late_critical"])
def test_missing_or_conflicting_current_decision_denies_entry(change):
    stock = candidate()
    rows = [stock]
    raw = {"ticker": stock["ticker"], **deepcopy(stock["verity_brain"])}
    if change == "fallback":
        raw["position_guide"] = {"rationale": "분석 오류"}
    if change == "raw_critical":
        raw["red_flags"]["has_critical"] = True
    if change == "cross_market":
        raw["currency"] = "USD"
    if change == "missing_score":
        del raw["brain_score"]
    if change == "missing_confidence":
        del raw["grade_confidence"]
    results = [raw, raw] if change == "duplicate_raw" else [raw]
    if change == "duplicate_input":
        rows.append(candidate(stock["ticker"], "USD"))
    scored = capture_scored_brains(rows, [] if change == "missing_run" else results)
    if change == "old_score":
        stock["verity_brain"]["brain_score"] = 72
    if change == "late_critical":
        stock["verity_brain"]["red_flags"]["has_critical"] = True
    if change == "duplicate_display":
        rows.append(deepcopy(stock))
    assert apply_analysis_verdicts(rows, scored) == {}
    assert all(row["recommendation"] == "WATCH" for row in rows)


def test_carried_record_cannot_mint_a_receipt_even_if_later_copy_loses_marker():
    stock = candidate()
    stock["_carried"] = {"reason": "opposite_market_scope"}
    scored = capture([stock])
    del stock["_carried"]
    assert apply_analysis_verdicts([stock], scored) == {}


def test_real_critical_avoid_and_valid_soft_demotion_remain_visible():
    avoid, soft = candidate(grade="AVOID"), candidate("AAPL", "USD", grade="STRONG_BUY")
    avoid["verity_brain"]["red_flags"] = {"has_critical": True, "auto_avoid": ["risk"]}
    soft["verity_brain"]["grade_confidence"] = "soft"
    assert apply_analysis_verdicts([avoid, soft], capture([avoid, soft])) == {
        ("AAPL", "USD"): ("STRONG_BUY", "BUY")
    }
    assert avoid["recommendation"] == "AVOID"
    assert soft["display_verdict"]["gates"] == ["soft_boundary"]

@pytest.mark.parametrize(("change", "expected"), [
    ("prior_display", "AVOID"), ("analyst", "CAUTION"), ("raw_brain", "AVOID"), ("broken", "AVOID"),
])
def test_incomplete_verdict_retains_the_strongest_known_caution(change, expected):
    stock = candidate()
    if change in ("prior_display", "broken"):
        stock["display_verdict"] = {"final": "AVOID"}
    if change == "analyst":
        stock["recommendation"] = "CAUTION"
    if change == "raw_brain":
        stock["verity_brain"]["grade"] = "AVOID"
    scored = capture([stock]) if change in ("broken", "raw_brain") else {}
    if change == "raw_brain":
        stock["verity_brain"]["grade"] = "BUY"
    if change == "broken":
        stock.update(timing={"action": "SELL"}, technical=["corrupt"])
    assert apply_analysis_verdicts([stock], scored) == {}
    assert stock["recommendation"] == stock["display_verdict"]["final"] == expected
    assert stock["display_verdict"]["owner"] == "unavailable"
