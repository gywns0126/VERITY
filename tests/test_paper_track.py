# -*- coding: utf-8 -*-
"""paper_track — 사전등록 규칙 가상 집행 계약 (E1/E2/E3/E5/S1/X1/X2/X3 + 상태 영속)."""
import json
import os
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

import api.execution.paper_track as pt


def _rec(tk="005930", final="BUY", aligned=True, price=10_000.0, brain=70, avg_vol=200_000,
         badge=None, critical=False, name=None):
    return {
        "ticker": tk, "name": name or f"종목{tk}", "current_price": price,
        "recommendation": badge or final,
        "display_verdict": {"final": final, "aligned": aligned, "gates": []},
        "verity_brain": {"brain_score": brain, "position_guide": {"recommended_pct": 3},
                          "red_flags": {"has_critical": critical}},
        "trends": {"1m": {"avg_volume": avg_vol}},
    }


def _quote(ticker, price, now):
    observed = min(now - timedelta(seconds=10), now.replace(hour=15, minute=30, second=0))
    return {"source": "kis", "symbol": f"{ticker}.KS", "price": price,
            "observed_at": observed.isoformat(),
            "available_at": now.isoformat()}


def _run(analyzed, tmp, exposure=0.5, source_as_of=None, observed=None):
    now = pt._now()
    today = now.date().isoformat()
    rows = []
    for row in analyzed:
        price = row.get("price", row.get("current_price"))
        raw_bar = {"price_source": "yfinance.history", "price_time_kind": "daily_bar_start",
                   "price_bar_as_of": f"{today}T00:00:00+09:00", "price_bar_date": today,
                   "price_bar_value": price, "volume": 200_000}
        rows.append({**raw_bar, **row})
    if observed is None:
        def observed(tickers, _, now):
            return {row["ticker"]: _quote(row["ticker"], row.get("price", row.get("current_price")), now)
                    for row in rows if row["ticker"] in tickers}
    with patch.object(pt, "_fetch_moderation_exposure", return_value=exposure), patch.object(
        pt, "_observed_quotes", side_effect=observed,
    ):
        return pt.run_paper_track(rows, str(tmp), source_as_of=source_as_of or now.isoformat())


def _regular_runs(rows, tmp_path, monkeypatch, day="2026-09-04", observed=None):
    _clock(monkeypatch, f"{day}T13:00:00+09:00")
    first = _run(rows, tmp_path, observed=observed)
    _clock(monkeypatch, f"{day}T13:01:00+09:00")
    return first, _run(rows, tmp_path, observed=observed)


def _place_on_prior_day(state):
    # Keep the old order fixtures usable without treating an artificial last_date as order precedence.
    state["last_date"] = "2000-01-01"
    for order in state.get("pending", []):
        order["created"] = "2000-01-01"
        order.pop("created_at", None)


@pytest.fixture(autouse=True)
def _fixed_after_close_clock(monkeypatch):
    """운용 테스트가 실행 시각에 따라 preopen 분기로 흔들리지 않게 한다."""
    monkeypatch.setattr(pt, "_now", lambda: datetime.fromisoformat("2026-09-03T18:00:00+09:00"))


def test_entry_signal_creates_pending_and_fills_next_run(tmp_path, monkeypatch):
    s = _run([_rec()], tmp_path)
    assert s["pending"] == 1 and s["entered_today"] == 1 and not s["positions"]
    # 다음 run (다른 날짜로) — 밴드 내 체결
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    _, s2 = _regular_runs([_rec(price=10_100.0)], tmp_path, monkeypatch)
    assert "005930" in s2["positions"] and s2["pending"] == 0
    assert s2["positions"]["005930"]["buy_price"] == 10_100.0


