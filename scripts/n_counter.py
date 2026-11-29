#!/usr/bin/env python3
"""
n_counter.py — reset 이후 경과 기간 T 집계.

RULE 7 / docs/VALIDATION_METHODOLOGY.md §7: 경과 기간은 독립 관측 N이
아니다. 과거 정책의 reset 이력만 사용하며 표본 수 마일스톤은 재발행하지 않는다.

입력:
  - data/metadata/n_reset_policy.json (사용자가 정한 정책, 5/28 추가)

출력:
  - data/metadata/n_counter.json (경과 기간 T + 마지막 reset + 미집계 N)

동작:
  - reset history 마지막 entry 기준 today 까지의 경과일 계산
  - KR 휴장일 캘린더를 사용하며 캘린더 부재 시 평일로 근사한다.
  - 구버전 n_*_days 필드는 경과일 호환 별칭으로만 유지한다.

운영: .github/workflows/n_counter.yml 매일 KST 09:30
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = _ROOT / "data" / "metadata" / "n_reset_policy.json"
COUNTER_PATH = _ROOT / "data" / "metadata" / "n_counter.json"
KST = timezone(timedelta(hours=9))

# 2026-05-29 정밀화 — KR 휴장일 반영. api/utils/market_calendar.py 의
# is_trading_day(date, "KR") 헬퍼 사용. csv 미존재 시 weekday < 5 fallback.
sys.path.insert(0, str(_ROOT))
try:
    from api.utils.market_calendar import is_trading_day as _is_trading_day_kr
    _HAS_HOLIDAY_CSV = True
except ImportError:
    _is_trading_day_kr = None
    _HAS_HOLIDAY_CSV = False


def _today_kst() -> date:
    return datetime.now(KST).date()


def _trading_days_between(start: date, end: date) -> int:
    """start (제외) ~ end (포함) KR trading day count.

    market_calendar.is_trading_day() = weekday + KR 휴장일 csv 검증.
    csv 미존재 시 weekday < 5 fallback.
    """
    if end < start:
        return 0
    n = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if _is_trading_day_kr is not None:
            if _is_trading_day_kr(cur, "KR"):
                n += 1
        else:
            if cur.weekday() < 5:
                n += 1
        cur += timedelta(days=1)
    return n


def _load_policy() -> Dict[str, Any]:
    if not POLICY_PATH.exists():
        sys.exit(f"::error::n_reset_policy.json 부재 ({POLICY_PATH})")
    with POLICY_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def _next_milestone(n_trading: int, milestones: Dict[str, str]) -> Dict[str, Any]:
    """Legacy callers keep the object shape, without a retired countdown."""
    return {
        "status": "retired",
        "next_n": None,
        "days_remaining": None,
        "label": "독립 관측 N 별도 집계",
    }


def main() -> int:
    policy = _load_policy()
    history = policy.get("history", [])
    milestones = policy.get("milestones", {})

    if not history:
        sys.exit("::error::n_reset_policy.json history 빈 list — reset entry 없음")

    last_reset = history[-1]
    last_reset_date = date.fromisoformat(last_reset["date"])
    today = _today_kst()

    n_calendar = (today - last_reset_date).days
    n_trading = _trading_days_between(last_reset_date, today)

    next_ms = _next_milestone(n_trading, milestones)

    counter = {
        "schema_version": 2,
        "as_of": datetime.now(KST).isoformat(timespec="seconds"),
        "last_reset": {
            "date": last_reset["date"],
            "trigger": last_reset.get("trigger"),
            "note": last_reset.get("note"),
        },
        "t_calendar_days": n_calendar,
        "t_trading_days": n_trading,
        "n_independent": None,
        "sample_count_status": "not_measured",
        # Deprecated aliases: these values are elapsed days, not sample counts.
        "n_calendar_days": n_calendar,
        "n_trading_days": n_trading,
        "legacy_days_semantics": "elapsed_days_not_independent_observations",
        "next_milestone": next_ms,
        "history_count": len(history),
        "policy_version": policy.get("version"),
    }

    COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    with COUNTER_PATH.open("w", encoding="utf-8") as f:
        json.dump(counter, f, ensure_ascii=False, indent=2)

    print(f"n_counter 완료: T_trading={n_trading} / T_calendar={n_calendar}")
    print(f"  last_reset: {last_reset['date']} ({last_reset.get('trigger')})")
    print("  독립 관측 N: 미집계")
    return 0


if __name__ == "__main__":
    sys.exit(main())
