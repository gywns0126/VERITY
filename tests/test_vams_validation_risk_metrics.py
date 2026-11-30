"""VAMS validation risk_metrics wire — 2026-05-29.

risk_metrics.py wrapper (5/17 박힘, dead code) → VAMS validation 박음.
informational only — pass=None, overall verdict 영향 0.
Phase 2 Stress (9월) / Attribution (12-1월) sprint 박을 때 pass wire.

[[feedback_metavalidation_decompose]] — 자체 Sharpe (log) vs empyrical Sharpe (simple) cross.
[[project_data_audit_2026_05_27]] — dead code 4건 중 1건 회수.
"""
from __future__ import annotations

import json
from datetime import datetime

import pytest

from api.vams import validation

from api.vams.validation import (
    _daily_log_returns,
    _daily_simple_returns,
    compute_validation_report,
)


def test_simple_returns_basic():
    """simple returns = (b - a) / a."""
    series = [100.0, 110.0, 99.0]
    out = _daily_simple_returns(series)
    assert len(out) == 2
    assert abs(out[0] - 0.10) < 1e-9
    assert abs(out[1] - (-0.10)) < 1e-9


def test_simple_returns_skip_invalid():
    """0 / 음수 박은 부분 skip."""
    series = [100.0, 0.0, 110.0, -1.0, 120.0]
    out = _daily_simple_returns(series)
    # (0,0)→skip, (0,110)→skip (a=0), (110,-1)→skip, (-1,120)→skip
    assert out == []


def test_log_vs_simple_returns_diff():
    """log returns ≠ simple returns 박음 — cross-validation 의미 확보."""
    series = [100.0, 110.0]
    log = _daily_log_returns(series)
    simple = _daily_simple_returns(series)
    assert log[0] != simple[0]


def test_validation_report_new_keys_insufficient_data():
    """snapshots 없을 때도 신 4 키 박혀 있어야 (overall=INSUFFICIENT_DATA)."""
    # 빈 snapshots_dir 박음 (실재 X 디렉토리)
    report = compute_validation_report(
        portfolio={},
        history=[],
        snapshots_dir="/tmp/__verity_nonexistent_snapshots__",
    )
    assert report["overall"] == "INSUFFICIENT_DATA"
    assert report["window"]["validation_start_configured"] == "2026-08-09"
    assert report["window"]["used_by_gate"] is True
    assert report["legacy_diagnostic"]["used_by_gate"] is False
    assert report["sample_checks"]["gate_binding"] is False
    assert report["_meta"]["score_system"]["is_operational"] is True
    gate_meta = report["_meta"]["gate_metrics"]
    assert gate_meta["required_count"] == 9
    assert gate_meta["measured_count"] + len(gate_meta["missing"]) == 9
    metrics = report["metrics"]
    # 신 4 키 박혀 있어야
    for k in ("sortino", "calmar", "alpha_beta", "capture_ratios"):
        assert k in metrics, f"신 키 박혀 있지 X: {k}"
        assert metrics[k]["pass"] is None, f"{k} pass=None 박혀 있어야 (informational)"
        assert "note" in metrics[k], f"{k} note 박혀 있어야"


def test_validation_report_sharpe_cross_field():
    """sharpe 박은 dict 에 empyrical_cross_simple 박혀 있어야."""
    report = compute_validation_report(
        portfolio={},
        history=[],
        snapshots_dir="/tmp/__verity_nonexistent_snapshots__",
    )
    assert "empyrical_cross_simple" in report["metrics"]["sharpe"]


def test_overall_verdict_unaffected_by_informational_metrics():
    """신 4 informational 키 박혀도 overall 영향 0 박혀야."""
    report = compute_validation_report(
        portfolio={},
        history=[],
        snapshots_dir="/tmp/__verity_nonexistent_snapshots__",
    )
    # pass=None 박힌 박은 computed 박은 부분에서 자동 제외
    metrics = report["metrics"]
    info_keys = ["sortino", "calmar", "alpha_beta", "capture_ratios"]
    for k in info_keys:
        assert metrics[k]["pass"] is None
    # overall 박은 부분 = INSUFFICIENT_DATA (snapshots 없음) — 신 키 영향 0
    assert report["overall"] == "INSUFFICIENT_DATA"


def test_low_sample_is_reported_but_not_used_as_a_gate(tmp_path, window_now):
    for day, asset, kospi in [
        ("2026-08-09", 10_000_000, 2500),
        ("2026-08-10", 10_100_000, 2510),
        ("2026-08-11", 10_200_000, 2520),
    ]:
        (tmp_path / f"{day}.json").write_text(json.dumps({
            # This case requires three measured dates. A legacy raw-only file
            # cannot supply the adjusted NAV or clock needed for this assertion.
            "vams": {"total_asset": asset, "adjusted_performance": {
                "computed_at": f"{day} 18:00", "adjusted_total_asset": asset,
            }},
            "market_summary": {"kospi": {"value": kospi}},
        }), encoding="utf-8")

    report = compute_validation_report(
        portfolio={},
        history=[],
        snapshots_dir=str(tmp_path),
        start_date="2026-08-09",
    )
    assert report["sample_checks"]["days_ok"] is False
    assert report["sample_checks"]["gate_binding"] is False
    assert report["metrics"]["cumulative_return"]["pass"] is not None
    assert report["_meta"]["evidence_status"] == "STATISTICALLY_UNINFORMATIVE"
    assert report["_meta"]["gate_metrics"]["required_count"] == 9