def test_e2_band_cancels_far_fill(tmp_path, monkeypatch):
    _run([_rec(price=10_000.0)], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json")); _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    _, s2 = _regular_runs([_rec(price=10_350.0)], tmp_path, monkeypatch)  # +3.5% > 2% 밴드
    # 체결 취소(추격 금지). 신호가 여전히 유효하면 새 ref_price 로 재주문 — 등록 E2 정합.
    assert not s2["positions"] and s2["trades_total"] == 0
    assert any(e.get("reason", "").startswith("e2_band_") for e in _events(tmp_path))


def test_pending_buy_rechecks_full_entry_condition(tmp_path):
    _run([_rec(price=10_000.0, avg_vol=200_000)], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    s = _run([_rec(price=10_100.0, avg_vol=1)], tmp_path)
    assert not s["positions"]
    assert s["pending"] == 0
    assert "target_temporarily_ineligible" in s["flags"]


def test_pending_buy_waits_when_required_liquidity_input_is_missing(tmp_path):
    _run([_rec(price=10_000.0, avg_vol=200_000)], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))

    s = _run([_rec(price=10_100.0, avg_vol=None)], tmp_path)
    saved = json.load(open(tmp_path / "exec_paper_state.json"))

    assert not s["positions"]
    assert s["pending"] == 1
    assert saved["pending"][0]["ticker"] == "005930"
    assert "entry_data_unavailable" in s["flags"]


def test_pending_buy_waits_when_target_row_is_missing(tmp_path):
    _run([_rec(tk="005930"), _rec(tk="000660")], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))

    s = _run([_rec(tk="000660", price=10_100.0)], tmp_path)
    saved = json.load(open(tmp_path / "exec_paper_state.json"))

    assert "005930" not in s["positions"]
    assert any(order["ticker"] == "005930" for order in saved["pending"])
    assert "entry_data_unavailable" in s["flags"]


def test_missing_rank_target_does_not_create_stale_order(tmp_path):
    first = _run([
        _rec(tk="005930", brain=70),
        _rec(tk="000660", brain=69),
        _rec(tk="035420", brain=68),
    ], tmp_path)
    assert first["pending"] == 2
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    st["pending"] = []
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    second = _run([_rec(tk="035420", brain=68)], tmp_path)
    assert second["pending"] == 1
    assert second["targets"][0]["ticker"] == "005930"
    pending = json.load(open(tmp_path / "exec_paper_state.json"))["pending"]
    assert [row["ticker"] for row in pending] == ["035420"]


def test_e3_liquidity_and_e4_pollution_skip(tmp_path):
    s = _run([_rec(avg_vol=1000), _rec(tk="000660", name="a,b오염"), _rec(tk="035420", critical=True)], tmp_path)
    assert s["pending"] == 0 and s["entered_today"] == 0


def test_e5_max_two_entries(tmp_path):
    recs = [_rec(tk=f"00000{i}", brain=60 + i) for i in range(1, 5)]
    s = _run(recs, tmp_path)
    assert s["pending"] == 2  # 목표 포트폴리오를 하루 2건씩 구성


def test_paper_exposure_falls_back_when_moderation_unavailable(tmp_path):
    s = _run([_rec()], tmp_path, exposure=None)
    assert s["pending"] == 1
    assert s["target_exposure_pct"] == 50.0
    assert "paper_exposure_fallback_50pct" in s["flags"]


def test_x2_avoid_requires_observation_after_exit_decision(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st); st["positions"] = {"005930": {"qty": 10, "buy_price": 10_000.0, "buy_date": "2000-01-01", "missing_days": 0}}
    st["pending"] = []; st["cash"] = 100000.0
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    s = _run([_rec(final="AVOID", aligned=False, badge="AVOID", price=9_000.0)], tmp_path)
    assert s["positions"] and s["trades_total"] == 0 and s["pending"] == 1
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    later = _run([_rec(final="AVOID", price=9_100.0)], tmp_path)
    assert not later["positions"] and later["trades_total"] == 1


