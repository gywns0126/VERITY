import pytest

from api.intelligence.display_verdict import apply_display_verdict, buy_signal_key
from api.vams.engine import _auto_buy_block_reason


def candidate(grade="BUY", confidence="firm"):
    return apply_display_verdict({
        "ticker": "AAPL", "currency": "USD", "recommendation": "BUY",
        "verity_brain": {"grade": grade, "grade_confidence": confidence,
                         "red_flags": {"has_critical": False, "auto_avoid": []}},
    })


@pytest.mark.parametrize(("grade", "confidence", "final", "eligible"), [
    ("BUY", "firm", "BUY", True), ("STRONG_BUY", "firm", "STRONG_BUY", True),
    ("STRONG_BUY", "soft", "BUY", True), ("BUY", "soft", "WATCH", False),
    ("CAUTION", "firm", "CAUTION", False),
])
def test_auto_entry_consumes_final_display(grade, confidence, final, eligible):
    stock = candidate(grade, confidence)
    assert stock["recommendation"] == final
    assert (_auto_buy_block_reason(stock, (grade, final)) is None) is eligible


@pytest.mark.parametrize("risk", [
    None, {}, {"auto_avoid": []}, {"has_critical": False}, {"has_critical": 0, "auto_avoid": []},
    {"has_critical": True, "auto_avoid": []}, {"has_critical": False, "auto_avoid": ["risk"]},
    {"has_critical": False, "auto_avoid": [], "auto_avoid_detail": [{"freshness": "STALE"}]},
    {"has_critical": False, "auto_avoid": [], "auto_avoid_detail": None},
])
def test_risk_requires_clear_evidence(risk):
    stock = candidate()
    stock["verity_brain"]["red_flags"] = risk
    assert _auto_buy_block_reason(stock, ("BUY", "BUY")) == "active_or_unverified_critical_risk"


def test_expired_detail_alone_does_not_deny_a_clear_current_risk_decision():
    stock = candidate()
    stock["verity_brain"]["red_flags"]["auto_avoid_detail"] = [{"freshness": "EXPIRED"}]
    assert _auto_buy_block_reason(stock, ("BUY", "BUY")) is None


@pytest.mark.parametrize("overrides, receipt", [
    ({"verity_brain": None}, ("BUY", "BUY")),
    ({"display_verdict": None}, ("BUY", "BUY")),
    ({"_carried": True}, ("BUY", "BUY")), ({}, None), ({}, ("STRONG_BUY", "BUY")),
    ({"display_verdict": {"owner": "analyst_fallback", "final": "BUY", "base_grade": "BUY"}}, ("BUY", "BUY")),
    ({"display_verdict": {"owner": "unavailable", "final": "BUY", "base_grade": "BUY"}}, ("BUY", "BUY")),
    ({"display_verdict": {"owner": "brain", "final": "WATCH", "base_grade": "BUY"}}, ("BUY", "BUY")),
    ({"display_verdict": {"owner": "brain", "final": "BUY", "base_grade": "CAUTION"}}, ("BUY", "BUY")),
    ({"display_verdict": {"owner": "brain", "final": "STRONG_BUY", "base_grade": "BUY"},
      "recommendation": "STRONG_BUY"}, ("BUY", "STRONG_BUY")),
])
def test_missing_stale_or_inconsistent_evidence(overrides, receipt):
    assert _auto_buy_block_reason({**candidate(), **overrides}, receipt)


@pytest.mark.parametrize(("stock", "key"), [
    ({"ticker": "005930", "currency": "KRW"}, ("005930", "KRW")),
    ({"ticker": "AAPL", "currency": "USD"}, ("AAPL", "USD")),
    ({"ticker": 5930, "currency": "KRW"}, None), ({"ticker": "", "currency": "USD"}, None),
    ({"ticker": "AAPL"}, None), ({"ticker": "AAPL", "currency": []}, None),
])
def test_entry_identity_includes_currency_and_exact_ticker(stock, key):
    assert buy_signal_key(stock) == key
