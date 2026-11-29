"""Offline replay of the candidate fallback without starting collectors."""
import pytest


@pytest.mark.parametrize(("technical", "oversold"), [
    ({}, False), ({"rsi": None}, False), ({"rsi": "unavailable"}, False),
    ({"rsi": False}, False), ({"rsi": float("-inf")}, False),
    ({"rsi": 0}, True), ({"rsi": 35.0}, True), ({"rsi": 35.1}, False),
])
def test_rsi_only_contributes_when_observed_and_oversold(technical, oversold):
    from api.main import _apply_fallback_judgments

    rows = [
        {"technical": technical, "multi_factor": {"multi_score": 50}, "per": 8},
        {"technical": {"rsi": 50}, "multi_factor": {"multi_score": 65}},
        {"recommendation": "WATCH", "ai_verdict": "unchanged", "gold_insight": "original"},
    ]
    _apply_fallback_judgments(rows)
    assert [row["recommendation"] for row in rows] == ["WATCH", "BUY", "WATCH"]
    assert ("과매도" in rows[0]["gold_insight"]) == oversold
    assert "PER 8배 저평가" in rows[0]["gold_insight"]
    assert rows[2]["gold_insight"] == "original"