def test_x3_stop_queues_next_run_exit(tmp_path):
    _run([_rec()], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st); st["positions"] = {"005930": {"qty": 10, "buy_price": 10_000.0, "buy_date": "2000-01-01", "missing_days": 0}}
    st["pending"] = []
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH", price=8_900.0)], tmp_path)  # -11%
    assert s["pending"] == 1  # 익일 청산 큐


def test_watch_rank_enters_without_aligned_buy(tmp_path):
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH", brain=64)], tmp_path)
    assert s["pending"] == 1
    assert s["targets"][0]["ticker"] == "005930"
    assert s["_meta"]["score_system"]["name"] == "current Brain rank"


def test_rank_target_reports_candidate_denominator(tmp_path):
    rows = [
        _rec(tk="005930", final="WATCH", aligned=False, badge="WATCH", brain=65),
        _rec(tk="000660", final="WATCH", aligned=False, badge="WATCH", brain=64),
        _rec(tk="035420", final="CAUTION", aligned=False, badge="CAUTION", brain=90),
    ]
    s = _run(rows, tmp_path)
    assert s["denominator"]["kr_candidate_n"] == 3
    assert s["denominator"]["eligible_n"] == 2
    assert s["denominator"]["rejected"]["grade_below_watch"] == 1
    assert [x["ticker"] for x in s["targets"]] == ["005930", "000660"]


def test_empty_v0_state_migrates_to_forward_v1(tmp_path):
    old = {
        "version": "v0", "initialized": "2026-08-04", "cash": 10_000_000.0,
        "positions": {}, "pending": [], "last_date": "2026-09-01", "trades": 0,
        "realized_pnl": 0.0,
    }
    (tmp_path / "exec_paper_state.json").write_text(json.dumps(old), encoding="utf-8")
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH")], tmp_path)
    assert s["version"] == pt.TRACK_VERSION
    assert "migrated_empty_v0_to_v1" in s["flags"]
    assert s["pending"] == 1


def test_nonempty_v0_state_halts_without_mixing_epochs(tmp_path):
    old = {
        "version": "v0", "initialized": "2026-08-04", "cash": 9_000_000.0,
        "positions": {"005930": {"qty": 10, "buy_price": 100_000.0, "buy_date": "2026-08-20"}},
        "pending": [], "last_date": "2026-09-01", "trades": 1, "realized_pnl": 0.0,
    }
    (tmp_path / "exec_paper_state.json").write_text(json.dumps(old), encoding="utf-8")
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH", price=100_000.0)], tmp_path)
    assert s["status"] == "HALTED"
    assert s["real_orders"] == 0
    assert "v0_nonempty_migration_halted" in s["flags"]
    assert "manual_epoch_decision_required" in s["flags"]


def test_partial_empty_v1_state_recovers_before_same_day_guard(tmp_path):
    partial = {
        "version": pt.TRACK_VERSION,
        "formula_version": pt.FORMULA_VERSION,
        "initialized": "2026-09-02",
        "epoch_started": "2026-09-02",
        "cash": 10_000_000.0,
        "positions": {},
        "pending": [],
        "last_date": pt._now().strftime("%Y-%m-%d"),
        "trades": 0,
        "realized_pnl": 0.0,
        "cost_paid": 0.0,
        "equity_curve": [],
        "benchmark_start": None,
    }
    (tmp_path / "exec_paper_state.json").write_text(json.dumps(partial), encoding="utf-8")
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH")], tmp_path)
    assert s["status"] == "RUNNING"
    assert s["pending"] == 1
    assert "recovered_partial_empty_v1" in s["flags"]
    assert "already_ran_today" not in s["flags"]


