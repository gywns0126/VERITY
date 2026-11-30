import pytest

from api.vams.holding_metadata_backfill import run


def frame(records):
    return {
        "analysis_provenance": {"analysis_run_id": "123"},
        "recommendations": records,
        "vams": {"holdings": [{"ticker": "005930", "currency": "KRW"}]},
    }


REC = {"ticker": "005930", "currency": "KRW", "sector": "Technology",
       "backtest": {"beta": 0.0}, "multi_factor": {"quant_factors": {"quality": 80}}}


@pytest.mark.parametrize("records", [[], None, [dict(REC, currency="USD")], [REC, REC],
                                      [dict(REC, _carried={"as_of": "2026-10-01"})]])
def test_incomplete_generation_cannot_backfill_from_an_older_recommendation(records):
    portfolio = frame(records)
    result = run(portfolio)
    assert result["filled"] == 0
    assert result["missing_source"] == ["005930"]
    assert "sector" not in portfolio["vams"]["holdings"][0]


def test_backfill_uses_matching_market_once_and_preserves_existing_holdings():
    portfolio = frame([dict(REC, currency="USD", sector="Other"), REC])
    holding = portfolio["vams"]["holdings"][0]
    holding.update(sector="Existing", quantity=7, multi_factor=None)
    assert run(portfolio)["filled"] == 1
    assert holding["sector"] == "Existing" and holding["quantity"] == 7
    assert holding["beta"] == 0.0 and holding["multi_factor"]["quant_factors"] == {"quality": 80}
    assert holding["meta_backfill"]["analysis_run_id"] == "123"
    assert run(portfolio)["filled"] == 0


def test_nonfinite_risk_inputs_stay_missing():
    portfolio = frame([dict(REC, beta=float("nan"), multi_factor={"quant_factors": {
        "quality": False, "momentum": float("inf")}})])
    run(portfolio)
    holding = portfolio["vams"]["holdings"][0]
    assert "beta" not in holding and "multi_factor" not in holding
