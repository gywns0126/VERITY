"""
Auto Trader — recommendations + timing 시그널을 KIS 주문으로 변환 실행.

Broker는 DI로 주입받으므로 MockKISBroker(로컬 검증)와 KISBroker(실거래)를
동일 로직으로 처리한다.

흐름:
  1. plan_orders(portfolio) → 주문 계획 (매수/매도) + 차단 사유
  2. apply_safety_limits() → 일일 한도·킬스위치·장시간·드라이런 체크
  3. execute(orders, broker) → 주문 제출 (Mock/실) → 결과 수집
  4. 이력 저장 → data/auto_trade_history.json

안전장치 (환경변수):
  AUTO_TRADE_ENABLED                (기본 false)  마스터 스위치
  AUTO_TRADE_DRY_RUN                (기본 true)   주문 제출 직전 차단
  AUTO_TRADE_MAX_DAILY_BUY_KRW      (기본 500,000)
  AUTO_TRADE_MAX_PER_STOCK_KRW      (기본 200,000)
  AUTO_TRADE_ALLOW_OVERSEAS         (기본 false)
  AUTO_TRADE_MIN_SAFETY_SCORE       (기본 70)
  AUTO_TRADE_MIN_TIMING_SCORE       (기본 70)
  AUTO_TRADE_ALLOW_AFTER_HOURS      (기본 false)  장외시간 주문 허용

킬스위치 파일: data/.auto_trade_paused  (존재 시 전체 중단)
이력 파일:     data/auto_trade_history.json
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from api.config import DATA_DIR
from api.trading.kis_broker import KISBroker, OrderResult, OrderSide, _PROD_URL
from api.trading.mock_kis_broker import MockKISBroker

KST = timezone(timedelta(hours=9))

_KILLSWITCH_PATH = os.path.join(DATA_DIR, ".auto_trade_paused")
_HISTORY_PATH = os.path.join(DATA_DIR, "auto_trade_history.json")
_UNRESOLVED = {"SUBMITTED", "PARTIALLY_FILLED", "UNKNOWN"}
logger = logging.getLogger(__name__)


@dataclass
class TradeOrder:
    side: str  # "BUY" or "SELL"
    ticker: str
    name: str
    qty: int
    price: float
    market: str = "KR"  # "KR" or "US"
    excd: str = ""  # 해외: NAS/NYS/...
    reason: str = ""
    safety_score: int = 0
    timing_score: int = 0
    currency: str = "KRW"

    def notional_krw(self, fx_rate: float = 1350.0) -> float:
        if self.currency == "USD":
            return self.price * self.qty * fx_rate
        return self.price * self.qty


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _now(now: Optional[datetime] = None) -> datetime:
    return now or datetime.now(KST)


def is_killswitch_active() -> bool:
    return os.path.exists(_KILLSWITCH_PATH)


def activate_killswitch() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_KILLSWITCH_PATH, "w", encoding="utf-8") as f:
        f.write(datetime.now(KST).isoformat())


def deactivate_killswitch() -> None:
    try:
        os.remove(_KILLSWITCH_PATH)
    except FileNotFoundError:
        pass


def is_kr_market_open(now: Optional[datetime] = None) -> bool:
    """한국 주식시장 정규장 여부 (09:00-15:30 KST, 월-금)."""
    n = _now(now)
    if n.weekday() >= 5:
        return False
    open_t = n.replace(hour=9, minute=0, second=0, microsecond=0)
    close_t = n.replace(hour=15, minute=30, second=0, microsecond=0)
    return open_t <= n <= close_t


def is_us_market_open(now: Optional[datetime] = None) -> bool:
    """미국 주식시장 정규장 여부 (KST 기준 23:30 ~ 익일 06:00, 여름시간 22:30 ~ 05:00 근사)."""
    n = _now(now)
    if n.weekday() == 5 or (n.weekday() == 6 and n.hour < 23):
        return False
    hour = n.hour + n.minute / 60.0
    return hour >= 22.5 or hour <= 6.0


# ──────────────────────────────────────────────
# 주문 계획
# ──────────────────────────────────────────────

def plan_orders(
    portfolio: Dict[str, Any],
    broker: Any,
    now: Optional[datetime] = None,
) -> Tuple[List[TradeOrder], List[Dict[str, Any]]]:
    """portfolio.recommendations와 현재 잔고를 비교해 주문 계획 생성.

    Returns:
        (orders, blocks): 실행할 주문과 차단된 후보 목록
    """
    recs = portfolio.get("recommendations") or []
    vams_holdings = portfolio.get("vams", {}).get("holdings") or []
    fx_rate = float(portfolio.get("macro", {}).get("usd_krw", {}).get("value", 1350) or 1350)

    min_safety = _env_int("AUTO_TRADE_MIN_SAFETY_SCORE", 70)
    min_timing = _env_int("AUTO_TRADE_MIN_TIMING_SCORE", 70)
    max_per_stock = _env_int("AUTO_TRADE_MAX_PER_STOCK_KRW", 200_000)
    allow_overseas = _env_bool("AUTO_TRADE_ALLOW_OVERSEAS", False)
    require_buy_rec = _env_bool("AUTO_TRADE_REQUIRE_BUY_REC", False)

    def held_tickers(rows, field):
        if not isinstance(rows, list) or any(not isinstance(row, dict)
                or not str(row.get(field) or "").strip() for row in rows):
            raise ValueError("보유종목 응답 형식 미확인")
        return {str(row[field]).strip() for row in rows}

    try:
        domestic_rows = broker.get_balance()["holdings"]
        held_kr = held_tickers(domestic_rows, "pdno")
    except Exception:
        domestic_rows = []
        held_kr = ({str(h.get("ticker", "")).strip() for h in vams_holdings
                    if h.get("currency") != "USD"} if isinstance(broker, MockKISBroker) else None)

    try:
        overseas_rows = broker.overseas_balance() if allow_overseas else []
        held_us = held_tickers(overseas_rows, "ovrs_pdno")
    except Exception:
        overseas_rows = []
        held_us = ({str(h.get("ticker", "")).strip() for h in vams_holdings
                    if h.get("currency") == "USD"} if isinstance(broker, MockKISBroker) else None)

    orders: List[TradeOrder] = []
    blocks: List[Dict[str, Any]] = []

    for r in recs:
        ticker = str(r.get("ticker", "")).strip()
        if not ticker:
            continue
        name = str(r.get("name", ticker))
        rec = str(r.get("recommendation", "")).upper()
        timing = r.get("timing") or {}
        action = str(timing.get("action", "HOLD")).upper()
        t_score = int(timing.get("timing_score", 0) or 0)
        safety = int(r.get("safety_score", 0) or 0)
        currency = str(r.get("currency", "KRW")).upper()
        price = float(r.get("price", 0) or 0)
        market = "US" if currency == "USD" else "KR"
        excd = r.get("excd") or r.get("exchange") or (
            "NAS" if market == "US" else ""
        )

        if market == "US" and not allow_overseas:
            blocks.append({
                "ticker": ticker, "name": name,
                "reason": "해외주식 자동매매 비활성 (AUTO_TRADE_ALLOW_OVERSEAS=false)",
            })
            continue

        if price <= 0:
            blocks.append({"ticker": ticker, "name": name, "reason": "가격 정보 없음"})
            continue

        if require_buy_rec:
            is_buy_signal = rec in ("BUY", "STRONG_BUY") and action in ("BUY", "STRONG_BUY")
        else:
            is_buy_signal = (
                action == "STRONG_BUY"
                or (action == "BUY" and rec in ("BUY", "STRONG_BUY"))
            )
        is_sell_signal = action in ("SELL", "STRONG_SELL")

        if market == "US" and _execution_mode(broker, False) == "kis_paper":
            # A NASD paper-account balance covers Nasdaq only. The routing fallback is no venue evidence.
            exchanges = {str(r[key]).strip().upper() for key in ("excd", "exchange", "market")
                         if r.get(key) and str(r[key]).strip().upper() not in ("US", "USA")}
            if not exchanges or not exchanges.issubset({"NAS", "NASD", "NASDAQ"}):
                if is_buy_signal or is_sell_signal:
                    blocks.append({"ticker": ticker, "name": name, "reason": "모의계좌 해당 거래소 보유 미확인"})
                continue
            excd = "NAS"
        holdings = held_us if market == "US" else held_kr
        if holdings is None:
            if is_buy_signal or is_sell_signal:
                blocks.append({"ticker": ticker, "name": name, "reason": f"{market} 증권사 보유종목 확인 필요"})
            continue
        held = ticker in holdings
        if is_buy_signal and not held:
            if safety < min_safety:
                blocks.append({
                    "ticker": ticker, "name": name,
                    "reason": f"안심점수 {safety} < {min_safety}",
                })
                continue
            if t_score < min_timing:
                blocks.append({
                    "ticker": ticker, "name": name,
                    "reason": f"타이밍점수 {t_score} < {min_timing}",
                })
                continue

            notional_krw = price * fx_rate if currency == "USD" else price
            if notional_krw <= 0:
                blocks.append({"ticker": ticker, "name": name, "reason": "단가 환산 실패"})
                continue

            qty = max(1, int(max_per_stock // notional_krw))
            if qty <= 0:
                blocks.append({
                    "ticker": ticker, "name": name,
                    "reason": f"한도 초과 (1주 {notional_krw:,.0f}원 > {max_per_stock:,}원)",
                })
                continue

            orders.append(TradeOrder(
                side="BUY", ticker=ticker, name=name, qty=qty, price=price,
                market=market, excd=excd, currency=currency,
                reason=f"{rec} / 타이밍 {t_score} / 안심 {safety}",
                safety_score=safety, timing_score=t_score,
            ))

        elif is_sell_signal and held:
            holding_qty = 0
            if market == "US":
                for h in overseas_rows:
                    if str(h.get("ovrs_pdno", "")).strip() == ticker:
                        holding_qty = int(h.get("ord_psbl_qty", 0) or 0)
                        break
            else:
                for h in domestic_rows:
                    if str(h.get("pdno", "")).strip() == ticker:
                        holding_qty = int(h.get("hldg_qty", 0) or 0)
                        break
            if holding_qty <= 0:
                blocks.append({
                    "ticker": ticker, "name": name,
                    "reason": "매도 대상이나 보유 수량 0",
                })
                continue

            orders.append(TradeOrder(
                side="SELL", ticker=ticker, name=name, qty=holding_qty, price=price,
                market=market, excd=excd, currency=currency,
                reason=f"타이밍 {action} / 점수 {t_score}",
                safety_score=safety, timing_score=t_score,
            ))

    return orders, blocks


# ──────────────────────────────────────────────
# 안전장치
# ──────────────────────────────────────────────

def apply_safety_limits(
    orders: List[TradeOrder],
    fx_rate: float = 1350.0,
    now: Optional[datetime] = None,
    force_allow_after_hours: Optional[bool] = None,
    execution_mode: Optional[str] = None,
) -> Tuple[List[TradeOrder], List[Dict[str, Any]]]:
    """킬스위치·장시간·일일 한도 등을 적용해 실행 가능 주문만 필터링."""
    blocks: List[Dict[str, Any]] = []
    if not orders:
        return [], blocks

    if is_killswitch_active():
        blocks.extend({
            "ticker": o.ticker, "name": o.name,
            "reason": "킬스위치 활성화 (.auto_trade_paused)",
        } for o in orders)
        return [], blocks

    allow_after_hours = (
        force_allow_after_hours
        if force_allow_after_hours is not None
        else _env_bool("AUTO_TRADE_ALLOW_AFTER_HOURS", False)
    )

    max_daily_buy = _env_int("AUTO_TRADE_MAX_DAILY_BUY_KRW", 500_000)
    today_spent = _today_buy_spent_krw(mode=execution_mode)
    remaining = max(0, max_daily_buy - today_spent)

    passed: List[TradeOrder] = []
    for o in orders:
        if o.market == "KR" and not allow_after_hours and not is_kr_market_open(now):
            blocks.append({
                "ticker": o.ticker, "name": o.name,
                "reason": "한국 장외시간 — 주문 차단",
            })
            continue
        if o.market == "US" and not allow_after_hours and not is_us_market_open(now):
            blocks.append({
                "ticker": o.ticker, "name": o.name,
                "reason": "미국 장외시간 — 주문 차단",
            })
            continue

        if o.side == "BUY":
            cost = o.notional_krw(fx_rate)
            if cost > remaining:
                blocks.append({
                    "ticker": o.ticker, "name": o.name,
                    "reason": f"일일 매수 한도 초과 (누적 {today_spent:,.0f} + {cost:,.0f} > {max_daily_buy:,})",
                })
                continue
            remaining -= cost

        passed.append(o)

    return passed, blocks


def _same_budget(mode, previous):
    # An unclassified historical receipt could be live. Only known simulated
    # modes can safely be excluded from a real submission's checks.
    return (not mode or previous in (None, "unverified") or previous == mode
            or mode == "unverified" and previous == "live")


def _legacy_receipt_today(row, today):
    # Older FILLED included acknowledgements; FAILED included response loss.
    return (row.get("execution_mode") is None and row.get("dry_run") is not True
            and row.get("status") in ("FILLED", "FAILED")
            and str(row.get("date") or "").startswith(today))


def _today_buy_spent_krw(history=None, mode=None) -> float:
    if history is None:
        history = load_history()
    today = datetime.now(KST).strftime("%Y-%m-%d")
    total = 0.0
    for rec in history:
        if (rec.get("date", "").startswith(today) and rec.get("side") == "BUY"
                and _same_budget(mode, rec.get("execution_mode"))):
            if (rec.get("status") == "FILLED" or rec.get("status") in _UNRESOLVED
                    or _legacy_receipt_today(rec, today)):
                # Reserve the whole submission while an outstanding remainder is unconfirmed.
                total += float(rec.get("reserved_notional_krw", rec.get("notional_krw", 0)) or 0)
    return total


# ──────────────────────────────────────────────
# 실행
# ──────────────────────────────────────────────

def _log_backtest_gap_safe(ticker: str, signal_price: float, fill_price: float,
                           side: str, mode: str, status: str, filled_qty: int, note: str) -> None:
    """Record a directional price comparison after the receipt is saved."""
    try:
        from api.metadata import backtest_gap
        sources = {"live": "broker_reported_fill", "kis_paper": "broker_paper_fill", "mock": "model_fill"}
        backtest_gap.log_gap(
            ticker=ticker,
            backtest_entry_price=signal_price if side == "BUY" else None,
            sim_entry_price=fill_price if side == "BUY" else None,
            backtest_exit_price=signal_price if side == "SELL" else None,
            sim_exit_price=fill_price if side == "SELL" else None,
            side=side, execution_mode=mode, price_source=sources.get(mode),
            receipt_status=status, filled_qty=filled_qty, note=note,
        )
    except Exception as e:
        logger.debug("backtest_gap 기록 실패: %s", e)


# 등록 E2 밴드 (PREREG_AUTO_EXECUTION_GATE_2026_08_03 · 부기 2026-08-26) —
# 🚨 임계 변경 금지. 8/26 배선은 이 판정의 **가격 입력을 실시간으로** 올린 것뿐이다.
E2_FILL_BAND = 0.02


def _execution_mode(broker, dry_run):
    if dry_run:
        return "dry_run"
    if isinstance(broker, MockKISBroker):
        return "mock"
    if isinstance(broker, KISBroker):
        if broker.base_url == _PROD_URL:
            return "live"
        if broker.base_url == "https://openapivts.koreainvestment.com:29443":
            return "kis_paper"
    return "unverified"


def _receipt_status(res, requested_qty, mode):
    raw = res.raw if isinstance(getattr(res, "raw", None), dict) else {}
    rt_cd = getattr(res, "rt_cd", None)
    if rt_cd is None:
        rt_cd = raw.get("rt_cd")  # Compatibility with earlier adapters.
    if res.success is not True:
        if res.success is False and (mode == "mock" or rt_cd == "1"):
            return "FAILED"
        return "UNKNOWN"
    order_id = res.order_id
    if (not isinstance(order_id, str) or not order_id.strip() or rt_cd not in (None, "0")
            or order_id.strip().strip("0") == ""
            or ("ODNO" in raw and (not isinstance(raw["ODNO"], str) or raw["ODNO"].strip() != order_id.strip()))
            or ("KRX_FWDG_ORD_ORGNO" in raw and not raw.get("ODNO"))):
        return "UNKNOWN"
    qty = getattr(res, "filled_qty", None)
    price = getattr(res, "filled_price", None)
    if (mode != "unverified" and type(qty) is int and 0 < qty <= requested_qty
            and type(price) in (int, float) and math.isfinite(price) and price > 0):
        return "FILLED" if qty == requested_qty else "PARTIALLY_FILLED"
    return "SUBMITTED"


def check_live_band(
    live_price: Optional[float],
    signal_price: float,
    band: float = E2_FILL_BAND,
) -> Dict[str, Any]:
    """집행 직전 실시간가 E2 판정 (PM 승인 2026-08-26 — 규칙 무변경, 입력 충실도만).

    - live 있음 + 밴드 내  → ok, 제출가 = 실시간가 (source=live_quote)
    - live 있음 + 밴드 밖  → 미집행 (추격 금지 — E2 등록 규칙 그대로)
    - live 없음(조회 실패) → ok, 제출가 = 신호가 (source=signal_price_fallback,
      종전 동작과 동일 — 실시간 조회가 죽어도 집행이 멎지 않게 폴백)
    """
    if not signal_price or signal_price <= 0:
        return {"ok": False, "submit_price": None, "source": "invalid_signal", "band_pct": None}
    if live_price is None or live_price <= 0:
        return {"ok": True, "submit_price": signal_price,
                "source": "signal_price_fallback", "band_pct": None}
    b = abs(live_price / signal_price - 1.0)
    # 부동소수 경계 보호 — 정확히 ±2% 는 통과 (등록 문언 "±2% 밴드" = 경계 포함)
    if b > band + 1e-9:
        return {"ok": False, "submit_price": None, "source": "live_quote", "band_pct": b}
    return {"ok": True, "submit_price": live_price, "source": "live_quote", "band_pct": b}


def execute(
    orders: List[TradeOrder],
    broker: Any,
    dry_run: bool = True,
    fx_rate: float = 1350.0,
    *,
    analysis_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """주문 실행. dry_run=True면 broker 호출 없이 intent만 기록.

    Returns:
        결과 리스트 [{order_id, filled_qty, filled_price, pnl, success, message, ...}]
    """
    if not orders:
        return []
    # Lock a stable inode, as the JSON file itself is atomically replaced.
    import fcntl
    directory = os.path.dirname(os.path.abspath(_HISTORY_PATH))
    os.makedirs(directory, exist_ok=True)
    lock_path = os.path.join(directory, "." + os.path.basename(_HISTORY_PATH) + ".lock")
    with open(lock_path, "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _execute_locked(orders, broker, dry_run, fx_rate, analysis_id)


def _execute_locked(orders, broker, dry_run, fx_rate, analysis_id):
    results: List[Dict[str, Any]] = []
    history = load_history()
    mode = _execution_mode(broker, dry_run)

    for o in orders:
        base_record = {
            "date": datetime.now(KST).isoformat(),
            "side": o.side,
            "ticker": o.ticker,
            "name": o.name,
            "qty": o.qty,
            "price": o.price,
            "market": o.market,
            "currency": o.currency,
            "notional_krw": o.notional_krw(fx_rate),
            "reason": o.reason,
            "dry_run": dry_run,
            "execution_mode": mode,
        }
        if analysis_id:
            base_record["analysis_id"] = analysis_id

        if dry_run:
            result = {
                **base_record,
                "status": "DRY_RUN",
                "order_id": f"DRY{len(history) + len(results) + 1:08d}",
                "filled_qty": None,
                "filled_price": None,
                "pnl": None,
                "success": True,
                "message": "DRY_RUN — 실주문 미전송",
            }
        else:
            today = base_record["date"][:10]
            if any((row.get("status") in _UNRESOLVED or _legacy_receipt_today(row, today)
                    or (analysis_id and row.get("analysis_id") == analysis_id and row.get("status") == "FILLED"))
                   and row.get("ticker") == o.ticker and row.get("side") == o.side
                   and row.get("market", "KR") == o.market
                   and _same_budget(mode, row.get("execution_mode")) for row in history):
                result = {
                    **base_record, "status": "BLOCKED", "success": False, "order_id": "",
                    "filled_qty": None, "filled_price": None, "pnl": None,
                    "message": "같은 종목·방향의 앞선 미확인 주문 또는 동일 분석의 체결 기록이 있습니다.",
                }
                results.append(result)
                history.append(result)
                continue
            # auto_trader 는 VAMS 시그널 기반 자동 매매 — source=VAMS_SIGNAL 명시
            trade_context = {
                "source": "VAMS_SIGNAL",
                "reason": getattr(o, "reason", None) or f"VAMS auto-trade {o.side}",
                "brain_grade": getattr(o, "brain_grade", None),
                "brain_score": getattr(o, "brain_score", None),
                "regime": getattr(o, "regime", None),
                "vams_profile": getattr(o, "profile", None),
            }
            # ── 집행 직전 실시간가 참조 (PM 승인 2026-08-26) ──
            # KR 만 배선 (주문 자체가 KR 전용 — US 는 PM 결정 전 미배선).
            # 판정 실패(밴드 이탈) = 추격하지 않고 미집행 — E2 등록 규칙 그대로.
            _live = None
            if o.market == "KR":
                try:
                    _q = broker.get_current_price(o.ticker)
                    _live = float(_q.get("stck_prpr") or 0) or None
                except Exception:
                    _live = None
            _chk = check_live_band(_live, float(o.price or 0))
            if not _chk["ok"]:
                result = {
                    **base_record,
                    "status": "BLOCKED", "order_id": "",
                    "filled_qty": None, "filled_price": None,
                    "success": False, "pnl": None,
                    "submit_price_source": _chk["source"], "fill_source": None, "live_price": _live,
                    "message": (
                        f"E2 실시간 밴드 이탈 {_chk['band_pct']:.2%} — 미집행(추격 금지)"
                        if _chk["band_pct"] is not None else "신호가 무효 — 미집행"
                    ),
                }
                results.append(result)
                history.append(result)
                continue
            _submit = _chk["submit_price"]
            # The permitted live quote may cost more than the price used in the plan.
            submitted_krw = o.qty * float(_submit) * (fx_rate if o.currency == "USD" else 1)
            if o.side == "BUY" and mode != "mock" and (
                    _today_buy_spent_krw(history, mode) + submitted_krw
                    > _env_int("AUTO_TRADE_MAX_DAILY_BUY_KRW", 500_000)):
                result = {
                    **base_record, "status": "BLOCKED", "success": False, "order_id": "",
                    "filled_qty": None, "filled_price": None, "pnl": None,
                    "message": "제출가와 앞선 주문 예약액을 합산하면 일일 매수 한도를 넘습니다.",
                }
                results.append(result)
                history.append(result)
                continue

            # A crash at any point after this write leaves a recognizable,
            # budget-consuming unknown order. Never send if persistence fails.
            reservation = {
                **base_record, "status": "UNKNOWN", "success": False, "order_id": "",
                "filled_qty": None, "filled_price": None, "pnl": None,
                "message": "제출 직전 기록됨. 증권사 접수 여부 확인 필요.",
                "submit_price_source": _chk["source"], "submit_price": _submit,
                "fill_source": None, "live_price": _live,
            }
            if o.side == "BUY":
                reservation["reserved_notional_krw"] = max(submitted_krw, base_record["notional_krw"])
            history.append(reservation)
            save_history(history)
            try:
                if o.market == "KR":
                    side_enum = OrderSide.BUY if o.side == "BUY" else OrderSide.SELL
                    res: OrderResult = broker.place_order(
                        ticker=o.ticker, side=side_enum, qty=o.qty,
                        price=int(_submit), order_type="00",
                        context=trade_context,
                    )
                else:
                    res = broker.overseas_order(
                        excd=o.excd or "NAS", ticker=o.ticker,
                        side=o.side.lower(), qty=o.qty, price=o.price,
                        order_type="00",
                        context=trade_context,
                    )
                status = _receipt_status(res, o.qty, mode)
                has_fill = status in ("FILLED", "PARTIALLY_FILLED")
                result = {
                    **base_record,
                    "status": status,
                    "order_id": res.order_id if status in ("SUBMITTED", "FILLED", "PARTIALLY_FILLED") else "",
                    "filled_qty": res.filled_qty if has_fill else None,
                    "filled_price": res.filled_price if has_fill else None,
                    "success": status in ("SUBMITTED", "FILLED", "PARTIALLY_FILLED"),
                    "message": res.message,
                    "pnl": (res.raw or {}).get("pnl") if has_fill and isinstance(res.raw, dict) else None,
                    "submit_price_source": _chk["source"],
                    "fill_source": mode if has_fill else None,
                    "live_price": _live,
                    "submit_price": _submit,
                }
            except Exception as e:
                result = {
                    **base_record,
                    "status": "FAILED" if mode == "mock" else "UNKNOWN", "order_id": "",
                    "filled_qty": None, "filled_price": None,
                    "success": False, "message": str(e)[:200], "pnl": None,
                }
            if o.side == "BUY" and (result["status"] in _UNRESOLVED or result["status"] == "FILLED"):
                reserved_price = max(float(o.price), float(_submit), float(result.get("filled_price") or 0))
                result["reserved_notional_krw"] = o.qty * reserved_price * (fx_rate if o.currency == "USD" else 1)

            history[-1] = result
            save_history(history)
            if result["filled_qty"] and o.price:
                _log_backtest_gap_safe(ticker=o.ticker, signal_price=float(o.price),
                                       fill_price=float(result["filled_price"]), side=o.side, mode=mode,
                                       status=result["status"], filled_qty=result["filled_qty"],
                                       note=f"VAMS auto-trade {o.side} {mode} {result['status']}")
            results.append(result)
            continue
        results.append(result)
        history.append(result)

    if results and results[-1]["status"] in ("BLOCKED", "DRY_RUN"):
        save_history(history)
    return results


# ──────────────────────────────────────────────
# 이력
# ──────────────────────────────────────────────

def load_history() -> List[Dict[str, Any]]:
    try:
        with open(_HISTORY_PATH, "r", encoding="utf-8") as f:
            history = json.load(f)
    except FileNotFoundError:
        return []
    if not isinstance(history, list) or not all(isinstance(row, dict) for row in history):
        raise ValueError("주문 이력 형식을 확인해야 합니다.")
    return history


def save_history(history: List[Dict[str, Any]]) -> None:
    directory = os.path.dirname(os.path.abspath(_HISTORY_PATH))
    os.makedirs(directory, exist_ok=True)
    prefix = "." + os.path.basename(_HISTORY_PATH) + "."
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, _HISTORY_PATH)
        parent = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# ──────────────────────────────────────────────
# 통합 엔트리
# ──────────────────────────────────────────────

def run_auto_trade_cycle(
    portfolio: Dict[str, Any],
    broker: Optional[Any] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """포트폴리오 한 사이클. Broker 미지정 시 factory로 자동 선택.

    Returns: {orders, blocks, results, master_enabled, dry_run}
    """
    from api.trading import get_broker

    master_enabled = _env_bool("AUTO_TRADE_ENABLED", False)
    dry_run = _env_bool("AUTO_TRADE_DRY_RUN", True)

    if broker is None:
        broker = get_broker()

    fx_rate = float(portfolio.get("macro", {}).get("usd_krw", {}).get("value", 1350) or 1350)

    orders, plan_blocks = plan_orders(portfolio, broker, now=now)

    if not master_enabled:
        return {
            "orders": [asdict(o) for o in orders],
            "blocks": plan_blocks + [{"reason": "AUTO_TRADE_ENABLED=false — 마스터 스위치 OFF"}],
            "results": [],
            "master_enabled": False,
            "dry_run": dry_run,
        }

    passed, safety_blocks = apply_safety_limits(orders, fx_rate=fx_rate, now=now,
                                               execution_mode=_execution_mode(broker, dry_run))
    provenance = portfolio.get("analysis_provenance")
    analysis_id = None
    if isinstance(provenance, dict):
        for field in ("analysis_run_id", "analysis_completed_at"):
            value = provenance.get(field)
            if type(value) in (int, str) and str(value).strip():
                analysis_id = f"{field}:{value}"
                break
    results = execute(passed, broker, dry_run=dry_run, fx_rate=fx_rate, analysis_id=analysis_id)

    return {
        "orders": [asdict(o) for o in orders],
        "passed": [asdict(o) for o in passed],
        "blocks": plan_blocks + safety_blocks,
        "results": results,
        "master_enabled": True,
        "dry_run": dry_run,
    }