def test_partial_active_v1_state_halts_without_losing_position(tmp_path):
    partial = {
        "version": pt.TRACK_VERSION,
        "formula_version": pt.FORMULA_VERSION,
        "initialized": "2026-09-02",
        "epoch_started": "2026-09-02",
        "cash": 9_000_000.0,
        "positions": {"005930": {"qty": 10, "buy_price": 100_000.0, "buy_date": "2026-09-02"}},
        "pending": [],
        "last_date": pt._now().strftime("%Y-%m-%d"),
        "trades": 1,
        "realized_pnl": 0.0,
        "cost_paid": 0.0,
        "equity_curve": [],
        "benchmark_start": None,
    }
    (tmp_path / "exec_paper_state.json").write_text(json.dumps(partial), encoding="utf-8")
    s = _run([_rec(final="WATCH", aligned=False, badge="WATCH", price=100_000.0)], tmp_path)
    assert s["status"] == "HALTED"
    assert "005930" in s["positions"]
    assert "v1_partial_state_halted" in s["flags"]
    assert "manual_epoch_decision_required" in s["flags"]


def test_same_price_on_a_new_verified_session_allows_pending_without_extra_price_sample(tmp_path, monkeypatch):
    first = _run([_rec()], tmp_path)
    assert first["market_sessions"] == 1
    _, second = _regular_runs([_rec()], tmp_path, monkeypatch)
    assert second["market_sessions"] == 1
    assert second["pending"] == 0
    assert second["positions"]["005930"]["buy_price"] == 10_000.0


def test_preopen_new_fingerprint_does_not_advance_state(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_now", lambda: datetime.fromisoformat("2026-09-03T18:00:00+09:00"))
    first = _run([_rec(final="WATCH", aligned=False, badge="WATCH")], tmp_path)
    assert first["pending"] == 1
    prior = json.load(open(tmp_path / "exec_paper_state.json"))

    monkeypatch.setattr(pt, "_now", lambda: datetime.fromisoformat("2026-09-04T08:21:00+09:00"))
    second = _run([_rec(final="WATCH", aligned=False, badge="WATCH", price=10_100.0)], tmp_path)
    waiting = json.load(open(tmp_path / "exec_paper_state.json"))

    assert "waiting_new_market_snapshot" in second["flags"]
    assert "market_clock_not_executable" in second["flags"]
    assert waiting["last_date"] == prior["last_date"]
    assert waiting["last_price_fingerprint"] == prior["last_price_fingerprint"]
    assert waiting["market_sessions"] == prior["market_sessions"]
    assert waiting["pending"] == prior["pending"]
    assert waiting["equity_curve"] == prior["equity_curve"]
    assert waiting["trades"] == prior["trades"]
    assert waiting["price_snapshot"]["market_clock_state"] == "preopen_clock"


def test_initial_preopen_does_not_create_session_or_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "_now", lambda: datetime.fromisoformat("2026-09-04T08:21:00+09:00"))
    quote_calls = []
    summary = _run([_rec(final="WATCH", aligned=False, badge="WATCH")], tmp_path,
                   observed=lambda tickers, *_: quote_calls.append(tickers) or {})
    saved = json.load(open(tmp_path / "exec_paper_state.json"))

    assert summary["market_sessions"] == 0
    assert summary["pending"] == 0
    assert saved["last_date"] is None
    assert saved["last_price_fingerprint"] is None
    assert saved["equity_curve"] == []
    assert "market_clock_not_executable" in summary["flags"]
    assert quote_calls == []


def test_active_observed_quote_used_for_execution(tmp_path, monkeypatch):
    first = _run([_rec(final="WATCH", aligned=False, badge="WATCH", price=10_000.0)], tmp_path)
    assert first["market_sessions"] == 1
    assert first["pending"] == 1

    calls = []
    def quotes(tickers, _, now):
        calls.append(tickers)
        return {"005930": _quote("005930", 10_100.0, now)}
    first, second = _regular_runs([_rec(final="WATCH", aligned=False, badge="WATCH", price=10_000.0)],
                                   tmp_path, monkeypatch, observed=quotes)
    assert first["trades_total"] == 0
    assert second["market_sessions"] == 2
    assert second["pending"] == 0
    assert second["positions"]["005930"]["buy_price"] == 10_100.0
    assert second["price_snapshot"]["session_evidence"] == "verified_kis_regular_observation"
    assert second["price_snapshot"]["active_live_quotes_n"] == 1
    assert calls == [["005930"], ["005930"]]


