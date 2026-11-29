"""
기술적 지표 분석 엔진 v2 (Sprint 3)
- Wilder RSI (지수 스무딩)
- 거래량 방향 구분 (상승/하락 동반)
- 추세 강도 판단 (ADX 근사)
- 데드크로스 탐지

Phase 0 (2026-05-01) — ATR 표준화 마이그레이션 (P-01 ~ P-09 patch).
ATR 산출 헬퍼 함수 분리 + Wilder EMA 표준 + A/B 비교 로깅.
환경변수 정의는 api/config.py 단일 위치 (P-01).
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
from datetime import datetime, timedelta

from api.config import now_kst  # tz-aware KST (datetime.now() naive 금지, RULE)
from pathlib import Path

import pandas as pd
import yfinance as yf

# Phase 0 (P-01): 환경변수는 config.py 단일 정의 사용. 모듈 변수 재정의 X.
from api.config import (
    ATR_METHOD,
    ATR_MIGRATION_LOGGING,
    ATR_MIGRATION_START_DATE,
    ATR_MIN_PERIOD,
)

log = logging.getLogger(__name__)

ATR_MIGRATION_LOG_PATH = Path("data/metadata/atr_migration_log.jsonl")
ATR_MIGRATION_LOG_MAX_SIZE_BYTES = 5 * 1024 * 1024  # 5MB (Phase 0 P-07)

# Phase 0 P-08 — outlier alert
OUTLIER_COUNTER_PATH = Path("data/metadata/atr_migration_outlier_counter.json")
OUTLIER_DAILY_THRESHOLD = 5  # 일 5건 초과 시 텔레그램 alert (1일 1회)
OUTLIER_DIFF_PCT_THRESHOLD = 30.0  # diff_pct 30% 초과 = outlier


def _increment_outlier_counter(ticker: str = "") -> int:
    """오늘 outlier ticker 추가, unique 종목 수 반환.

    이전 (occurrence 단위) → 현재 (unique ticker set). 같은 종목이 cron 마다 반복
    카운트되어 임계 false trigger 했던 결함 수정 (2026-05-06).
    """
    today = datetime.now().strftime("%Y-%m-%d")
    data: dict = {}
    if OUTLIER_COUNTER_PATH.exists():
        try:
            data = json.loads(OUTLIER_COUNTER_PATH.read_text())
        except Exception:
            data = {}
    if data.get("date") != today:
        data = {"date": today, "tickers": [], "alerted": False}

    # 옛 schema (count 필드만) 만나면 빈 tickers 로 재시작
    if "tickers" not in data:
        data = {"date": today, "tickers": [], "alerted": False}

    if ticker and ticker not in data["tickers"]:
        data["tickers"].append(ticker)

    OUTLIER_COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTLIER_COUNTER_PATH.write_text(json.dumps(data, ensure_ascii=False))
    return len(data["tickers"])


def _send_outlier_alert_if_needed(count: int) -> None:
    """일 unique N종목 이상 시 텔레그램 alert (1일 1회만).

    count = unique ticker 수 (2026-05-06 결함 수정 후).
    """
    if count < OUTLIER_DAILY_THRESHOLD:
        return
    if not OUTLIER_COUNTER_PATH.exists():
        return
    try:
        data = json.loads(OUTLIER_COUNTER_PATH.read_text())
    except Exception:
        return
    if data.get("alerted"):
        return  # 오늘 이미 발송

    tickers = data.get("tickers") or []
    ticker_list = ", ".join(tickers[:8]) + (f" 외 {len(tickers) - 8}건" if len(tickers) > 8 else "")

    try:
        from api.notifications.telegram import send_message
        send_message(
            f"⚠️ ATR 마이그레이션 outlier 폭증\n"
            f"  오늘 {OUTLIER_DIFF_PCT_THRESHOLD:.0f}%+ diff unique: {count}종목\n"
            f"  종목: {ticker_list}\n"
            f"  임계 {OUTLIER_DAILY_THRESHOLD}종목 초과\n"
            f"  AdminDashboard CardATRMigration 확인 필요\n"
            f"  필요 시 scripts/rollback_atr_to_sma.sh 실행"
        )
        data["alerted"] = True
        OUTLIER_COUNTER_PATH.write_text(json.dumps(data, ensure_ascii=False))
    except Exception as e:
        log.error(f"Outlier alert failed: {e}")


def _rotate_migration_log_if_needed() -> None:
    """Phase 0 P-07 — atr_migration_log.jsonl 자동 archival.

    파일 크기 5MB 초과 시 data/metadata/archive/ 에 gz 압축 후 원본 삭제.
    """
    log_path = ATR_MIGRATION_LOG_PATH
    if not log_path.exists():
        return
    try:
        if log_path.stat().st_size <= ATR_MIGRATION_LOG_MAX_SIZE_BYTES:
            return
    except OSError:
        return

    archive_dir = log_path.parent / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    archive_path = archive_dir / f"atr_migration_log_{timestamp}.jsonl.gz"

    try:
        with open(log_path, "rb") as f_in:
            with gzip.open(archive_path, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
        log_path.unlink()
        log.info(f"ATR migration log archived: {archive_path}")
    except Exception as e:
        log.error(f"ATR migration log rotation failed: {e}")


def _should_log_migration() -> bool:
    """Phase 0 P-05 — A/B 비교 로깅 활성 조건 (3개 모두 충족).

    1. ATR_MIGRATION_LOGGING=true
    2. UNIVERSE_RAMP_UP_STAGE <= 1000 (Phase 2-A Stage 4 진입 전)
    3. 마이그레이션 commit 후 14일 이내
    """
    if not ATR_MIGRATION_LOGGING:
        return False

    # 조건 2: universe 크기 (Phase 2-A 진행 시 자동 비활성)
    raw = os.environ.get("UNIVERSE_RAMP_UP_STAGE", "85").strip()
    try:
        universe_stage = int(raw) if raw else 85
        if universe_stage > 1000:
            return False
    except ValueError:
        pass

    # 조건 3: 마이그레이션 시작 후 14일
    if ATR_MIGRATION_START_DATE:
        try:
            start = datetime.fromisoformat(ATR_MIGRATION_START_DATE)
            if datetime.now() > start + timedelta(days=14):
                return False
        except ValueError:
            log.warning(
                f"Invalid ATR_MIGRATION_START_DATE: {ATR_MIGRATION_START_DATE!r} "
                "(expected ISO YYYY-MM-DD)."
            )

    return True


def compute_true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """True Range 표준 정의: TR = max(H-L, |H-prevC|, |L-prevC|)."""
    prev_close = close.shift(1)
    tr = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1).dropna()
    return tr


def compute_atr_14d(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    method: str | None = None,
):
    """14-period ATR 산출 (Phase 0 헬퍼, P-01).

    Args:
        method: "wilder_ema_14" (default) | "sma_14" (legacy/rollback).
                None 이면 환경변수 ATR_METHOD 사용.

    Returns:
        (atr_value, atr_pct, method_used) 튜플. 데이터 부족 시 (None, None, method).
    """
    if method is None:
        method = ATR_METHOD

    min_period = ATR_MIN_PERIOD
    if len(close) < min_period or len(high) < min_period or len(low) < min_period:
        return None, None, method

    tr = compute_true_range(high, low, close)
    if len(tr) < 14:
        return None, None, method

    if method == "wilder_ema_14":
        # Wilder smoothing: alpha = 1/14, adjust=False
        atr_val = tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1]
    elif method == "sma_14":
        # Legacy SMA (rollback 전용)
        atr_val = tr.rolling(14).mean().iloc[-1]
    else:
        raise ValueError(f"Unknown ATR method: {method}")

    if pd.notna(atr_val) and atr_val > 0:
        price = float(close.iloc[-1])
        atr_pct = round(atr_val / price * 100, 2) if price > 0 else None
        return round(float(atr_val), 4), atr_pct, method

    return None, None, method


def compute_atr_with_ab_comparison(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    ticker: str = "unknown",
):
    """A/B 비교 로깅 (Phase 0 마이그레이션 14일).

    Wilder + SMA 둘 다 산출 후 차이 jsonl append. Wilder 결과 반환.
    P-05 가드 함수 (_should_log_migration) 가 호출 여부 결정 — 본 함수는 단순 산출+로깅.
    """
    atr_wilder, atr_wilder_pct, _ = compute_atr_14d(high, low, close, method="wilder_ema_14")

    if atr_wilder is None:
        return None, None, "wilder_ema_14"

    atr_sma, atr_sma_pct, _ = compute_atr_14d(high, low, close, method="sma_14")
    if atr_sma is None or atr_sma <= 0:
        return atr_wilder, atr_wilder_pct, "wilder_ema_14"

    diff_pct = (atr_wilder - atr_sma) / atr_sma * 100

    try:
        ATR_MIGRATION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with ATR_MIGRATION_LOG_PATH.open("a") as f:
            f.write(json.dumps({
                "ticker": ticker,
                # writer/reader 짝 정합: atr_migration_summary.py 가 KST cutoff 로 읽음 → writer 도 KST aware
                "timestamp": now_kst().isoformat(),
                "atr_wilder": atr_wilder,
                "atr_sma": atr_sma,
                "atr_wilder_pct": atr_wilder_pct,
                "atr_sma_pct": atr_sma_pct,
                "diff_pct": round(diff_pct, 2),
            }) + "\n")
    except Exception as e:
        log.warning(f"ATR migration log write failed: {e}")

    if abs(diff_pct) > OUTLIER_DIFF_PCT_THRESHOLD:
        log.warning(
            f"ATR migration big diff: ticker={ticker}, "
            f"wilder={atr_wilder:.4f}, sma={atr_sma:.4f}, diff={diff_pct:.1f}%"
        )
        # Phase 0 P-08 — outlier counter + alert (1일 5건 초과 시 telegram)
        outlier_count = _increment_outlier_counter(ticker)
        _send_outlier_alert_if_needed(outlier_count)

    # Phase 0 P-07 — rotation check (jsonl 5MB 초과 시 자동 archive)
    _rotate_migration_log_if_needed()

    return atr_wilder, atr_wilder_pct, "wilder_ema_14"


def _calc_rsi(series: pd.Series, period: int = 14) -> float:
    """Wilder RSI — 지수이동평균 기반 (표준 구현)"""
    delta = series.diff()
    gain = delta.where(delta > 0, 0.0)
    loss = -delta.where(delta < 0, 0.0)

    first_avg_gain = gain.iloc[1:period + 1].mean()
    first_avg_loss = loss.iloc[1:period + 1].mean()

    avg_gains = [first_avg_gain]
    avg_losses = [first_avg_loss]
    for i in range(period + 1, len(series)):
        ag = (avg_gains[-1] * (period - 1) + gain.iloc[i]) / period
        al = (avg_losses[-1] * (period - 1) + loss.iloc[i]) / period
        avg_gains.append(ag)
        avg_losses.append(al)

    if not avg_gains or avg_losses[-1] == 0:
        return 50.0
    rs = avg_gains[-1] / avg_losses[-1] if avg_losses[-1] != 0 else 100
    rsi = 100 - (100 / (1 + rs))
    return round(float(rsi), 2) if pd.notna(rsi) else 50.0


def _calc_macd(series: pd.Series):
    ema12 = series.ewm(span=12, adjust=False).mean()
    ema26 = series.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    signal_line = macd_line.ewm(span=9, adjust=False).mean()
    histogram = macd_line - signal_line
    return (
        round(float(macd_line.iloc[-1]), 2),
        round(float(signal_line.iloc[-1]), 2),
        round(float(histogram.iloc[-1]), 2),
    )


def analyze_technical(ticker_yf: str) -> dict:
    """
    종목의 기술적 지표 분석
    반환:
      ma5, ma20, ma60, ma120, rsi, macd, macd_signal, macd_hist,
      bb_upper, bb_lower, bb_position,
      vol_ratio, signals[], technical_score (0~100)
    """
    try:
        # 2026-05-18 fix — yfinance Yahoo anti-bot (curl_cffi session) [[yfinance_safe.yf_ticker]]
        from api.collectors.yfinance_safe import yf_ticker
        t = yf_ticker(ticker_yf)
        hist = t.history(period="1y")
        if hist.empty or len(hist) < 20:
            return _empty_result()
    except Exception:
        return _empty_result()

    return analyze_technical_from_ohlcv(
        hist["Close"].dropna(),
        hist["High"].dropna(),
        hist["Low"].dropna(),
        hist["Volume"].dropna(),
        ticker=ticker_yf,
        observation_ohlc=hist,
    )


def analyze_technical_from_ohlcv(
    close, high, low, volume, ticker: str = "", *, observation_ohlc=None
) -> dict:
    """OHLCV 만으로 기술적 지표 산출 — I/O 없는 순수 함수.

    🚨 2026-08-08 분리: `analyze_technical` 이 함수 안에서 yfinance 를 직접 호출해
       **과거 시점 재현이 불가능**했다. 그래서 지표 계산부를 그대로 떼어냈다.
       사전등록 `docs/PREREG_BACKTEST_KR_PRICE_AXES.md` §1.1 (PM 승인 안 가).

    🚨 **수식·임계·분기를 한 줄도 바꾸지 않았다. 이동만 했다.**
       `tests/test_technical_extraction.py` 가 같은 OHLCV 에 대해 분리 전후 산출이
       동일함을 고정한다. 이 함수를 고칠 때는 `analyze_technical` 소비자(운영 경로)와
       백테스트 소비자가 **동시에** 영향받는다는 점을 기억할 것.

    Args:
        close/high/low/volume: pandas Series (시간 오름차순, dropna 완료)
        ticker: ATR 마이그레이션 로그용 식별자. 계산에는 쓰지 않는다.
        observation_ohlc: 시가까지 있는 원본 봉. 제공된 경우에만 별도 TA-Lib 관측에 사용한다.
    """
    if len(close) < 5:
        return _empty_result()

    price = float(close.iloc[-1])

    # Phase 0 P-02 (2026-05-01): 인라인 ATR → 헬퍼 호출 + ticker 정규화 + 메타필드.
    # 산출법은 ATR_METHOD 환경변수 (default wilder_ema_14). 마이그레이션 14일간 A/B 비교 로깅.
    # ticker "005930.KS" → "005930" 정규화 (atr_migration_log.jsonl ticker 일관성).
    normalized_ticker = ticker.split(".")[0] if "." in ticker else ticker
    if _should_log_migration():
        atr_14d, atr_14d_pct, atr_method = compute_atr_with_ab_comparison(
            high, low, close, ticker=normalized_ticker
        )
    else:
        atr_14d, atr_14d_pct, atr_method = compute_atr_14d(high, low, close)

    def _safe_ma(n):
        if len(close) < n:
            return price
        val = close.rolling(n).mean().iloc[-1]
        return float(val) if pd.notna(val) else price

    ma5 = _safe_ma(5)
    ma20 = _safe_ma(20)
    ma60 = _safe_ma(60)
    ma120 = _safe_ma(120)

    rsi = _calc_rsi(close)
    macd_val, macd_sig, macd_hist = _calc_macd(close)

    bb_mid = close.rolling(20).mean()
    bb_std = close.rolling(20).std()
    bb_u_val = (bb_mid + 2 * bb_std).iloc[-1]
    bb_l_val = (bb_mid - 2 * bb_std).iloc[-1]
    bb_upper = float(bb_u_val) if pd.notna(bb_u_val) else price * 1.05
    bb_lower = float(bb_l_val) if pd.notna(bb_l_val) else price * 0.95
    bb_range = bb_upper - bb_lower
    bb_position = round((price - bb_lower) / bb_range * 100, 1) if bb_range > 0 else 50.0

    vol_avg20 = float(volume.rolling(20).mean().iloc[-1])
    vol_today = float(volume.iloc[-1])
    vol_ratio = round(vol_today / vol_avg20, 2) if vol_avg20 > 0 else 1.0

    price_change = (close.iloc[-1] - close.iloc[-2]) / close.iloc[-2] * 100 if len(close) >= 2 else 0
    # 5거래일 수익률 — F1 pullback_hold 트리거 입력 (PREREG_SIGNAL_FILTERS §F1, 표시용·점수 불변)
    return_5d = None
    if len(close) >= 6:
        _c5 = close.iloc[-6]
        if pd.notna(_c5) and float(_c5) > 0:
            return_5d = round((float(close.iloc[-1]) / float(_c5) - 1) * 100, 2)
    vol_direction = "up" if price_change > 0.3 else "down" if price_change < -0.3 else "flat"

    trend_strength = 0
    if len(close) >= 20:
        ma20_slope = (ma20 - float(close.rolling(20).mean().iloc[-5])) / ma20 * 100 if ma20 > 0 else 0
        if ma20_slope > 1:
            trend_strength = 2
        elif ma20_slope > 0.3:
            trend_strength = 1
        elif ma20_slope < -1:
            trend_strength = -2
        elif ma20_slope < -0.3:
            trend_strength = -1

    signals = []
    score = 50

    if price > ma20 > ma60:
        signals.append("정배열")
        score += 10
    elif price < ma20 < ma60:
        signals.append("역배열")
        score -= 10

    if len(close) >= 20:
        prev_ma5 = close.rolling(5).mean().iloc[-2]
        prev_ma20 = close.rolling(20).mean().iloc[-2]
        if pd.notna(prev_ma5) and pd.notna(prev_ma20):
            if ma5 > ma20 and float(prev_ma5) <= float(prev_ma20):
                signals.append("골든크로스(5/20)")
                score += 15
            elif ma5 < ma20 and float(prev_ma5) >= float(prev_ma20):
                signals.append("데드크로스(5/20)")
                score -= 12

    if rsi <= 30:
        signals.append(f"RSI 과매도({rsi})")
        score += 15
    elif rsi <= 40:
        signals.append(f"RSI 저점접근({rsi})")
        score += 8
    elif rsi >= 70:
        signals.append(f"RSI 과매수({rsi})")
        score -= 10
    elif rsi >= 60:
        score += 3

    if macd_hist > 0 and macd_val > macd_sig:
        signals.append("MACD 매수시그널")
        score += 10
    elif macd_hist < 0 and macd_val < macd_sig:
        signals.append("MACD 매도시그널")
        score -= 8

    if bb_position <= 10:
        signals.append("볼린저 하단터치")
        score += 12
    elif bb_position >= 90:
        signals.append("볼린저 상단터치")
        score -= 5

    if vol_ratio >= 3.0:
        if vol_direction == "up":
            signals.append("거래폭증+상승")
            score += 10
        elif vol_direction == "down":
            signals.append("거래폭증+하락(투매)")
            score -= 8
        else:
            signals.append("거래폭증")
            score += 3
    elif vol_ratio >= 1.5:
        if vol_direction == "up":
            signals.append("거래증가+상승")
            score += 5
        else:
            signals.append("거래증가")
            score += 2

    if trend_strength >= 2:
        signals.append("강한 상승추세")
        score += 5
    elif trend_strength <= -2:
        signals.append("강한 하락추세")
        score -= 5

    score = max(0, min(100, score))

    # TA-Lib observation-only 계측 (2026-06-09 착수, 점수 미반영). guarded.
    _talib_obs = {"available": False}
    if observation_ohlc is not None:
        try:
            from api.analyzers.talib_observations import compute_talib_observations
            _talib_obs = compute_talib_observations(
                observation_ohlc, self_rsi=rsi, self_macd_hist=macd_hist, self_atr=atr_14d
            )
        except Exception:
            log.debug("TA-Lib observation unavailable", exc_info=True)

    return {
        "price": round(price, 0),
        "ma5": round(ma5, 0),
        "ma20": round(ma20, 0),
        "ma60": round(ma60, 0),
        "ma120": round(ma120, 0),
        "rsi": rsi,
        "macd": macd_val,
        "macd_signal": macd_sig,
        "macd_hist": macd_hist,
        "bb_upper": round(bb_upper, 0),
        "bb_lower": round(bb_lower, 0),
        "bb_position": bb_position,
        "vol_ratio": vol_ratio,
        "vol_direction": vol_direction,
        "trend_strength": trend_strength,
        "price_change_pct": round(float(price_change), 2),
        "return_5d_pct": return_5d,
        "atr_14d": atr_14d,
        "atr_14d_pct": atr_14d_pct,
        "atr_14d_source": "operational",   # Phase 0 P-02: 운영 산출 vs 백테스트 사후 재계산 구분
        "atr_14d_method": atr_method,      # Phase 0 P-02: "wilder_ema_14" | "sma_14"
        "signals": signals,
        "technical_score": score,
        "talib_observations": _talib_obs,
    }


def _empty_result() -> dict:
    return {
        "price": 0, "ma5": 0, "ma20": 0, "ma60": 0, "ma120": 0,
        "rsi": 50, "macd": 0, "macd_signal": 0, "macd_hist": 0,
        "bb_upper": 0, "bb_lower": 0, "bb_position": 50,
        "vol_ratio": 1.0, "atr_14d": None, "atr_14d_pct": None, "return_5d_pct": None,
        "atr_14d_source": None, "atr_14d_method": None,
        "signals": [], "technical_score": 50,
        "talib_observations": {"available": False},
    }