def _valuation(at, raw, adjusted, kospi):
    return {
        "vams": {"total_asset": raw, "adjusted_performance": {
            "computed_at": at, "adjusted_total_asset": adjusted, "gap_pp": 99.99,
        }},
        "market_summary": {"kospi": {"value": kospi}},
    }


def _save_snapshot(directory, day, portfolio):
    (directory / f"{day}.json").write_text(json.dumps(portfolio), encoding="utf-8")


@pytest.fixture
def window_now(monkeypatch):
    monkeypatch.setattr(validation, "now_kst", lambda: datetime.fromisoformat("2026-11-30T18:23:45+09:00"))
    calls = []

    def describe(start, end):
        calls.append((start, end))
        return {"advisory_only": True, "window": [start, end - 4], "coverage": "partial"}

    from api.vams import regime_context
    monkeypatch.setattr(regime_context, "describe", describe)
    return calls


def test_report_uses_later_current_as_same_day_replacement_and_pairs_cost_endpoints(tmp_path, window_now):
    _save_snapshot(tmp_path, "2026-11-26", _valuation("2026-11-26 18:00", 200, 100, 100))
    _save_snapshot(tmp_path, "2026-11-30", _valuation("2026-11-30 17:03", 220, 107, 95))
    current = _valuation("2026-11-30 18:23", 240, 115, 95)

    report = compute_validation_report(current, [], str(tmp_path))

    assert report["window"]["days"] == 2
    assert report["window"]["current_valuation_used"] is True
    assert report["window"]["last_valuation_at"] == "2026-11-30T18:23:00+09:00"
    assert window_now == [(20261126, 20261130)]
    assert report["regime_context"]["coverage"] == "partial"
    cost = report["metrics"]["cost_efficiency"]
    assert (cost["raw_return_pct"], cost["adjusted_return_pct"], cost["gap_pp_total"], cost["alpha_pp"]) == (20, 15, 5, 20)
    assert (cost["window_start"], cost["window_end"], cost["cost_to_alpha_ratio"], cost["pass"]) == (
        "2026-11-26", "2026-11-30", .25, True,
    )


@pytest.mark.parametrize("current", [
    _valuation("2026-11-30 17:03", 240, 115, 95),
    _valuation("2026-11-30 18:22", 240, 115, 95),
    dict(_valuation("2026-11-30 18:23", 240, 115, 95), updated_at="2026-11-30T18:24:00+09:00"),
    _valuation("2026-11-30 18:23", None, 115, 95),
    _valuation("2026-11-30 18:23", 240, None, 95),
    _valuation("2026-11-30 18:23", 240, 115, None),
    _valuation("2026-11-30 18:25", 240, 115, 95),
    _valuation("2026-11-29 17:03", 240, 115, 95),
    _valuation("2026-11-30", 240, 115, 95),
])
def test_discard_old_incomplete_or_future_inflight_nav(tmp_path, window_now, current):
    _save_snapshot(tmp_path, "2026-11-26", _valuation("2026-11-26 18:00", 200, 100, 100))
    _save_snapshot(tmp_path, "2026-11-30", _valuation("2026-11-30 18:22", 220, 107, 95))
    _save_snapshot(tmp_path, "2026-11-29", _valuation("2026-11-26 18:00", 200, 100, 100))
    _save_snapshot(tmp_path, "2026-12-01", _valuation("2026-12-01 18:00", 280, 200, 100))

    report = compute_validation_report(current, [], str(tmp_path))

    assert report["window"]["days"] == 2
    assert report["window"]["current_valuation_used"] is False
    assert report["window"]["last_valuation_at"] == "2026-11-30T18:22:00+09:00"
    assert report["metrics"]["cumulative_return"]["vams_return_pct"] == 7


def test_cost_missing_at_endpoint_cannot_use_other_dates_or_stored_gap(tmp_path, window_now):
    _save_snapshot(tmp_path, "2026-11-25", _valuation("2026-11-25 18:00", None, 100, 100))
    _save_snapshot(tmp_path, "2026-11-26", _valuation("2026-11-26 18:00", 200, 100, 100))
    current = _valuation("2026-11-30 18:23", 240, 115, 95)

    report = compute_validation_report(current, [], str(tmp_path))

    assert report["window"]["days"] == 3
    cost = report["metrics"]["cost_efficiency"]
    assert cost["window_start"] == "2026-11-25"
    assert cost["alpha_pp"] == 20
    assert cost["gap_pp_total"] is None and cost["cost_to_alpha_ratio"] is None and cost["pass"] is None
    assert "cost_efficiency" in report["_meta"]["gate_metrics"]["missing"]


def test_report_labels_closed_episode_count_separately_from_initial_risk(tmp_path):
    history = []
    for idx, pnl in enumerate([100, -100, 200]):
        history.extend([{"ticker": str(idx), "type": "BUY", "date": "2026-11-26", "quantity": 1},
                        {"ticker": str(idx), "type": "SELL", "date": "2026-11-27", "pnl": pnl}])

    response = compute_validation_report({}, history, str(tmp_path))
    detectability = response["_meta"]["min_detectable"]
    assert detectability["observed_closed_episodes"] == 3
    assert detectability["n"] is None and detectability["effect_r"] is None
    assert detectability["effect_r_if_independent"] is not None
    expectancy = response["metrics"]["expectancy"]
    assert expectancy["r_basis"] == "pnl_per_average_realized_loss"
    assert expectancy["expectancy_r"] == .667 and expectancy["entry_risk_expectancy_r"] is None
