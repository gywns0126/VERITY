"""Verify source clocks at the scoring boundary, without collector or trading calls."""
from datetime import datetime, timedelta
import json

from api.utils.analysis_input_quality import attach_new_listings, filter_macro_inputs
from api.intelligence import market_horizon
from api.intelligence.verity_brain import _compute_macro_multiplier, _detect_bubble_signals

NOW = datetime.fromisoformat("2026-12-03T19:14:32+09:00")
LIMITS = {"macro_snapshot": 360, "new_listings": 12960}


def row(value, period, last_fetch, reused=False):
    return {"value": value, "source_as_of": period, "last_successful_at": last_fetch,
            "as_of": last_fetch, "as_of_kind": "fetched_at", "reused": reused}


def test_repacked_cape_cannot_reach_bubble_or_sizing_but_fresh_sibling_can(monkeypatch):
    now = NOW.isoformat()
    cape = row(38.21, "2026-11-23", "2026-11-24T09:02:45+09:00", reused=True)
    vix = row(28, "2026-12-03", now)
    raw = {"fred": {"cape": cape}, "vix": vix, "market_mood": {"score": 100}}
    snap = {"collected_at": now, "collector_meta": {"macro": {
        "fetched_at": now, "last_successful_at": cape["last_successful_at"], "reused": True}},
        "diagnostics": {"used_prev_snapshot": [], "reused_macro_fields": ["fred.cape"]}}
    view, audit = filter_macro_inputs(raw, snap, NOW, LIMITS)
    assert audit["blocked_fields"] == ["fred.cape"]
    assert audit["fields"]["fred.cape"]["observed_at"] == "2026-11-23"
    assert audit["fields"]["fred.cape"]["last_successful_at"] == cape["last_successful_at"]
    assert "cape" not in view["fred"] and raw["fred"]["cape"] == cape
    assert view["vix"] == vix and view["market_mood"]["score"] == 40
    pf = {"macro": view, "analysis_input_quality": {"macro": audit},
          "market_horizon": {"cycle_stage": "euphoria", "cape_percentile": 99}}
    monkeypatch.setattr(market_horizon, "_load_horizon_state", lambda: {"cycle_stage": "euphoria"})
    monkeypatch.setattr(market_horizon, "_alert_stage_change", lambda *args: None)
    monkeypatch.setattr(market_horizon, "_alert_signal_thresholds", lambda *args: None)
    pf["market_horizon"] = market_horizon.compute_market_horizon(pf)
    assert pf["market_horizon"]["cycle_stage"] == "unknown"
    assert pf["market_horizon"]["cape_percentile"] is None
    assert _detect_bubble_signals(pf)["severity"] == 0
    assert _compute_macro_multiplier({}, pf)[1]["cape_penalty"] == 0


def test_whole_failed_recollection_does_not_renew_aggregates():
    now = NOW.isoformat()
    snap = {"collected_at": now, "diagnostics": {"used_prev_snapshot": ["macro"]},
            "collector_meta": {"macro": {"fetched_at": (NOW - timedelta(hours=7)).isoformat()}}}
    view, audit = filter_macro_inputs({"market_mood": {"score": 98}}, snap, NOW, LIMITS)
    assert view == {} and audit["reason"] == "block_expired"
    del snap["collector_meta"]
    assert filter_macro_inputs({"market_mood": {"score": 98}}, snap, NOW, LIMITS)[0] == {}


def test_reuse_boundaries_retain_actual_observation_and_reject_fetch_clock_substitution():
    fetch = (NOW - timedelta(hours=6)).isoformat()
    current = row(35, "2026-11-30", fetch, reused=True)
    for period, successful, reason in (
            ("2026-11-30", fetch, None),
            ("2026-11-29", fetch, "expired"),
            (None, NOW.isoformat(), "missing_observation"),
            ("2026-12-04", fetch, "future_observation"),
            ("2026-11-30", (NOW-timedelta(hours=6, seconds=1)).isoformat(), "reuse_expired")):
        case = {**current, "source_as_of": period, "last_successful_at": successful}
        view, audit = filter_macro_inputs({"fred": {"cape": case}}, None, NOW, LIMITS)
        assert ("cape" in view.get("fred", {})) is (reason is None)
        assert audit["fields"]["fred.cape"]["reason"] == reason


def test_rolling_listing_cutoff_does_not_refresh_with_the_analysis(tmp_path):
    path = tmp_path / "new_listings.json"
    boundary = NOW - timedelta(days=9)
    pf = {"new_listings": {"recent_3m_count": 999}}
    quality = {"macro": {"status": "complete"}}
    for cutoff, valid in ((boundary, True), (boundary-timedelta(seconds=1), False),
                          (NOW+timedelta(seconds=1), False)):
        observed = cutoff.strftime("%Y-%m-%dT%H:%M:%S%z")
        doc = {"_meta": {"collected_at": observed}, "recent_3m_count": 0,
               "baseline_5y_count": 5, "published_at": NOW.isoformat()}
        path.write_text(json.dumps(doc))
        attach_new_listings(pf, path, quality, LIMITS, NOW)
        assert ("new_listings" in pf) is valid
        assert quality["input_status"] == ("complete" if valid else "partial")
        assert quality["new_listings"]["observed_at"] == observed
    path.unlink()
    attach_new_listings(pf, path, quality, LIMITS, NOW)
    assert "new_listings" not in pf and quality["new_listings"]["reason"] == "missing_observation"


def test_multifactor_receipt_is_the_consumed_delta_even_at_the_zero_floor():
    from api.main import _score_with_macro_penalty

    macro = {"fred": {"dgs10": {"change_5d_pp": 0.2}}}
    receipt = {}
    result = _score_with_macro_penalty(
        fundamental_score=5, macro=macro, ticker="TEST", receipt=receipt,
        technical={}, sentiment={}, flow={}, macro_mood={},
    )
    actual = receipt["multifactor_fundamental_by_ticker"]["TEST"]
    assert actual == {"source_field": "fred.dgs10", "rule_penalty": 15,
                      "before": 5, "after": 0, "applied_delta": -5}
    assert result["factor_breakdown"]["fundamental"] == actual["after"]


def test_expired_rate_is_not_a_multifactor_deduction_even_with_a_fresh_sibling():
    from api.main import _score_with_macro_penalty

    expired = dict(row(4.2, "2026-11-01", NOW.isoformat(), reused=True), change_5d_pp=0.25)
    raw = {"fred": {"dgs10": expired}, "vix": row(20, "2026-12-03", NOW.isoformat())}
    macro, receipt = filter_macro_inputs(raw, None, NOW, LIMITS)
    _score_with_macro_penalty(fundamental_score=70, macro=macro, ticker="TEST", receipt=receipt,
                              technical={}, sentiment={}, flow={}, macro_mood={})
    actual = receipt["multifactor_fundamental_by_ticker"]["TEST"]
    assert actual["source_field"] is None and actual["applied_delta"] == 0
    assert actual["after"] == 70
