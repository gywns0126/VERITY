# -*- coding: utf-8 -*-
"""현행 Brain 순위형 전향 가상 운용 v1.

산식·가중치는 그대로 두고 실행층만 순위형으로 바꾼다. 현재 분석 KR 후보 안에서
WATCH 이상·유동성·중대 위험·정수 1주 조건을 통과한 상위 최대 10개를 20개의 서로 다른 가격
스냅샷마다 다시 고른다. 비용과 코스피 비교를 포함하지만 실주문 경로는 없다.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from api.execution import paper_track as base
from api.vams.quotes import MAX_FILL_AGE
from api.utils.kr_pulse_quote import KST, aware_time, expected_session

FILL_EVIDENCE_VERSION = "v1-kis-regular-observation-20261130"
MAX_MISSING_ENTRY_SESSIONS = 3


def _daily_bar_is_current(row: Dict[str, Any], today: str) -> bool:
    """Treat a dated collector bar as analysis input, never as an execution quote."""
    bar_at = aware_time(row.get("price_bar_as_of"))
    vol = row.get("volume")
    price = base._price(row)
    return bool(
        row.get("price_source") == "yfinance.history"
        and row.get("price_time_kind") == "daily_bar_start"
        and row.get("price_bar_date") == today
        and bar_at and bar_at.date().isoformat() == today
        and type(vol) in (int, float) and math.isfinite(vol) and vol > 0
        and price is not None and math.isfinite(price) and row.get("price_bar_value") == price
    )


def _order_predates_observation(order: Dict[str, Any], observed_at: datetime) -> bool:
    created = order.get("created")
    # Legacy v1 orders store the KST date only. A strictly later day establishes precedence.
    if not isinstance(created, str) or created >= observed_at.date().isoformat():
        return False
    try:
        datetime.strptime(created, "%Y-%m-%d")
    except ValueError:
        return False
    submitted_at = aware_time(order.get("created_at"))
    return not order.get("created_at") or (submitted_at is not None and submitted_at < observed_at)


def _execution_quote(quote, session, now):
    if not quote or quote.get("source") != "kis":
        return None
    opening, closing = session
    observed = aware_time(quote.get("observed_at"))
    available = aware_time(quote.get("available_at"))
    if not observed or not available or not opening <= observed <= available <= now < closing:
        return None
    return quote if now - observed <= MAX_FILL_AGE else None


def _entry_confirmation(order, row, now):
    """Keep the first passing review while its analysis decision is unchanged."""
    decision = {
        "name": row.get("name"),
        "brain_score": base._brain_score(row),
        "grade": (row.get("display_verdict") or {}).get("final") or row.get("recommendation"),
        "critical_risk": bool(((row.get("verity_brain") or {}).get("red_flags") or {}).get("has_critical")),
    }
    prior = order.get("entry_confirmation") or {}
    at = aware_time(prior.get("at"))
    inputs = prior.get("inputs")
    if (at is not None and at.date() == now.date() and isinstance(inputs, dict)
            and all(key in inputs and inputs[key] == value for key, value in decision.items())):
        return at
    # The caller has rechecked liquidity at the latest price. Record the original
    # passing measures for audit without requiring the execution price to match them.
    order["entry_confirmation"] = {
        "at": now.isoformat(),
        "inputs": {**decision, "price": base._price(row),
                   "avg_volume_1m": float(row["trends"]["1m"]["avg_volume"])},
    }
    return now


def _defer_entry(order, today, reason, ledger):
    order["entry_missing_reason"] = reason
    if order.get("entry_missing_last_session") == today:
        return
    order["entry_missing_last_session"] = today
    order["entry_missing_sessions"] = int(order.get("entry_missing_sessions") or 0) + 1
    ledger.record({
        "type": "entry_observation_missing", "date": today, "ticker": order["ticker"],
        "reason": reason, "missing_sessions": order["entry_missing_sessions"],
        "fill_evidence_version": FILL_EVIDENCE_VERSION,
    })


def _equity_value(state: Dict[str, Any], by_tk: Dict[str, Dict[str, Any]]) -> float:
    return float(state.get("cash") or 0) + sum(
        float(p.get("qty") or 0) * (base._price(by_tk.get(t))
                                    or base._price(p.get("mark_observation"))
                                    or float(p.get("buy_price") or 0))
        for t, p in (state.get("positions") or {}).items()
    )


def _sell_position(state: Dict[str, Any], ledger: base._PaperCommit, ticker: str, price: float,
                   today: str, fill_source: str, reason: str,
                   market_clock_state: str, quote: Dict[str, Any]) -> None:
    pos = (state.get("positions") or {}).pop(ticker, None)
    if not pos:
        return
    qty = int(pos.get("qty") or 0)
    gross = qty * price
    cost = gross * base.ONE_WAY_COST_RATE
    proceeds = gross - cost
    entry_cost = float(pos.get("entry_cost_krw") or (qty * float(pos.get("buy_price") or 0)))
    pnl = proceeds - entry_cost
    state["cash"] = float(state.get("cash") or 0) + proceeds
    state["realized_pnl"] = float(state.get("realized_pnl") or 0) + pnl
    state["cost_paid"] = float(state.get("cost_paid") or 0) + cost
    state["trades"] = int(state.get("trades") or 0) + 1
    ledger.record({
        "type": "fill_sell", "ticker": ticker, "price": price, "qty": qty,
        "gross_krw": round(gross), "cost_krw": round(cost, 2), "pnl": round(pnl),
        "fill_source": fill_source, "reason": reason, "date": today,
        "market_clock_state": market_clock_state, "execution_observation": quote,
        "fill_evidence_version": FILL_EVIDENCE_VERSION,
    })


def _record_equity(state: Dict[str, Any], by_tk: Dict[str, Dict[str, Any]],
                   today: str, benchmark: Optional[Dict[str, Any]], new_session: bool) -> None:
    if benchmark:
        state["benchmark_latest"] = benchmark
        if not state.get("benchmark_start"):
            state["benchmark_start"] = benchmark
    if not new_session:
        return
    row: Dict[str, Any] = {
        "date": today,
        "equity": round(_equity_value(state, by_tk), 2),
        "positions_n": len(state.get("positions") or {}),
        "trades_total": int(state.get("trades") or 0),
        "cost_paid": round(float(state.get("cost_paid") or 0), 2),
    }
    if benchmark:
        row["benchmark_date"] = benchmark["date"]
        row["benchmark_close"] = benchmark["close"]
    curve = list(state.get("equity_curve") or [])
    if curve and curve[-1].get("date") == today:
        curve[-1] = row
    else:
        curve.append(row)
    state["equity_curve"] = curve[-500:]


def _summary(state: Dict[str, Any], by_tk: Dict[str, Dict[str, Any]],
             flags: List[str], now_fn: Callable[[], Any], entered: int = 0) -> Dict[str, Any]:
    equity = _equity_value(state, by_tk)
    strategy_return = (equity / base.INITIAL_CAPITAL - 1) * 100
    b0 = state.get("benchmark_start") or {}
    b1 = state.get("benchmark_latest") or {}
    benchmark_return = None
    try:
        benchmark_return = (float(b1["close"]) / float(b0["close"]) - 1) * 100
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        pass
    target_snaps = state.get("target_snapshots") or {}
    targets = [target_snaps.get(tk) or {"ticker": tk} for tk in state.get("target_tickers", [])]
    denominator = state.get("last_denominator") or {}
    halted = any(flag in flags for flag in (
        "v0_nonempty_migration_halted", "v1_partial_state_halted",
    ))
    status = "HALTED" if halted else ("RUNNING" if targets else "WAITING_FOR_ELIGIBLE_TARGETS")
    sessions_since = int(state.get("sessions_since_rebalance") or 0)
    return {
        "as_of": now_fn().isoformat(timespec="seconds"),
        "status": status,
        "version": state.get("version") or base.TRACK_VERSION,
        "formula_version": state.get("formula_version") or base.FORMULA_VERSION,
        "capital_mode": "paper_only",
        "real_orders": 0,
        "initial_capital": base.INITIAL_CAPITAL,
        "equity": round(equity),
        "cash": round(float(state.get("cash") or 0)),
        "return_pct": round(strategy_return, 3),
        "benchmark": {
            "name": "KOSPI",
            "start_date": b0.get("date"),
            "as_of": b1.get("date"),
            "return_pct": round(benchmark_return, 3) if benchmark_return is not None else None,
            "excess_pct": round(strategy_return - benchmark_return, 3)
            if benchmark_return is not None else None,
            "source": b1.get("source"),
            "freshness": b1.get("freshness"),
        },
        "positions": {
            t: {
                "qty": p.get("qty"), "buy_price": p.get("buy_price"),
                "buy_date": p.get("buy_date"), "name": (target_snaps.get(t) or {}).get("name"),
            }
            for t, p in (state.get("positions") or {}).items()
        },
        "targets": targets,
        "target_holdings": len(targets),
        "target_capacity": base.TARGET_HOLDINGS,
        "target_exposure_pct": round(float(state.get("target_exposure") or 0) * 100, 2),
        "actual_exposure_pct": round((equity - float(state.get("cash") or 0)) / equity * 100, 2)
        if equity > 0 else None,
        "pending": len(state.get("pending") or []),
        "pending_entry_observations": [
            {"ticker": order["ticker"], "missing_sessions": order.get("entry_missing_sessions", 0),
             "last_session": order.get("entry_missing_last_session"),
             "reason": order.get("entry_missing_reason")}
            for order in state.get("pending") or [] if order.get("side") == "buy"
        ],
        "trades_total": int(state.get("trades") or 0),
        "realized_pnl": round(float(state.get("realized_pnl") or 0)),
        "cost_paid": round(float(state.get("cost_paid") or 0), 2),
        "entered_today": entered,
        "market_sessions": int(state.get("market_sessions") or 0),
        "rebalance": {
            "interval_sessions": base.REBALANCE_SESSIONS,
            "sessions_since": sessions_since,
            "sessions_remaining": max(0, base.REBALANCE_SESSIONS - sessions_since),
            "last_date": state.get("last_rebalance_date"),
        },
        "denominator": denominator,
        "price_snapshot": state.get("price_snapshot") or {},
        "flags": sorted(set(flags)),
        "_meta": {
            "score_system": {
                "name": "current Brain rank",
                "axes": ["fact_70", "sentiment_30", "vci", "risk_adjustments"],
                "is_operational": True,
                "capital_mode": "paper_only",
                "note": "현재 분석 KR 후보 안의 순위. 전체 KR 상장사 순위가 아니다.",
            },
            "min_detectable": base._detectability(list(state.get("equity_curve") or [])),
            "evidence_class": "forward_execution",
            "historical_alpha_claim": False,
            "selection_note": "N10·20세션은 과거 6개 후보를 본 뒤 고른 실행 기본값이며 새 검증 근거로 쓰지 않는다.",
            "whole_share_only": True,
        },
        "_note": "현행식 전향 가상 운용 · 비용 반영 · VAMS 분리 · 오퍼레이터 전용 · 실주문 0",
    }


def run_paper_track_v1(
    analyzed: List[Dict[str, Any]],
    data_dir: str,
    *,
    now_fn: Callable[[], Any],
    observed_quotes_fn: Callable[[List[str], str, datetime], Dict[str, Dict[str, Any]]],
    exposure_fn: Callable[[], Optional[float]],
    source_as_of: Optional[str] = None,
) -> Dict[str, Any]:
    with base._paper_cycle(data_dir) as ledger:
        return _run_cycle(analyzed, data_dir, now_fn, observed_quotes_fn, exposure_fn, source_as_of, ledger)


def _run_cycle(analyzed, data_dir, now_fn, observed_quotes_fn, exposure_fn, source_as_of, ledger):
    run_now = now_fn()
    run_now = run_now.astimezone(KST) if run_now.utcoffset() is not None else run_now
    today = run_now.date().isoformat()

    state, migration = base._migrate_state(ledger.state, today)
    flags: List[str] = [
        "e2_next_run_fill", "e3_1m_proxy", "fill_live_quote_20260826",
        "candidate_pool_rank_not_full_kr_universe",
    ]
    if migration:
        flags.append(migration)
        ledger.record({
            "type": "epoch_start", "date": today, "version": state.get("version"),
            "formula_version": state.get("formula_version"), "migration": migration,
            "capital_mode": "paper_only", "real_orders": 0,
        })

    kr = [row for row in analyzed if base._is_kr(row)]
    by_tk = {str(row["ticker"]): row for row in kr}
    mark_rows = {}
    price_snapshot = {
        "source": "portfolio.recommendations.current_price",
        "as_of": source_as_of,
        "holiday_calendar": "krx_calendar",
        "fill_evidence_version": FILL_EVIDENCE_VERSION,
    }
    if migration in ("v0_nonempty_migration_halted", "v1_partial_state_halted"):
        flags.append("manual_epoch_decision_required")
        return _summary(state, mark_rows, flags, now_fn)
    if isinstance(state.get("last_date"), str) and state["last_date"] > today:
        return _summary(state, mark_rows, list(state.get("last_flags") or []) + ["older_run_ignored"], now_fn)

    session = expected_session(run_now)
    market_clock_state = base._kr_clock_state(run_now)
    if session is None or session[0].date() != run_now.date():
        if market_clock_state not in ("preopen_clock", "weekend_closed"):
            market_clock_state = "closed_or_unverified_session"
        price_snapshot["market_clock_state"] = market_clock_state
        flags.extend(("waiting_new_market_snapshot", "market_clock_not_executable"))
        state["price_snapshot"] = price_snapshot
        state["last_flags"] = sorted(set(flags))
        ledger.save(state)
        return _summary(state, mark_rows, flags, now_fn)

    opening, closing = session
    market_clock_state = "after_close_clock" if run_now >= closing else "regular_session_clock"
    price_snapshot["market_clock_state"] = market_clock_state
    retrying = state.get("last_date") == today and migration is None
    retry_tickers = {
        order["ticker"] for order in state.get("pending", [])
        if order.get("side") == "buy" and (
            order.get("entry_missing_last_session") == today
            or str((order.get("entry_confirmation") or {}).get("at") or "")[:10] == today
        )
    }
    if retrying and not retry_tickers:
        return _summary(state, mark_rows, list(state.get("last_flags") or []) + ["already_ran_today"], now_fn)

    active_tickers = list(dict.fromkeys(
        [order["ticker"] for order in state.get("pending", []) if order.get("ticker")]
        + list(state.get("positions") or {})
    ))
    quotes = observed_quotes_fn(active_tickers, data_dir, run_now) if run_now < closing else {}
    completed = now_fn()
    completed = completed.astimezone(KST) if completed.utcoffset() is not None else run_now
    execution_open = opening <= completed < closing
    execution_quotes = {ticker: quote for ticker, quote in quotes.items() if _execution_quote(quote, session, completed)}
    collected_after_close_at = aware_time(source_as_of)
    completed_bar_rows = {
        ticker: row for ticker, row in by_tk.items() if _daily_bar_is_current(row, today)
    } if collected_after_close_at and closing <= collected_after_close_at <= run_now else {}
    current_rows = {
        ticker: dict(row, current_price=execution_quotes[ticker]["price"])
        for ticker, row in by_tk.items()
        if ticker in execution_quotes and _daily_bar_is_current(row, today)
    } if execution_open else completed_bar_rows
    gate_live = any(isinstance(row.get("display_verdict"), dict) and _daily_bar_is_current(row, today)
                    for row in by_tk.values())
    mark_rows = {
        ticker: {"current_price": row["current_price"], "source": row["price_source"],
                 "bar_date": today, "available_at": completed.isoformat()}
        for ticker, row in completed_bar_rows.items()
    }
    mark_rows.update({
        ticker: dict(quote, current_price=quote["price"]) for ticker, quote in execution_quotes.items()
    })
    for ticker, position in (state.get("positions") or {}).items():
        if ticker in mark_rows:
            position["mark_observation"] = mark_rows[ticker]
    price_snapshot["active_live_quotes_n"] = sum(ticker in quotes for ticker in active_tickers)
    price_snapshot["session_date"] = today
    price_snapshot["session_evidence"] = (
        "verified_kis_regular_observation" if quotes else
        "dated_collector_bar_after_close" if completed_bar_rows else None
    )
    if not price_snapshot["session_evidence"]:
        flags.append("waiting_new_market_snapshot")
        state["price_snapshot"] = price_snapshot
        state["last_flags"] = sorted(set(flags))
        ledger.save(state)
        return _summary(state, mark_rows, flags, now_fn)
    state["price_snapshot"] = price_snapshot
    benchmark = base._kospi_snapshot(data_dir)

    if not gate_live:
        flags.append("gate_not_live")
        if not state.get("pending"):
            state["last_flags"] = sorted(set(flags))
            ledger.save(state)
            return _summary(state, mark_rows, flags, now_fn)

    fingerprint = base._market_fingerprint([
        {"ticker": ticker, "current_price": row["current_price"]} for ticker, row in mark_rows.items()
    ])
    new_price_sample = not retrying and bool(fingerprint and fingerprint != state.get("last_price_fingerprint"))
    if retrying:
        exposure = state.get("target_exposure") or base.FALLBACK_EXPOSURE
    else:
        exposure = base._valid_exposure(exposure_fn())
        if exposure is None:
            exposure = base.FALLBACK_EXPOSURE
            flags.append("paper_exposure_fallback_50pct")
        state["target_exposure"] = exposure
    if new_price_sample:
        state["market_sessions"] = int(state.get("market_sessions") or 0) + 1
        if state.get("last_rebalance_date"):
            state["sessions_since_rebalance"] = int(state.get("sessions_since_rebalance") or 0) + 1
        state["last_price_fingerprint"] = fingerprint

    signal_eligible, rejected = base._rank_eligible(list(current_rows.values()) if gate_live else [])
    if len(kr) != len(current_rows):
        rejected["analysis_session_unverified"] = len(kr) - len(current_rows)
    signal_rank = {str(r.get("ticker") or ""): i + 1 for i, r in enumerate(signal_eligible)}
    ranked, slot_budget, execution = base._select_executable_targets(
        signal_eligible, _equity_value(state, mark_rows), exposure)
    eligible_n = execution["execution_eligible_n"]
    if execution["one_share_above_slot_n"]:
        rejected["one_share_above_slot"] = execution["one_share_above_slot_n"]
    denominator = {
        "kr_candidate_n": len(kr),
        "eligible_n": eligible_n,
        "signal_eligible_n": execution["signal_eligible_n"],
        "selected_n": min(len(ranked), base.TARGET_HOLDINGS),
        "target_capacity_n": base.TARGET_HOLDINGS,
        "slot_budget_krw": round(slot_budget),
        "whole_share_only": True,
        "not_selected_by_rank_n": execution["not_selected_by_rank_n"],
        "rejected": rejected,
    }
    if not retrying:
        state["last_denominator"] = denominator

    rebalance_due = new_price_sample and bool(ranked) and (
        not state.get("target_tickers")
        or int(state.get("sessions_since_rebalance") or 0) >= base.REBALANCE_SESSIONS
    )
    if rebalance_due:
        target_tickers = [str(r.get("ticker")) for r in ranked]
        snapshots = {
            tk: base._target_snapshot(
                r, i + 1, len(kr), eligible_n,
                signal_rank=signal_rank.get(tk),
                signal_eligible_n=execution["signal_eligible_n"],
                price_as_of=source_as_of,
                market_clock_state=market_clock_state,
            )
            for i, (tk, r) in enumerate(zip(target_tickers, ranked))
        }
        old_targets = list(state.get("target_tickers") or [])
        state["target_tickers"] = target_tickers
        state["target_snapshots"] = snapshots
        state["last_rebalance_date"] = today
        state["selection_slot_krw"] = round(slot_budget)
        state["sessions_since_rebalance"] = 0
        state["pending"] = [
            od for od in (state.get("pending") or [])
            if od.get("side") != "buy" or od.get("ticker") in target_tickers
        ]
        ledger.record({
            "type": "rebalance_target", "date": today, "old_targets": old_targets,
            "targets": target_tickers, "denominator": denominator,
            "formula_version": base.FORMULA_VERSION,
            "price_snapshot": price_snapshot,
        })

    # 이전 run 주문 체결
    still_pending: List[Dict[str, Any]] = []
    target_set = set(state.get("target_tickers") or [])
    trades_before = state.get("trades")
    for od in state.get("pending", []):
        tk = str(od.get("ticker") or "")
        r = by_tk.get(tk)
        decision_at = now_fn().astimezone(KST)
        quote = _execution_quote(execution_quotes.get(tk), session, decision_at)
        observed_at = aware_time(quote["observed_at"]) if quote else None
        if retrying and tk not in retry_tickers:
            still_pending.append(od)
            continue
        if od.get("created") == today:
            still_pending.append(od)
            continue
        if od.get("side") == "buy":
            if tk not in target_set:
                ledger.record({"type": "cancel", "ticker": tk,
                               "reason": "left_rank_target", "order": od})
                continue
            if (od.get("fill_evidence_version") == FILL_EVIDENCE_VERSION
                    and int(od.get("entry_missing_sessions") or 0) >= MAX_MISSING_ENTRY_SESSIONS
                    and od.get("entry_missing_last_session") != today):
                ledger.record({"type": "cancel", "ticker": tk, "date": today,
                               "reason": "entry_observation_expired", "order": od})
                continue
            if r is None:
                gap = "analysis_row_missing"
            else:
                gap = base._pending_entry_input_gap(r)
                if gap is None and not _daily_bar_is_current(r, today):
                    gap = "analysis_session_unverified"
            if gap is None and not gate_live:
                gap = "display_verdict_absent"
            if gap is not None:
                # Restored analysis is new decision evidence; recheck it before executing.
                od.pop("entry_confirmation", None)
            if gap is None and opening <= decision_at < closing and observed_at is None:
                gap = "regular_trade_observation_missing"
            if gap is None and tk not in current_rows:
                gap = "analysis_session_unverified"
            if gap is None:
                entry_reason = base._candidate_reason(current_rows[tk])
                if entry_reason is not None:
                    ledger.record({"type": "cancel", "ticker": tk,
                                   "reason": f"entry_condition_{entry_reason}", "order": od})
                    continue
                if not opening <= decision_at < closing:
                    flags.append("execution_waiting_regular_session")
                    od["entry_missing_reason"] = "market_closed"
                    still_pending.append(od)
                    continue
                if not _order_predates_observation(od, observed_at):
                    gap = "order_precedence_unverified"
                else:
                    confirmed_at = _entry_confirmation(od, current_rows[tk], decision_at)
                    if not opening <= confirmed_at < observed_at:
                        flags.append("execution_waiting_post_confirmation_quote")
                        od["entry_missing_reason"] = "quote_predates_reconfirmation"
                        still_pending.append(od)
                        continue
            if gap is not None:
                flags.append("entry_data_unavailable")
                _defer_entry(od, today, gap, ledger)
                still_pending.append(od)
                continue
        elif observed_at is None or not _order_predates_observation(od, observed_at):
            flags.append("exit_observation_unavailable")
            still_pending.append(od)
            continue
        px = quote["price"]
        fill_source = "kis_regular_observation"
        if od.get("side") == "buy":
            ref = float(od.get("ref_price") or 0)
            band = abs(px / ref - 1.0) if ref > 0 else 0.0
            if band > base.FILL_BAND:
                ledger.record({"type": "cancel", "ticker": tk,
                               "reason": f"e2_band_{band:.3f}", "order": od})
                continue
            qty = int(float(od.get("alloc_krw") or 0) // (px * (1 + base.ONE_WAY_COST_RATE)))
            gross = qty * px
            cost = gross * base.ONE_WAY_COST_RATE
            total = gross + cost
            if qty <= 0 or float(state.get("cash") or 0) < total:
                ledger.record({"type": "cancel", "ticker": tk,
                               "reason": "insufficient_alloc", "order": od})
                continue
            state["cash"] = float(state.get("cash") or 0) - total
            state["cost_paid"] = float(state.get("cost_paid") or 0) + cost
            state["positions"][tk] = {
                "qty": qty, "buy_price": px, "buy_date": today, "missing_days": 0,
                "entry_cost_krw": total, "buy_cost_krw": cost,
                "signal_snapshot": od.get("signal_snapshot"), "fill_source": fill_source,
                "execution_observation": quote, "mark_observation": mark_rows[tk],
            }
            state["trades"] = int(state.get("trades") or 0) + 1
            ledger.record({
                "type": "fill_buy", "ticker": tk, "price": px, "qty": qty,
                "gross_krw": round(gross), "cost_krw": round(cost, 2),
                "fill_source": fill_source, "market_clock_state": market_clock_state,
                "fill_evidence_version": FILL_EVIDENCE_VERSION, "execution_observation": quote,
                "order": od,
            })
        else:
            _sell_position(state, ledger, tk, px, today, fill_source,
                           str(od.get("reason") or "scheduled_exit"), market_clock_state, quote)
    state["pending"] = still_pending

    if retrying:
        flags.append("same_session_entry_retry")
    if not new_price_sample or not gate_live:
        state["last_date"] = today
        state["last_flags"] = sorted(set(flags))
        curve = state.get("equity_curve") or []
        revise_same_day = retrying and state.get("trades") != trades_before and curve and curve[-1]["date"] == today
        _record_equity(state, mark_rows, today, benchmark, new_price_sample or bool(revise_same_day))
        ledger.save(state)
        return _summary(state, mark_rows, flags, now_fn)

    # 보유 위험·순위 이탈 청산 판정
    for tk, pos in list((state.get("positions") or {}).items()):
        r = current_rows.get(tk)
        queued = any(o.get("ticker") == tk and o.get("side") == "sell" for o in state.get("pending", []))
        if r is None:
            pos["missing_days"] = int(pos.get("missing_days") or 0) + 1
            if not queued and pos["missing_days"] >= base.MISSING_DAYS_EXIT:
                state["pending"].append({"side": "sell", "ticker": tk,
                                         "reason": "x4_coverage_lost", "created": today})
                ledger.record({"type": "exit_signal", "ticker": tk, "rule": "X4"})
            continue
        pos["missing_days"] = 0
        px = base._price(r)
        badge = str((r.get("display_verdict") or {}).get("final") or r.get("recommendation") or "")
        if badge == "AVOID":
            if not queued:
                state["pending"].append({"side": "sell", "ticker": tk,
                                         "reason": "x2_avoid_price_wait", "created": today,
                                         "created_at": now_fn().isoformat()})
                ledger.record({"type": "exit_signal", "ticker": tk,
                               "rule": "X2", "reason": "awaiting_post_decision_quote"})
            continue
        if not queued and badge == "CAUTION":
            state["pending"].append({"side": "sell", "ticker": tk,
                                     "reason": "x1_badge_demote", "created": today})
            ledger.record({"type": "exit_signal", "ticker": tk,
                           "rule": "X1", "badge": badge})
        elif not queued and px and px <= float(pos.get("buy_price") or 0) * (1 - base.STOP_PCT):
            state["pending"].append({"side": "sell", "ticker": tk,
                                     "reason": "x3_hard_stop", "created": today})
            ledger.record({"type": "exit_signal", "ticker": tk,
                           "rule": "X3", "price": px,
                           "buy_price": pos.get("buy_price")})

    if rebalance_due:
        for tk in list((state.get("positions") or {}).keys()):
            queued = any(o.get("ticker") == tk and o.get("side") == "sell" for o in state.get("pending", []))
            if tk not in target_set and not queued:
                state["pending"].append({"side": "sell", "ticker": tk,
                                         "reason": "rank_rebalance", "created": today})
                ledger.record({"type": "exit_signal", "ticker": tk,
                               "rule": "rank_rebalance"})

    # 목표 포트폴리오를 하루 2건씩 구성
    equity = _equity_value(state, mark_rows)
    exposure_cap_krw = equity * exposure
    held_value = equity - float(state.get("cash") or 0)
    reserved = sum(float(o.get("alloc_krw") or 0) for o in state.get("pending", []) if o.get("side") == "buy")
    entered = 0
    for tk in state.get("target_tickers", []):
        if entered >= base.MAX_DAILY_ENTRIES:
            break
        if tk in (state.get("positions") or {}) or any(o.get("ticker") == tk for o in state.get("pending", [])):
            continue
        current = current_rows.get(tk)
        if current is None or base._candidate_reason(current) is not None:
            flags.append("target_temporarily_ineligible")
            continue
        snap = (state.get("target_snapshots") or {}).get(tk) or {}
        ref_price = base._price(current) or base._price(snap)
        target_n = max(1, len(state.get("target_tickers") or []))
        alloc = equity * exposure / target_n
        if held_value + reserved + alloc > exposure_cap_krw:
            alloc = max(0.0, exposure_cap_krw - held_value - reserved)
            flags.append("s1_exposure_scaled")
        if alloc < 10_000 or ref_price is None:
            continue
        if ref_price * (1 + base.FILL_BAND) * (1 + base.ONE_WAY_COST_RATE) > alloc:
            flags.append("target_currently_unaffordable")
            continue
        order = {
            "side": "buy", "ticker": tk, "created": today, "created_at": run_now.isoformat(),
            "fill_evidence_version": FILL_EVIDENCE_VERSION,
            "ref_price": ref_price, "alloc_krw": round(alloc),
            "signal_snapshot": {
                "formula_version": base.FORMULA_VERSION,
                "brain": snap.get("brain_score"),
                "fact": snap.get("fact"),
                "grade": snap.get("grade"),
                "rank": snap.get("rank"),
                "candidate_pool_n": snap.get("candidate_pool_n"),
                "eligible_n": snap.get("eligible_n"),
                "target_exposure": exposure,
                "price_as_of": snap.get("price_as_of"),
                "market_clock_state": snap.get("market_clock_state"),
            },
        }
        state["pending"].append(order)
        reserved += alloc
        entered += 1
        ledger.record({"type": "entry_signal", "ticker": tk,
                       "rule": "E1_brain_rank_top10", "order": order})

    state["last_date"] = today
    state["last_flags"] = sorted(set(flags))
    _record_equity(state, mark_rows, today, benchmark, True)
    ledger.save(state)
    return _summary(state, mark_rows, flags, now_fn, entered)
