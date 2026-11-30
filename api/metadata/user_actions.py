"""
사용자 액션 로깅 — 2-레이어 구조.

레이어:
  Layer 1 — KIS 자동 로깅: 주문 응답 및 수신 미확인 (kis_broker)
  Layer 2 — Vercel API 수동 로깅: VAMS 승인/거절 + 수동 오버라이드 (order.py)
  CLI: 디버깅 전용. 메인 흐름 연결 금지

로깅하면 안 되는 것:
  - VAMS 시뮬레이션 실행
  - Brain 스캔
  - 단순 조회·클릭
  → 신호 오염 방지

저장:
  - data/history/trade_log.jsonl (append-only, 로컬 비공개)
  - Supabase trade_actions 테이블 (envvar 활성화 시 옵션)
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

from api.config import DATA_DIR, now_kst

_logger = logging.getLogger(__name__)
_PATH = os.path.join(DATA_DIR, "history", "trade_log.jsonl")

VALID_SOURCES = {"KIS_AUTO", "VERCEL_MANUAL", "VAMS_SIGNAL", "CLI_DEBUG"}
VALID_ACTIONS = {"BUY", "SELL", "HOLD", "OVERRIDE"}


def log_action(
    source: str,
    ticker: str,
    action: str,
    qty: Optional[float] = None,
    price: Optional[float] = None,
    filled_at: Optional[str] = None,
    reason: str = "",
    brain_grade: Optional[str] = None,
    brain_score: Optional[float] = None,
    regime: Optional[str] = None,
    vams_profile: Optional[str] = None,
    # 호환성: 옛 호출자(quantity/system_grade/user_note)가 있을 수 있음
    quantity: Optional[float] = None,
    system_grade: Optional[str] = None,
    user_note: Optional[str] = None,
    *,
    order_status: Optional[str] = None,
    order_id: Optional[str] = None,
    execution_mode: Optional[str] = None,
    requested_qty: Optional[float] = None,
    requested_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    액션 1건 로깅. append-only. KIS 주문 요청 결과 또는 승인·오버라이드를 기록.

    Args:
        source: "KIS_AUTO" | "VERCEL_MANUAL" | "VAMS_SIGNAL" | "CLI_DEBUG"
        ticker: 종목 코드
        action: "BUY" | "SELL" | "HOLD" | "OVERRIDE"
        qty: 수량 (또는 quantity 호환 인자)
        price: 단가
        filled_at: 호출자 신고 시각. 주문 응답에는 체결 시각을 기록하지 않는다.
        reason: Brain 등급 / VAMS 시그널 / 수동 메모 등 컨텍스트
        brain_grade: 로깅 시점 Brain 등급 (system_grade 호환)
        brain_score: 로깅 시점 Brain score
        regime: 로깅 시점 매크로 국면 (NORMAL/WATCH/EARLY_BEAR/CONFIRMED_BEAR/PANIC)
        vams_profile: "aggressive" | "moderate" | "safe"
    """
    os.makedirs(os.path.dirname(_PATH), exist_ok=True)

    # 호환성 맵핑
    qty = qty if qty is not None else quantity
    brain_grade = brain_grade or system_grade
    if user_note and not reason:
        reason = user_note

    # 입력 검증
    src = (source or "").upper()
    if src not in VALID_SOURCES:
        _logger.warning("log_action invalid source=%s — UNKNOWN 으로 기록", source)
        src = "UNKNOWN"
    act = (action or "").upper()
    if act not in VALID_ACTIONS:
        _logger.warning("log_action invalid action=%s — UNKNOWN 으로 기록", action)
        act = "UNKNOWN"

    timestamp = now_kst().strftime("%Y-%m-%dT%H:%M:%S+09:00")
    entry = {
        "timestamp": timestamp,
        "filled_at": None,  # The action logger receives no authenticated execution confirmations.
        "reported_filled_at": filled_at if order_status is None else None,
        "event_kind": "action" if order_status is None else "order_response",
        "source": src,
        "ticker": ticker,
        "action": act,
        "qty": qty,
        "price": price,
        "reason": reason,
        "brain_grade": brain_grade,
        "brain_score": brain_score,
        "regime": regime,
        "vams_profile": vams_profile,
        "agreement": _check_agreement(act, brain_grade),
    }

    if order_status is not None:
        status = order_status if order_status in ("accepted", "rejected") else "unknown"
        if status == "accepted" and not order_id:
            status = "unknown"
        entry.update(order_status=status, has_broker_order_id=bool(order_id), execution_mode=execution_mode,
                     requested_qty=requested_qty, requested_price=requested_price,
                     qty=None, price=None)

    # JSONL 기록 (메인 저장)
    with open(_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # Supabase 옵션 (envvar 활성화 시) — 실패해도 로깅은 성공으로 간주
    if os.environ.get("VERITY_SUPABASE_TRADE_LOG", "").lower() in ("1", "true", "yes"):
        _push_to_supabase(entry)

    return entry


def _push_to_supabase(entry: Dict[str, Any]) -> None:
    """Supabase trade_actions 테이블 push (옵션). 실패는 로깅만."""
    try:
        from api.utils.supabase_client import insert_row  # type: ignore
        insert_row("trade_actions", entry)
    except Exception as e:
        _logger.warning("supabase trade_log push failed: %s", e)


def _check_agreement(action: str, grade: Optional[str]) -> str:
    """본인 액션 vs 시스템 등급 일치 여부."""
    a = (action or "").upper()
    if a == "OVERRIDE":
        return "user_override"
    if not grade:
        return "no_signal"
    g = grade.upper()
    if a == "BUY" and g in ("BUY", "STRONG_BUY"):
        return "agree"
    if a in ("SELL", "HOLD") and g in ("AVOID", "STRONG_AVOID", "CAUTION"):
        return "agree"
    if a == "BUY" and g in ("AVOID", "STRONG_AVOID", "CAUTION"):
        return "disagree_user_buy_system_avoid"
    if a == "SELL" and g in ("BUY", "STRONG_BUY"):
        return "disagree_user_sell_system_buy"
    return "neutral"


def load_actions(days: int = 90, source_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    최근 N일치 액션 로드.

    Args:
        source_filter: "KIS_AUTO" | "VERCEL_MANUAL" | None(전체)
    """
    if not os.path.exists(_PATH):
        return []
    out = []
    cutoff = now_kst().timestamp() - days * 86400
    src_f = source_filter.upper() if source_filter else None
    with open(_PATH, "r", encoding="utf-8") as f:
        for line in f:
            try:
                e = json.loads(line)
                if not isinstance(e, dict):
                    continue
                if src_f and e.get("source", "") != src_f:
                    continue
                e_ts = _parse_ts(e.get("timestamp", ""))
                if e_ts >= cutoff:
                    out.append(e)
            except (json.JSONDecodeError, ValueError):
                continue
    return out


def _parse_ts(ts_str: str) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(ts_str).timestamp()
    except (ValueError, TypeError):
        return 0.0


def summarize(days: int = 90, source_filter: Optional[str] = None) -> Dict[str, Any]:
    """기간 + source 별 요약 — 본인 vs 시스템 일치율."""
    actions = load_actions(days, source_filter=source_filter)
    total = len(actions)
    outcomes = {"accepted": 0, "rejected": 0, "unknown": 0}
    accepted_by_mode = {"live": 0, "kis_paper": 0, "unverified": 0}
    legacy = 0
    decisions = []
    for action in actions:
        kind = action.get("event_kind")
        if kind == "order_response":
            status = action.get("order_status")
            if status not in ("accepted", "rejected") or (status == "accepted" and action.get("has_broker_order_id") is not True and not action.get("order_id")):
                status = "unknown"
            outcomes[status] += 1
            if status != "accepted":
                continue
            mode = action.get("execution_mode")
            accepted_by_mode[mode if mode in ("live", "kis_paper") else "unverified"] += 1
        elif kind != "action":
            legacy += 1
            continue
        decisions.append(action)
    agree = sum(a.get("agreement") == "agree" for a in decisions)
    user_buy_system_avoid = sum(a.get("agreement") == "disagree_user_buy_system_avoid" for a in decisions)
    user_sell_system_buy = sum(a.get("agreement") == "disagree_user_sell_system_buy" for a in decisions)
    overrides = sum(a.get("agreement") == "user_override" for a in decisions)
    comparable = agree + user_buy_system_avoid + user_sell_system_buy

    # source 별 분해
    by_source: Dict[str, int] = {}
    for a in actions:
        s = a.get("source", "UNKNOWN")
        by_source[s] = by_source.get(s, 0) + 1

    return {
        "days": days,
        "source_filter": source_filter,
        "total_actions": total,
        "order_outcomes": outcomes,
        "accepted_by_mode": accepted_by_mode,
        "legacy_unclassified": legacy,
        "verified_fill_count": None,  # No execution-confirmation feed joins this action journal.
        "agreement_comparable": comparable,
        "agreement_count": agree,
        "agreement_rate": round(agree / comparable * 100, 1) if comparable else None,
        "user_buy_system_avoid": user_buy_system_avoid,
        "user_sell_system_buy": user_sell_system_buy,
        "overrides": overrides,
        "no_signal_count": sum(1 for a in decisions if a.get("agreement") == "no_signal"),
        "by_source": by_source,
    }


def report_lines(summary: Dict[str, Any]) -> List[str]:
    """운영 리포트의 기록 분모·판단 비교·체결 관측 범위를 동일하게 표시한다."""
    if not summary.get("total_actions"):
        return ["행동 기록 0건 · 실체결 미측정"]
    counts = summary["order_outcomes"]
    n = summary["agreement_comparable"]
    agreement = (f"판단 방향 비교 {n}건 중 일치 {summary['agreement_count']}건 "
                 f"({summary['agreement_rate']}%)" if n else "판단 방향 비교 가능 0건")
    modes = summary["accepted_by_mode"]
    return [f"전체 행동 기록 {summary['total_actions']}건 · 주문 접수 {counts['accepted']}건 · "
            f"거절 {counts['rejected']}건 · 응답 미확인 {counts['unknown']}건 · "
            f"기존 유형 미확인 {summary['legacy_unclassified']}건",
            f"접수 환경별 실전 {modes['live']}건 · 모의 {modes['kis_paper']}건 · 미확인 {modes['unverified']}건",
            agreement, "체결 확인 자료 미연결 · 실체결 건수와 투자 적중률 미측정"]
