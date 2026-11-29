"""The operator estimate must show spending above a budget."""
import pytest

from api.main import _build_cost_monitor


@pytest.mark.parametrize(("calls", "expected", "at_limit"), [
    (0, 0, False), (198, 99, False), (200, 100, True), (250, 125, True),
])
def test_api_estimate_can_exceed_the_budget(monkeypatch, calls, expected, at_limit):
    monkeypatch.setenv("COST_PERPLEXITY_PER_CALL_USD", "0.50")
    monkeypatch.setenv("COST_PERPLEXITY_BUDGET_USD", "50")
    monkeypatch.setenv("COST_TARGET_MONTHLY_KRW", "10000000")
    output = _build_cost_monitor({}, "quick", "quick", {}, {"perplexity_calls": calls})
    estimate = output["estimated_cost"]
    assert output["budget"]["variable_caps_usd"]["perplexity_api"] == 50
    assert output["budget"]["api_monthly_ceiling_usd"] == 100
    assert estimate["breakdown_usd"]["perplexity_api"] == expected
    assert estimate["variable_usd"] == expected
    assert estimate["api_ceiling_reached_by_estimate"] is at_limit
    if at_limit:
        assert estimate["status"] == "critical"
