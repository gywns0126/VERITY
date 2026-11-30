"""신호·모형과 기록 결과의 차이 — 장기 관리자 리포트.

기존 가격·수익률 필드는 기록값이다. 구조화된 증권사 체결 응답이 있는 행만
신호가와 체결가 비교에 사용한다. 계좌 원장과의 독립 대사는 별도다.

모형·기존 기록은 backtest_gap.jsonl, 증권사 체결 상세는 Git이 무시하는 비공개 파일에 저장한다.
"""
from __future__ import annotations

import json
import math
import os
from datetime import date, timedelta
from statistics import mean
from typing import Any, Dict, List, Optional

from api.config import DATA_DIR, now_kst

# 🚨 2026-08-17 — env 우회 신설. 이게 없어서 테스트가 **운영 원장에 실제로 append** 했다
#   (스위트 1회당 5행 · 005930 진입가 70000.0/80000.0 · 슬리피지 0.0 = 픽스처).
#   telegram 통수 원장·rule_change_log 와 같은 클래스이며 처방도 같다.
_PATH = os.environ.get("VERITY_BACKTEST_GAP_PATH") or os.path.join(
    DATA_DIR, "metadata", "backtest_gap.jsonl")


def log_gap(
    ticker: str,
    backtest_entry_price: Optional[float],
    sim_entry_price: Optional[float],
    backtest_exit_price: Optional[float] = None,
    sim_exit_price: Optional[float] = None,
    backtest_return_pct: Optional[float] = None,
    sim_return_pct: Optional[float] = None,
    note: str = "",
    *,
    side: Optional[str] = None,
    execution_mode: Optional[str] = None,
    price_source: Optional[str] = None,
    receipt_status: Optional[str] = None,
    filled_qty: Optional[int] = None,
) -> Dict[str, Any]:
    """1건 갭 로깅."""
    os.makedirs(os.path.dirname(_PATH), exist_ok=True)
    entry_slippage_pct = round((sim_entry_price - backtest_entry_price) / backtest_entry_price * 100, 4) if backtest_entry_price and sim_entry_price is not None else None
    exit_slippage_pct = None
    if backtest_exit_price and sim_exit_price:
        exit_slippage_pct = round((sim_exit_price - backtest_exit_price) / backtest_exit_price * 100, 4)
    return_gap = None
    if backtest_return_pct is not None and sim_return_pct is not None:
        return_gap = round(sim_return_pct - backtest_return_pct, 2)

    entry = {
        "date": now_kst().strftime("%Y-%m-%d"),
        "timestamp": now_kst().strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "ticker": ticker,
        "backtest_entry": backtest_entry_price,
        "sim_entry": sim_entry_price,
        "entry_slippage_pct": entry_slippage_pct,
        "backtest_exit": backtest_exit_price,
        "sim_exit": sim_exit_price,
        "exit_slippage_pct": exit_slippage_pct,
        "backtest_return_pct": backtest_return_pct,
        "sim_return_pct": sim_return_pct,
        "return_gap_pct": return_gap,
        "note": note,
        "side": side,
        "execution_mode": execution_mode,
        "price_source": price_source,
        "receipt_status": receipt_status,
        "filled_qty": filled_qty,
    }
    if execution_mode in ("live", "kis_paper"):
        # Create the private journal owner-only and follow the test/path override.
        private_path = f"{_PATH}.private"
        fd = os.open(private_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        journal = os.fdopen(fd, "a", encoding="utf-8")
    else:
        journal = open(_PATH, "a", encoding="utf-8")
    with journal as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def _broker_adverse_gap(row: Dict[str, Any]) -> Optional[float]:
    """Signed price disadvantage per confirmed live receipt, before costs."""
    if (row.get("execution_mode") != "live" or row.get("price_source") != "broker_reported_fill"
            or row.get("receipt_status") not in ("PARTIALLY_FILLED", "FILLED")
            or type(row.get("filled_qty")) is not int or row["filled_qty"] <= 0):
        return None
    side = row.get("side")
    if side == "BUY":
        signal, fill = row.get("backtest_entry"), row.get("sim_entry")
    elif side == "SELL":
        signal, fill = row.get("backtest_exit"), row.get("sim_exit")
    else:
        return None
    try:
        if not all(type(p) in (int, float) and math.isfinite(p) and p > 0 for p in (signal, fill)):
            return None
        delta = (fill - signal) / signal * 100
        if math.isfinite(delta):
            return delta if side == "BUY" else -delta
    except OverflowError:
        pass
    return None


def summarize_gap(days: int = 30) -> Dict[str, Any]:
    """유효한 기록값을 지표별로 집계한다. 수익률 차이의 단위는 %p다."""
    today = now_kst().date()
    cutoff = today - timedelta(days=days)
    entry_slips: List[float] = []
    exit_slips: List[float] = []
    return_gaps: List[float] = []
    broker_gaps: List[float] = []
    observations = {
        "entry_slippage_pct": entry_slips,
        "exit_slippage_pct": exit_slips,
        "return_gap_pct": return_gaps,
    }
    for path in (_PATH, f"{_PATH}.private"):
        try:
            journal = open(path, "r", encoding="utf-8")
        except FileNotFoundError:
            continue
        with journal as f:
            for line in f:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        continue
                    observed_day = date.fromisoformat(row.get("date", ""))
                except (TypeError, ValueError):
                    continue
                if not cutoff <= observed_day <= today:
                    continue
                broker_gap = _broker_adverse_gap(row)
                if broker_gap is not None:
                    broker_gaps.append(broker_gap)
                for field, values in observations.items():
                    value = row.get(field)
                    if type(value) not in (int, float):
                        continue
                    try:
                        if math.isfinite(value):
                            values.append(value)
                    except OverflowError:
                        continue

    avg_return_gap_pp = round(mean(return_gaps), 4) if return_gaps else None
    return {
        "days": days,
        "samples": len(entry_slips),  # Historical recorded-entry values, including unknown sources.
        "recorded_exit_samples": len(exit_slips),
        "broker_fill_samples": len(broker_gaps),
        "avg_broker_adverse_gap_pct": round(mean(broker_gaps), 4) if broker_gaps else None,
        "return_samples": len(return_gaps),
        "avg_entry_slippage_pct": round(mean(entry_slips), 4) if entry_slips else None,
        "avg_exit_slippage_pct": round(mean(exit_slips), 4) if exit_slips else None,
        "avg_return_gap_pct": avg_return_gap_pp,  # Legacy key for a percentage-point difference.
        "avg_return_gap_pp": avg_return_gap_pp,
    }