def test_buy_fill_deducts_registered_cost(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    st = json.load(open(tmp_path / "exec_paper_state.json"))
    _place_on_prior_day(st)
    json.dump(st, open(tmp_path / "exec_paper_state.json", "w"))
    _, s = _regular_runs([_rec(price=10_100.0)], tmp_path, monkeypatch)
    assert s["trades_total"] == 1
    assert s["cost_paid"] > 0
    assert s["cash"] < 10_000_000 - 490_000


def test_whole_share_constraint_selects_max_equal_weight_set(tmp_path):
    rows = [
        _rec(tk=f"{i:06d}", brain=100 - i, price=2_000_000.0 if i in (5, 9) else 100_000.0)
        for i in range(1, 12)
    ]
    s = _run(rows, tmp_path, exposure=0.5)
    assert s["target_holdings"] == 9
    assert s["denominator"]["signal_eligible_n"] == 11
    assert s["denominator"]["eligible_n"] == 9
    assert s["denominator"]["rejected"]["one_share_above_slot"] == 2
    assert s["denominator"]["slot_budget_krw"] == 555_556
    assert {"000005", "000009"}.isdisjoint({row["ticker"] for row in s["targets"]})
    assert s["targets"][-1]["signal_rank"] == 11


def test_price_snapshot_reports_source_time_and_clock_state(tmp_path):
    as_of = "2026-09-03T16:06:18+09:00"
    s = _run([_rec()], tmp_path, source_as_of=as_of)
    assert s["price_snapshot"]["as_of"] == as_of
    assert s["price_snapshot"]["source"] == "portfolio.recommendations.current_price"
    assert s["price_snapshot"]["holiday_calendar"] == "krx_calendar"
    assert s["targets"][0]["price_as_of"] == as_of


def _events(data_dir):
    return [json.loads(line) for line in (data_dir / "exec_paper_trail.jsonl").read_text().splitlines()]


def _clock(monkeypatch, stamp):
    monkeypatch.setattr(pt, "_now", lambda: datetime.fromisoformat(stamp))


def test_collector_price_alias_does_not_mutate_rows_or_become_execution_quote(tmp_path, monkeypatch):
    row = _rec()
    del row["current_price"]
    row["price"] = 10_000.0
    first = _run([row], tmp_path, observed=lambda *_: {})
    assert first["pending"] == 1 and first["denominator"]["signal_eligible_n"] == 1
    assert "current_price" not in row
    _clock(monkeypatch, "2026-09-04T18:00:00+09:00")
    deferred = _run([row], tmp_path, observed=lambda *_: {})
    assert deferred["pending_entry_observations"] == [
        {"ticker": "005930", "missing_sessions": 0, "last_session": None,
         "reason": "market_closed"},
    ]
    assert deferred["trades_total"] == 0


def test_same_day_retry_reconfirms_fixed_inputs_before_later_quote(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    for _ in range(2):
        result = _run([_rec(price=10_100, avg_vol=None)], tmp_path)
        assert result["pending"] == 1
        assert result["pending_entry_observations"][0]["missing_sessions"] == 1
        assert result["market_sessions"] == 2
    assert [evt["type"] for evt in _events(tmp_path)].count("entry_observation_missing") == 1

    _clock(monkeypatch, "2026-09-04T13:01:00+09:00")
    pending = _run([_rec(price=10_100)], tmp_path)
    assert pending["trades_total"] == 0
    assert pending["pending_entry_observations"][0]["reason"] == "quote_predates_reconfirmation"
    _clock(monkeypatch, "2026-09-04T13:02:00+09:00")
    result = _run([_rec(price=10_100)], tmp_path)
    saved = json.loads((tmp_path / "exec_paper_state.json").read_text())
    assert result["trades_total"] == 1 and result["pending"] == 0
    assert result["entered_today"] == 0 and result["market_sessions"] == 2
    assert len(saved["equity_curve"]) == 2 and saved["equity_curve"][-1]["trades_total"] == 1
    fill = [evt for evt in _events(tmp_path) if evt["type"] == "fill_buy"]
    assert len(fill) == 1
    assert fill[0]["order"]["entry_confirmation"]["at"] == "2026-09-04T13:01:00+09:00"
    assert fill[0]["execution_observation"]["observed_at"] == "2026-09-04T13:01:50+09:00"
    assert fill[0]["execution_observation"]["available_at"] == "2026-09-04T13:02:00+09:00"
    assert fill[0]["fill_evidence_version"]
    done = _run([_rec()], tmp_path, observed=lambda *_: pytest.fail("repeat called provider"))
    assert "already_ran_today" in done["flags"] and done["trades_total"] == 1


def test_missing_order_expires_after_three_observed_sessions_and_no_clock_skips(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    for at, missing in (("2026-09-04T18:00:00+09:00", 1), ("2026-09-07T18:00:00+09:00", 2),
                        ("2026-09-08T18:00:00+09:00", 3)):
        _clock(monkeypatch, at)
        result = _run([_rec(tk="000660")], tmp_path, observed=lambda *_: {})
        assert result["pending_entry_observations"][0]["missing_sessions"] == missing
        assert result["pending_entry_observations"][0]["reason"] == "analysis_row_missing"
    _clock(monkeypatch, "2026-09-09T08:59:59+09:00")
    blocked = _run([_rec(tk="000660")], tmp_path, observed=lambda *_: pytest.fail("preopen queried"))
    assert blocked["pending"] == 1 and blocked["market_sessions"] == 2
    _clock(monkeypatch, "2026-09-09T18:00:00+09:00")
    absent = _run([dict(_rec(tk="000660"), price_bar_date="2026-09-08")], tmp_path, observed=lambda *_: {})
    assert absent["pending"] == 1 and absent["market_sessions"] == 2
    result = _run([_rec(tk="000660")], tmp_path, observed=lambda *_: {})
    assert result["pending"] == 0 and result["trades_total"] == 0
    assert [e["reason"] for e in _events(tmp_path) if e["type"] == "cancel"] == ["entry_observation_expired"]


@pytest.mark.parametrize("stamp", [
    "2026-10-09T18:00:00+09:00", "2026-11-19T09:30:00+09:00",
    "2026-12-31T13:00:00+09:00", "2027-01-04T13:00:00+09:00",
])
def test_exchange_holiday_and_delayed_open_are_fail_closed(tmp_path, monkeypatch, stamp):
    _clock(monkeypatch, stamp)
    result = _run([_rec()], tmp_path, observed=lambda *_: pytest.fail("closed market queried"))
    assert "market_clock_not_executable" in result["flags"]
    assert result["market_sessions"] == 0 and result["pending"] == 0


def test_prior_same_day_signal_cannot_fill_from_that_days_close(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    second = _run([_rec()], tmp_path, observed=lambda *_: pytest.fail("same-day signal queried"))
    assert second["pending"] == 1 and second["trades_total"] == 0
    assert "already_ran_today" in second["flags"]


def test_observation_loader_reuses_stored_kis_and_queries_each_other_active_ticker_once(tmp_path, monkeypatch):
    from api.cron import price_pulse
    from api.utils import kr_pulse_quote

    _clock(monkeypatch, "2026-09-04T18:00:00+09:00")
    now = pt._now()
    valid = _quote("005930", 10_000.0, now)
    yahoo = dict(_quote("017670", 20_000.0, now), source="yahoo")
    stale = dict(_quote("000660", 30_000.0, now), observed_at="2026-09-03T15:30:00+09:00")
    book = {"updated_at": "2026-09-04T17:00:00+09:00",
            "prices": {"005930": 10_000.0, "017670": 20_000.0},
            "kr_quotes": {"005930": valid, "017670": yahoo}}
    (tmp_path / "price_pulse.json").write_text(json.dumps(book))
    monkeypatch.setattr(kr_pulse_quote, "read_listings",
                        lambda: {t: {"market": "KS"} for t in ("005930", "017670", "000660")})
    calls = []

    def fetch(symbols):
        calls.append(symbols)
        return {"017670": _quote("017670", 20_000.0, now), "000660": stale}

    monkeypatch.setattr(price_pulse, "fetch_kis_prices", fetch)
    evidence = pt._observed_quotes(["005930", "017670", "017670", "000660", "123456"], str(tmp_path), now)
    assert calls == [{"017670": "017670.KS", "000660": "000660.KS"}]
    assert list(evidence) == ["005930", "017670"]
    assert evidence["005930"]["available_at"] == "2026-09-04T17:00:00+09:00"
    assert evidence["017670"]["available_at"] == now.isoformat()


def test_after_close_analysis_cannot_fill_a_previous_days_order_at_the_close(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T19:00:00+09:00")
    result = _run([_rec(price=10_100)], tmp_path,
                  observed=lambda *_: pytest.fail("closed market queried execution data"))
    assert result["pending"] == 1 and result["trades_total"] == 0 and result["entered_today"] == 0
    assert result["pending_entry_observations"][0]["reason"] == "market_closed"
    assert result["pending_entry_observations"][0]["missing_sessions"] == 0


def test_changed_recheck_and_stale_quotes_cannot_fill(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:01:00+09:00")
    changed = _run([_rec(brain=71)], tmp_path)
    assert changed["pending"] == 1 and changed["trades_total"] == 0
    assert changed["pending_entry_observations"][0]["reason"] == "quote_predates_reconfirmation"
    _clock(monkeypatch, "2026-09-04T13:28:00+09:00")
    stale = _run([_rec(brain=71)], tmp_path, observed=lambda _t,_d,now: {
        "005930": dict(_quote("005930", 10_000.0, now), observed_at="2026-09-04T13:02:00+09:00"),
    })
    assert stale["trades_total"] == 0
    assert stale["pending_entry_observations"][0]["reason"] == "regular_trade_observation_missing"


def test_unrelated_market_quote_cannot_promote_incomplete_symbol_bar(tmp_path, monkeypatch):
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")

    def just_other_symbol(_tickers, _data_dir, now):
        return {"000660": _quote("000660", 10_000, now)}

    report = _run([_rec(tk="005930")], tmp_path, observed=just_other_symbol)

    assert report["price_snapshot"]["session_evidence"] == "verified_kis_regular_observation"
    assert report["denominator"]["signal_eligible_n"] == 0
    assert report["pending"] == 0 and report["entered_today"] == 0


def test_stale_holding_row_cannot_move_nav_without_own_new_price(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    path = tmp_path / "exec_paper_state.json"
    state = json.loads(path.read_text())
    state["cash"] = 9_000_000
    state["pending"] = []
    state["positions"] = {
        "005930": {"qty": 10, "buy_price": 90_000.0, "missing_days": 0,
                   "mark_observation": {"current_price": 99_426.2, "source": "kis"}},
    }
    path.write_text(json.dumps(state))
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    stale = dict(_rec(price=4_091_426.2), price_bar_date="2001-09-04",
                 price_bar_as_of="2001-09-04T00:00:00+09:00")
    result = _run([stale], tmp_path, observed=lambda _t,_d,now: {
        "000660": _quote("000660", 10_000, now),
    })
    assert result["equity"] == 9_994_262
    stored = json.loads(path.read_text())
    assert stored["positions"]["005930"]["mark_observation"]["current_price"] == 99_426.2


def test_after_close_run_does_not_finalize_rows_collected_before_close(tmp_path, monkeypatch):
    _clock(monkeypatch, "2026-09-04T19:00:00+09:00")
    result = _run([_rec()], tmp_path, source_as_of="2026-09-04T14:50:00+09:00")

    assert result["pending"] == 0 and result["market_sessions"] == 0
    assert "waiting_new_market_snapshot" in result["flags"]


def test_later_in_band_trade_can_move_after_eligibility_was_confirmed(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    checked = _run([_rec(price=10_100, avg_vol=200_000)], tmp_path)
    assert checked["trades_total"] == 0 and checked["pending"] == 1

    _clock(monkeypatch, "2026-09-04T13:01:00+09:00")
    filled = _run([_rec(price=10_110, avg_vol=200_050)], tmp_path)
    assert filled["trades_total"] == 1 and filled["pending"] == 0

    event = next(event for event in _events(tmp_path) if event["type"] == "fill_buy")
    confirmation = event["order"]["entry_confirmation"]
    assert confirmation["at"] == "2026-09-04T13:00:00+09:00"
    assert confirmation["inputs"]["price"] == 10_100
    assert confirmation["inputs"]["avg_volume_1m"] == 200_000
    assert event["price"] == event["execution_observation"]["price"] == 10_110
    assert event["execution_observation"]["observed_at"] > confirmation["at"]


@pytest.mark.parametrize(("changed", "reason"), [
    (_rec(final="AVOID", price=10_110), "entry_condition_grade_below_watch"),
    (_rec(price=10_110, avg_vol=1), "entry_condition_liquidity"),
])
def test_later_observation_cannot_fill_after_eligibility_is_lost(tmp_path, monkeypatch, changed, reason):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    _run([_rec(price=10_100)], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:01:00+09:00")

    result = _run([changed], tmp_path)

    assert result["trades_total"] == 0 and result["pending"] == 0
    assert [event["reason"] for event in _events(tmp_path) if event["type"] == "cancel"] == [reason]


def test_legacy_order_remains_pending_after_four_verified_missing_sessions(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    state_path = tmp_path / "exec_paper_state.json"
    state = json.loads(state_path.read_text())
    pending = state["pending"][0]
    pending.pop("fill_evidence_version", None)
    pending.pop("created_at", None)
    state_path.write_text(json.dumps(state))

    for missing, day in enumerate(("2026-09-04", "2026-09-07", "2026-09-08", "2026-09-09"), start=1):
        _clock(monkeypatch, f"{day}T18:00:00+09:00")
        report = _run([_rec(tk="000660")], tmp_path)
        assert report["pending"] == 1 and report["trades_total"] == 0
        assert report["pending_entry_observations"] == [{
            "ticker": "005930", "reason": "analysis_row_missing",
            "last_session": day, "missing_sessions": missing,
        }]
    assert not any(event["type"] == "cancel" for event in _events(tmp_path))


def test_recovered_analysis_requires_a_later_quote_again(tmp_path, monkeypatch):
    _run([_rec()], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:00:00+09:00")
    _run([_rec(price=10_100)], tmp_path)
    _clock(monkeypatch, "2026-09-04T13:01:00+09:00")
    missing = _run([_rec(price=10_110, avg_vol=None)], tmp_path)
    assert missing["pending_entry_observations"][0]["reason"] == "avg_volume"

    _clock(monkeypatch, "2026-09-04T13:02:00+09:00")
    recovered = _run([_rec(price=10_110)], tmp_path)
    assert recovered["trades_total"] == 0 and recovered["pending"] == 1
    assert recovered["pending_entry_observations"][0]["reason"] == "quote_predates_reconfirmation"

    _clock(monkeypatch, "2026-09-04T13:03:00+09:00")
    filled = _run([_rec(price=10_120)], tmp_path)
    assert filled["trades_total"] == 1
    event = next(event for event in _events(tmp_path) if event["type"] == "fill_buy")
    assert event["order"]["entry_confirmation"]["at"] == "2026-09-04T13:02:00+09:00"
