"""
매크로 경제 지표 수집 모듈 v2
거시/미시 동향을 종합 수집:
  거시: VIX, 금리(미10Y/한3Y), 환율, 유가, 금, 글로벌 지수
  미시: 코스피/코스닥 업종 등락, 투자자별 수급, 신용잔고 추이

2026-05-12 audit fix (HIGH #5): bare `except: pass` 패턴 → logger.warning + logged=True stderr.
feedback_data_collection_verification_mandatory 정합 (silent skip 절대 금지).
feedback_macro_timestamp_policy 정합 (각 지표에 source + as_of 메타 의무).
"""
from __future__ import annotations

import logging
import sys
import yfinance as yf
import requests
import re
from datetime import date, datetime, timezone, timedelta
from bs4 import BeautifulSoup

from api.collectors.fred_macro import get_fred_macro_block
from api.collectors.ecos_macro import get_ecos_macro_block, merge_ecos_into_fred
from api.config import MACRO_DGS10_DEFENSE_PCT
from api.utils.macro_provenance import copy_meta, derived_meta
from api.utils.macro_runtime import CollectionDeadline, bounded_sources, request_timeout, timed_source

logger = logging.getLogger(__name__)
_KST = timezone(timedelta(hours=9))

COMMODITY_SPECS = {
    "gold": ("GC=F", "금"),
    "silver": ("SI=F", "은"),
    "copper": ("HG=F", "구리"),
    "wti_oil": ("CL=F", "WTI 원유"),
    "brent": ("BZ=F", "브렌트유"),
    "natural_gas": ("NG=F", "천연가스"),
    "corn": ("ZC=F", "옥수수"),
    "wheat": ("ZW=F", "밀"),
    "soybean": ("ZS=F", "대두"),
    "coffee": ("KC=F", "커피"),
    "sugar": ("SB=F", "설탕"),
    "cotton": ("CT=F", "면화"),
}


def _now_kst_iso() -> str:
    return datetime.now(_KST).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def _source_day(value, *, as_of: str | None = None) -> str | None:
    """Daily observations retain their source calendar day, without timezone conversion."""
    if isinstance(value, (date, datetime)):
        value = value.isoformat()[:10]
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return None
    try:
        day = date.fromisoformat(value)
        today = date.fromisoformat((as_of or _now_kst_iso())[:10])
        return day.isoformat() if day <= today else None
    except ValueError:
        return None


def _quote_meta(source: str, source_date=None, *, successful=False) -> dict:
    """Keep legacy as_of as fetch time; source_as_of is the daily observation date.

    A successful value fetch does not prove that its observation date is known.
    Never substitute the collection clock for a missing/invalid source date.
    """
    fetched_at = _now_kst_iso()
    source_as_of = _source_day(source_date, as_of=fetched_at) if successful else None
    date_status = "ok" if source_as_of else "missing" if source_date is None else "invalid"
    return {
        "source": source,
        "as_of": fetched_at,
        "as_of_kind": "fetched_at",
        "source_as_of": source_as_of,
        "source_date_status": date_status,
        "fetched_at": fetched_at,
        "last_successful_at": fetched_at if successful else None,
        "stale": not successful or source_as_of is None,
        "reused": False,
    }


def _log_collector_fail(fn: str, ticker: str, err: Exception) -> None:
    """수집 실패 통합 로깅. feedback_data_collection_verification_mandatory 정합 — logged=True stderr."""
    logger.warning(f"[macro_data] {fn} fail ticker={ticker} err={type(err).__name__}: {str(err)[:120]}")
    sys.stderr.write(f"[macro_data] outcome=fail fn={fn} ticker={ticker} logged=True\n")


def _stage(label, fn, default):
    try:
        return timed_source(label, fn)
    except CollectionDeadline:
        return default


def get_macro_indicators() -> dict:
    """주요 매크로 지표 수집"""
    commodity_quotes = _stage("commodities", _get_commodity_bundle, {})
    result = {
        "usd_krw": _get_usd_krw(),
        "usd_jpy": _get_fx("JPY=X", "USD/JPY"),
        "eur_usd": _get_fx("EURUSD=X", "EUR/USD"),
        **commodity_quotes,
        "vix": _get_commodity("^VIX", "VIX 공포지수"),
        "us_10y": _get_commodity("^TNX", "미국 10년물"),
        "us_2y": _get_commodity("^IRX", "미국 2년물"),
        "sp500": _get_index_change_fred("SP500", "S&P500"),      # yfinance→FRED 공식 소스(야후 ToS 회색 제거, 2026-07-16). 지수 레벨=사실
        "nasdaq": _get_index_change_fred("NASDAQCOM", "나스닥"),   # 신선도 동일(둘 다 daily). S&P/DJIA 저작권=법률 큐
        "dji": _get_index_change_fred("DJIA", "다우"),
        "nikkei": _get_index_change("^N225", "닛케이"),
        "sse": _get_index_change("000001.SS", "상해종합"),
        "dax": _get_index_change("^GDAXI", "DAX"),
        "sox": _get_index_change("^SOX", "필라델피아 반도체"),
        "kospi": _get_index_change("^KS11", "코스피"),    # 30일 추세선용(값은 price_pulse 실시간 유지)
        "kosdaq": _get_index_change("^KQ11", "코스닥"),   # 30일 추세선용(값은 price_pulse 실시간 유지)
        # crypto(btc/eth/xrp/sol/doge) = 공개 blob 미포함. 업비트 Open API 약관 제5조(저작권)
        # "제공 데이터 무단 사용 금지" → 공개 재배포 저촉(2026-07-23 약관 원문 검증). 공개 보드는
        # Binance 직접 호출로 서빙(PublicMarketBoard src:binance). 내부 crypto 소비처는 자체 소스
        # (bybit/okx/coingecko) 사용. 업비트 수집 소비처 부재로 orphan → 제거.
    }

    fred = _stage("fred", get_fred_macro_block, {"available": False})
    ecos = _stage("ecos", get_ecos_macro_block, {"available": False})
    merge_ecos_into_fred(fred, ecos)
    # A missing CAPE still degrades source quality when no previous row exists.
    fred.setdefault("cape", {"source": "Shiller CAPE", "status": "fail", "stale": True})
    result["fred"] = fred
    result["ecos"] = ecos
    if fred.get("available") and fred.get("dgs10"):
        d = fred["dgs10"]
        v = float(d["value"])
        ch5 = d.get("change_5d_pp")
        prev = (v - float(ch5)) if ch5 is not None else None
        chg_pct = (
            round((float(ch5) / prev) * 100, 2)
            if prev is not None and prev > 0 and ch5 is not None
            else result["us_10y"].get("change_pct", 0)
        )
        result["us_10y"] = {
            "value": round(v, 3),
            "change_pct": chg_pct,
            "source": "fred",
            **copy_meta(d),
            "as_of": d.get("date"),
            "as_of_kind": "source_as_of",
        }
    # 🚨 us_2y = ^IRX(13주=3개월물) 오라벨 → FRED DGS2(진짜 2년물)로 정정 (us_10y 동일 패턴).
    #   이 정정이 _calc_yield_spread(us_10y−us_2y)를 bonds.spread_2y_10y 와 정합화(구 0.87 자기모순 제거).
    if fred.get("available") and fred.get("dgs2"):
        d2 = fred["dgs2"]
        v2 = float(d2["value"])
        ch5_2 = d2.get("change_5d_pp")
        prev2 = (v2 - float(ch5_2)) if ch5_2 is not None else None
        chg2 = (
            round((float(ch5_2) / prev2) * 100, 2)
            if prev2 is not None and prev2 > 0 and ch5_2 is not None
            else result["us_2y"].get("change_pct", 0)
        )
        result["us_2y"] = {
            "value": round(v2, 3),
            "change_pct": chg2,
            "source": "fred",
            **copy_meta(d2),
            "as_of": d2.get("date"),
            "as_of_kind": "source_as_of",
        }

    spread_10_2 = _calc_yield_spread(result)
    result["yield_spread"] = spread_10_2

    # Sprint 11 결함 4 후속 (2026-05-01): cross-asset 30일 rolling correlation.
    # 베테랑 due diligence: "Correlation 무시 = 사실상 단일 베팅". 자산 간 동기화
    # 정도 진단 — decoupled / normal / all_correlated. VAMS 한도 강제는 다음 단계.
    try:
        from api.quant.cross_asset_corr import compute_cross_asset_corr
        result["cross_asset_corr"] = _stage("cross_asset_corr", compute_cross_asset_corr, {"available": False})
    except Exception as e:  # noqa: BLE001
        result["cross_asset_corr"] = {"available": False, "error": str(e)[:100]}

    # Sprint 11 결함 6 후속 (2026-05-01): leading indicator 최상위 promote.
    # _classify_regime 은 macro.hy_spread / breakeven_inflation 직접 참조 — 최상위 평탄화.
    # fred 블록 내부 키와 형식 다르니 표준화 ({value, date, ...}).
    if fred.get("available"):
        hy = fred.get("hy_spread")
        if isinstance(hy, dict) and isinstance(hy.get("pct"), (int, float)):
            result["hy_spread"] = {
                "value": hy["pct"],
                "date": hy.get("date"),
                "change_5d_pp": hy.get("change_5d_pp"),
                "source": "fred",
                "series_id": "BAMLH0A0HYM2",
                **copy_meta(hy),
            }
        be = fred.get("breakeven_inflation_10y")
        if isinstance(be, dict) and isinstance(be.get("pct"), (int, float)):
            result["breakeven_inflation_10y"] = {
                "value": be["pct"],
                "date": be.get("date"),
                "change_5d_pp": be.get("change_5d_pp"),
                "source": "fred",
                "series_id": "T10YIE",
                **copy_meta(be),
            }
        fb = fred.get("fed_balance_sheet")
        if isinstance(fb, dict) and isinstance(fb.get("trillions_usd"), (int, float)):
            result["fed_balance_sheet"] = {
                "value": fb["trillions_usd"],
                "date": fb.get("date"),
                "change_4w_pct": fb.get("change_4w_pct"),
                "source": "fred",
                "series_id": "WALCL",
                "unit": "trillions_usd",
                **copy_meta(fb),
            }

    result["market_mood"] = _assess_market_mood(result, market="kr")
    result["macro_diagnosis"] = _build_diagnosis(result, market="kr")
    result["market_mood_us"] = _assess_market_mood(result, market="us")
    result["macro_diagnosis_us"] = _build_diagnosis(result, market="us")
    # Optional Naver work must not discard already collected core observations.
    # Leave time to serialize the result before the parent process hard deadline.
    micro = bounded_sources(
        {"micro_signals": lambda: timed_source("micro_signals", _get_micro_signals)},
        timeout=5, reserve=1,
    )
    result["micro_signals"] = micro.get("micro_signals", [])
    result["micro_signals_meta"] = {
        "source": "naver", "stale": "micro_signals" not in micro,
        "status": "returned" if "micro_signals" in micro else "deadline_or_error",
    }
    result["capital_flow"] = _compute_capital_flow(result)

    if "source" not in result.get("us_10y", {}):
        result["us_10y"]["source"] = "yfinance"

    return result


def _get_usd_krw() -> dict:
    # period=1mo: 30일 sparkline(공개 시세 보드 추세선용) + week_high/low 는 최근 5거래일 유지(의미 보존).
    meta = _quote_meta("yfinance")
    try:
        t = yf.Ticker("KRW=X")
        hist = t.history(period="1mo", timeout=request_timeout(10))
        series = hist["Close"].dropna()
        closes = [float(v) for v in series.tolist()]
        if closes:
            meta = _quote_meta("yfinance", series.index[-1], successful=True)
        if len(closes) >= 2:
            current = closes[-1]
            prev = closes[-2]
            change = round(current - prev, 2)
            pct = round((current - prev) / prev * 100, 2) if prev else 0
            recent5 = closes[-5:]
            week_high = round(max(recent5), 2)
            week_low = round(min(recent5), 2)
            sparkline = [round(c, 2) for c in closes][-30:]
            return {"value": round(current, 2), "change": change, "change_pct": pct, "week_high": week_high, "week_low": week_low, "sparkline": sparkline, **meta, "status": "ok"}
        elif len(closes) == 1:
            v = round(closes[0], 2)
            return {"value": v, "change": 0, "change_pct": 0, "week_high": v, "week_low": v, "sparkline": [v], **meta, "status": "ok"}
    except Exception as e:
        _log_collector_fail("_get_usd_krw", "KRW=X", e)
    return {"value": 0, "change": 0, "change_pct": 0, "week_high": 0, "week_low": 0, "sparkline": [], **meta, "status": "fail"}


def _get_fx(ticker: str, name: str) -> dict:
    meta = _quote_meta("yfinance")
    try:
        t = yf.Ticker(ticker)
        hist = t.history(period="5d", timeout=request_timeout(10))
        closes = hist["Close"].dropna()
        if len(closes) >= 2:
            current = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            pct = round((current - prev) / prev * 100, 2) if prev else 0
            meta = _quote_meta("yfinance", closes.index[-1], successful=True)
            return {"value": round(current, 4), "change_pct": pct, **meta, "status": "ok"}
    except Exception as e:
        _log_collector_fail("_get_fx", ticker, e)
    return {"value": 0, "change_pct": 0, **meta, "status": "fail"}


def _get_commodity(ticker: str, name: str) -> dict:
    """원자재/금리/변동성 시세 + 30일 sparkline(공개 시세 보드 추세선용). change_pct = 직전 종가 대비(기존 동일)."""
    meta = _quote_meta("yfinance")
    try:
        t = yf.Ticker(ticker)
        hist = t.history(period="1mo", timeout=request_timeout(10))
        closes = hist["Close"].dropna()
        if len(closes) >= 2:
            current = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            change_pct = round(((current - prev) / prev) * 100, 2) if prev else 0
            sparkline = [round(float(v), 2) for v in closes.tolist()][-30:]
            meta = _quote_meta("yfinance", closes.index[-1], successful=True)
            return {"value": round(current, 2), "change_pct": change_pct, "sparkline": sparkline, **meta, "status": "ok"}
        elif len(closes) == 1:
            v = round(float(closes.iloc[-1]), 2)
            meta = _quote_meta("yfinance", closes.index[-1], successful=True)
            return {"value": v, "change_pct": 0, "sparkline": [v], **meta, "status": "ok"}
    except Exception as e:
        _log_collector_fail("_get_commodity", ticker, e)
    return {"value": 0, "change_pct": 0, "sparkline": [], **meta, "status": "fail"}


def _round_market(value: float) -> float:
    return round(value, 4 if abs(value) < 10 else 2)


def _commodity_payload(hist, ticker: str, name: str) -> dict:
    """1년 일봉을 공개 차트 계약으로 변환한다."""
    closes = hist["Close"].dropna()
    meta = _quote_meta("yfinance", closes.index[-1] if len(closes) else None,
                       successful=bool(len(closes)))
    if len(closes) >= 2:
        current = float(closes.iloc[-1])
        prev = float(closes.iloc[-2])
        change_pct = round(((current - prev) / prev) * 100, 2) if prev else 0
        recent30 = closes.iloc[-30:]
        history_daily = [
            {
                "date": _source_day(idx),
                "close": _round_market(float(value)),
            }
            for idx, value in closes.iloc[-260:].items()
        ]
        return {
            "value": _round_market(current),
            "change_pct": change_pct,
            "sparkline": [_round_market(float(v)) for v in recent30.tolist()],
            "history_daily": history_daily,
            "high_30d": _round_market(float(recent30.max())),
            "low_30d": _round_market(float(recent30.min())),
            "high_52w": _round_market(float(closes.max())),
            "low_52w": _round_market(float(closes.min())),
            "observations": len(history_daily),
            "data_date": meta["source_as_of"],
            **meta,
            "status": "ok",
        }
    if len(closes) == 1:
        value = _round_market(float(closes.iloc[-1]))
        date = meta["source_as_of"]
        return {
            "value": value,
            "change_pct": 0,
            "sparkline": [value],
            "history_daily": [{"date": date, "close": value}],
            "high_30d": value,
            "low_30d": value,
            "high_52w": value,
            "low_52w": value,
            "observations": 1,
            "data_date": date,
            **meta,
            "status": "ok",
        }
    return {
        "value": 0,
        "change_pct": 0,
        "sparkline": [],
        "history_daily": [],
        "high_30d": 0,
        "low_30d": 0,
        "high_52w": 0,
        "low_52w": 0,
        "observations": 0,
        "data_date": None,
        **meta,
        "status": "fail",
    }


def _frame_for_ticker(raw, ticker: str):
    columns = getattr(raw, "columns", None)
    if columns is None or getattr(columns, "nlevels", 1) < 2:
        return raw
    level0 = set(columns.get_level_values(0))
    if ticker in level0:
        return raw[ticker]
    level1 = set(columns.get_level_values(1))
    if ticker in level1:
        return raw.xs(ticker, axis=1, level=1)
    return None


def _get_commodity_bundle() -> dict:
    """12개 원자재의 1년 일봉을 한 번에 수집하고 실패 종목만 개별 재시도한다."""
    out = {}
    tickers = [ticker for ticker, _name in COMMODITY_SPECS.values()]
    try:
        raw = yf.download(
            tickers=tickers,
            period="1y",
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
            timeout=request_timeout(10),
        )
        for key, (ticker, name) in COMMODITY_SPECS.items():
            frame = _frame_for_ticker(raw, ticker)
            if frame is not None and "Close" in frame:
                payload = _commodity_payload(frame, ticker, name)
                if payload.get("status") == "ok":
                    out[key] = payload
    except Exception as e:
        _log_collector_fail("_get_commodity_bundle", ",".join(tickers), e)

    for key, (ticker, name) in COMMODITY_SPECS.items():
        if key not in out:
            out[key] = _get_commodity_with_history(ticker, name)
    return out


def _get_commodity_with_history(ticker: str, name: str) -> dict:
    """배치 결손 종목의 1년 일봉 개별 재시도."""
    try:
        hist = yf.Ticker(ticker).history(period="1y", interval="1d", timeout=request_timeout(10))
        return _commodity_payload(hist, ticker, name)
    except Exception as e:
        _log_collector_fail("_get_commodity_with_history", ticker, e)
        return {
            "value": 0,
            "change_pct": 0,
            "sparkline": [],
            "history_daily": [],
            "high_30d": 0,
            "low_30d": 0,
            "high_52w": 0,
            "low_52w": 0,
            "observations": 0,
            "data_date": None,
            **_quote_meta("yfinance"),
            "status": "fail",
        }


def _get_index_change_fred(series_id: str, name: str) -> dict:
    """지수 시세 + 30일 sparkline — FRED(세인트루이스 연준) 일별 종가. yfinance 대체(공식 무료 소스, 야후 ToS 회색 제거, 2026-07-16).
    yfinance 도 daily(history 1mo) 였어 신선도 동일. 지수 레벨 = 사실. S&P/DJIA 저작권('Pre-Approval')은 소스 무관 = 법률 큐(권리감사 B1)."""
    meta = _quote_meta("fred")
    try:
        from api.config import FRED_API_KEY
        r = requests.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={"series_id": series_id, "api_key": FRED_API_KEY, "file_type": "json",
                    "sort_order": "desc", "limit": 40},
            timeout=request_timeout(15),
        )
        r.raise_for_status()
        obs = r.json().get("observations", []) or []
        observations = [o for o in obs if o.get("value") not in (".", "", None)][::-1]
        closes = [float(o["value"]) for o in observations]  # 오래된→최신
        if len(closes) >= 2:
            current, prev = closes[-1], closes[-2]
            change_pct = round(((current - prev) / prev) * 100, 2) if prev else 0
            sparkline = [round(c, 2) for c in closes][-30:]
            meta = _quote_meta("fred", observations[-1].get("date"), successful=True)
            return {"value": round(current, 2), "change_pct": change_pct, "sparkline": sparkline, **meta, "status": "ok"}
    except Exception as e:  # noqa: BLE001
        _log_collector_fail("_get_index_change_fred", series_id, e)
    return {"value": 0, "change_pct": 0, "sparkline": [], **meta, "status": "fail"}


def _get_index_change(ticker: str, name: str) -> dict:
    """지수 시세 + 30일 sparkline (공개 시세 보드 추세선용). change_pct = 직전 종가 대비(기존 동일).

    data_date = 실제 종가 봉 날짜(YYYYMMDD, 거래소 tz) — as_of(수집 시각)와 분리.
    프론트가 '언제 종가'인지 정직 라벨 가능(수집 시각을 데이터 날짜로 오인 방지, 2026-07-17).
    NaN 종가(yfinance 반환)는 dropna 로 선제거 = value/change_pct NaN 전파 차단.
    """
    meta = _quote_meta("yfinance")
    try:
        t = yf.Ticker(ticker)
        hist = t.history(period="1mo", timeout=request_timeout(10))
        closes = hist["Close"].dropna()
        if len(closes) >= 2:
            current = float(closes.iloc[-1])
            prev = float(closes.iloc[-2])
            change_pct = round(((current - prev) / prev) * 100, 2) if prev else 0
            sparkline = [round(float(v), 2) for v in closes.tolist()][-30:]
            meta = _quote_meta("yfinance", closes.index[-1], successful=True)
            data_date = meta["source_as_of"].replace("-", "") if meta["source_as_of"] else None
            return {"value": round(current, 2), "change_pct": change_pct, "sparkline": sparkline,
                    "data_date": data_date, **meta, "status": "ok"}
    except Exception as e:
        _log_collector_fail("_get_index_change", ticker, e)
    return {"value": 0, "change_pct": 0, "sparkline": [], "data_date": None, **meta, "status": "fail"}


# _get_upbit / _get_upbit_btc 제거(2026-07-23): 업비트 Open API 약관 제5조(저작권) — 제공 데이터
# 무단 사용/재배포 금지(현행 2023-12-15 약관 원문 검증). 이 함수 산출물은 공개 blob(macro_snapshot.json)
# 으로 재배포되어 저촉. in-repo 소비처는 macro 주입부(제거됨)뿐이었고 공개 보드/내부 crypto 모두
# 별도 소스(Binance / bybit·okx·coingecko)를 쓰므로 orphan. 필요 시 git history 참조.


def _calc_yield_spread(data: dict) -> dict:
    """10Y-2Y 금리 스프레드 (경기침체 선행지표)"""
    y10 = data.get("us_10y", {}).get("value", 0)
    y2 = data.get("us_2y", {}).get("value", 0)
    spread = round(y10 - y2, 3) if y10 and y2 else 0
    signal = "정상"
    if spread < 0:
        signal = "역전 (침체 경고)"
    elif spread < 0.3:
        signal = "축소 (경기둔화 신호)"
    failed = any(row.get("status") == "fail" or row.get("value") is None
                 for row in (data.get("us_10y", {}), data.get("us_2y", {})))
    return {"value": spread, "signal": signal,
            "status": "fail" if failed else "ok",
            **derived_meta(data.get("us_10y", {}), data.get("us_2y", {}))}


def rebuild_scoring_summaries(data, blocked):
    """Recompute stored aggregates on the admitted inputs without any provider call."""
    if "us_10y" in blocked or "us_2y" in blocked:
        data.pop("yield_spread", None)
    for name, market in (("market_mood", "kr"), ("market_mood_us", "us")):
        data[name] = _assess_market_mood(data, market=market)
    data["macro_diagnosis"] = _build_diagnosis(data, market="kr")
    data["macro_diagnosis_us"] = _build_diagnosis(data, market="us")
    data["capital_flow"] = _compute_capital_flow(data)


def _assess_market_mood(data: dict, market: str = "kr") -> dict:
    mood_score = 50

    vix = data.get("vix", {}).get("value", 0)
    if vix > 30:
        mood_score -= 20
    elif vix > 25:
        mood_score -= 10
    elif 0 < vix < 15:
        mood_score += 10
    elif 0 < vix < 20:
        mood_score += 5

    if market == "us":
        usd_jpy_chg = data.get("usd_jpy", {}).get("change_pct", 0)
        if usd_jpy_chg > 0.7:
            mood_score -= 6
        elif usd_jpy_chg < -0.7:
            mood_score += 6
    else:
        usd_change = data.get("usd_krw", {}).get("change", 0)
        if usd_change > 10:
            mood_score -= 10
        elif usd_change < -10:
            mood_score += 10

    sp500_chg = data.get("sp500", {}).get("change_pct", 0)
    if sp500_chg > 1:
        mood_score += 10
    elif sp500_chg < -1:
        mood_score -= 10

    us10y = data.get("us_10y", {}).get("change_pct", 0)
    if us10y > 3:
        mood_score -= 5
    elif us10y < -3:
        mood_score += 5

    spread = data.get("yield_spread", {}).get("value", 0.5)
    if spread < 0:
        mood_score -= 10
    elif spread < 0.3:
        mood_score -= 5

    copper_chg = data.get("copper", {}).get("change_pct", 0)
    if copper_chg > 2:
        mood_score += 5
    elif copper_chg < -2:
        mood_score -= 5

    # FRED/ECOS 매크로 팩터
    fred = data.get("fred") or {}
    ecos = data.get("ecos") or {}

    rec_prob = (fred.get("us_recession_smoothed_prob") or {}).get("pct")
    if rec_prob is not None:
        if float(rec_prob) >= 35:
            mood_score -= 15
        elif float(rec_prob) >= 18:
            mood_score -= 7

    m2_yoy = (fred.get("m2") or {}).get("yoy_pct")
    if m2_yoy is not None:
        if float(m2_yoy) > 8:
            mood_score += 5
        elif float(m2_yoy) < -2:
            mood_score -= 8

    cpi_yoy = (fred.get("core_cpi") or {}).get("yoy_pct")
    if cpi_yoy is not None:
        if float(cpi_yoy) >= 4.5:
            mood_score -= 5
        elif float(cpi_yoy) <= 1.5:
            mood_score += 5

    if market == "kr":
        kr_rate = (ecos.get("korea_policy_rate") or {}).get("value")
        if kr_rate is not None:
            if float(kr_rate) >= 4.0:
                mood_score -= 5
            elif float(kr_rate) <= 1.5:
                mood_score += 5

    mood_score = max(0, min(100, mood_score))

    if mood_score >= 70:
        label = "강세"
    elif mood_score >= 55:
        label = "낙관"
    elif mood_score >= 45:
        label = "중립"
    elif mood_score >= 30:
        label = "비관"
    else:
        label = "공포"

    return {"score": mood_score, "label": label}


def _build_diagnosis(data: dict, market: str = "kr") -> list:
    """현재 매크로 상황을 한줄씩 요약하는 진단 리스트"""
    diags = []

    vix = data.get("vix", {}).get("value", 0)
    if vix > 30:
        diags.append({"type": "risk", "text": f"VIX {vix} — 시장 공포 극심, 현금 비중 확대 권고"})
    elif vix > 25:
        diags.append({"type": "warning", "text": f"VIX {vix} — 변동성 높음, 보수적 접근"})
    elif 0 < vix < 15:
        diags.append({"type": "positive", "text": f"VIX {vix} — 시장 안정, 위험자산 우호적"})

    if market == "us":
        uj = data.get("usd_jpy", {})
        uj_val = uj.get("value", 0)
        if uj_val >= 155:
            diags.append({"type": "warning", "text": f"USD/JPY {uj_val} — 달러 강세·엔 약세, 글로벌 자금 변동성 확대"})
        elif uj_val <= 140 and uj_val > 0:
            diags.append({"type": "positive", "text": f"USD/JPY {uj_val} — 달러 부담 완화, 위험자산 선호 우호"})
    else:
        usd = data.get("usd_krw", {})
        # 2026-07-08 레짐 재캘리(PM 승인) — 옛 1400/1250 은 원화 ~1500대 레짐에서 경고
        # 상시발화 + 긍정 사멸. 현 레짐 기준 밴드로 상향(경고>1550 / 긍정<1450). RULE 7 1회.
        if usd.get("value", 0) > 1550:
            diags.append({"type": "warning", "text": f"원달러 {usd['value']}원 — 원화약세, 수출주 주목"})
        elif 0 < usd.get("value", 0) < 1450:
            diags.append({"type": "positive", "text": f"원달러 {usd['value']}원 — 원화강세, 내수/수입주 유리"})

    spread = data.get("yield_spread", {})
    if spread.get("value", 0.5) < 0:
        diags.append({"type": "risk", "text": f"장단기 금리 역전({spread['value']}%p) — 경기침체 선행 신호"})

    oil = data.get("wti_oil", {})
    if oil.get("change_pct", 0) > 3:
        diags.append({"type": "warning", "text": f"유가 급등 {oil['change_pct']}% — 인플레이션 압력 증가"})
    elif oil.get("change_pct", 0) < -3:
        diags.append({"type": "positive", "text": f"유가 급락 {oil['change_pct']}% — 원가 하락 수혜"})

    sp = data.get("sp500", {})
    nq = data.get("nasdaq", {})
    if sp.get("change_pct", 0) > 1.5 or nq.get("change_pct", 0) > 1.5:
        diags.append({"type": "positive", "text": f"미국증시 강세 (S&P {sp.get('change_pct', 0):+.1f}%, 나스닥 {nq.get('change_pct', 0):+.1f}%) — 글로벌 위험선호"})
    elif sp.get("change_pct", 0) < -1.5 or nq.get("change_pct", 0) < -1.5:
        diags.append({"type": "risk", "text": f"미국증시 급락 (S&P {sp.get('change_pct', 0):+.1f}%, 나스닥 {nq.get('change_pct', 0):+.1f}%) — 글로벌 위험회피"})

    gold = data.get("gold", {})
    if gold.get("change_pct", 0) > 2:
        diags.append({"type": "warning", "text": f"금 가격 급등 {gold['change_pct']}% — 안전자산 선호 증가"})

    fred = data.get("fred") or {}
    dgs = fred.get("dgs10") or {}
    if dgs.get("value") is not None:
        dv = float(dgs["value"])
        if dv >= MACRO_DGS10_DEFENSE_PCT:
            diags.append({
                "type": "risk",
                "text": (
                    f"FRED DGS10 {dv:.2f}% (≥{MACRO_DGS10_DEFENSE_PCT}%) — "
                    "고금리·할인율 압력, 현금 비중 확대·신규 매수 보수"
                ),
            })
        elif dgs.get("change_5d_pp") is not None and float(dgs["change_5d_pp"]) >= 0.12:
            diags.append({
                "type": "warning",
                "text": f"FRED DGS10 5영업일 +{float(dgs['change_5d_pp']):.2f}%p 급등 — 채권 금리 모멘텀 주의",
            })

    cpi = fred.get("core_cpi") or {}
    if cpi.get("yoy_pct") is not None:
        y = float(cpi["yoy_pct"])
        if y >= 3.5:
            diags.append({
                "type": "warning",
                "text": f"근원 CPI YoY {y:+.1f}% — 물가 끈기, 금리 인하 속도 제약 가능",
            })
        elif y <= 1.5:
            diags.append({
                "type": "positive",
                "text": f"근원 CPI YoY {y:+.1f}% — 물가 완화 국면 신호",
            })

    m2 = fred.get("m2") or {}
    if m2.get("yoy_pct") is not None:
        my = float(m2["yoy_pct"])
        if my < 0:
            diags.append({
                "type": "warning",
                "text": f"M2 YoY {my:+.1f}% — 유동성 축소 추세, 수익률 기대 하향·방어 우선",
            })

    vix_f = fred.get("vix_close") or {}
    if vix_f.get("change_5d") is not None and float(vix_f["change_5d"]) >= 5:
        diags.append({
            "type": "warning",
            "text": (
                f"FRED VIXCLS 5영업일 +{float(vix_f['change_5d']):.1f}pt — "
                "변동성 급팽창(공포), 체결·레버리지 점검"
            ),
        })

    if market == "kr":
        kr10 = fred.get("korea_gov_10y") or {}
        if kr10.get("yoy_pp") is not None and float(kr10["yoy_pp"]) >= 0.5:
            diags.append({
                "type": "warning",
                "text": (
                    f"한국 10Y(OECD) 전년 대비(근사) +{float(kr10['yoy_pp']):.2f}%p — "
                    "국내 금리·채권 수급 압력, 방어·듀레이션 주의"
                ),
            })

        if dgs.get("value") is not None and kr10.get("value") is not None:
            gap = round(float(kr10["value"]) - float(dgs["value"]), 2)
            if abs(gap) >= 0.75:
                t = "warning" if gap < -1.25 else "positive" if gap > 1.25 else "neutral"
                diags.append({
                    "type": t,
                    "text": (
                        f"한국10Y−미10Y = {gap:+.2f}%p — "
                        f"{'미국 금리 우위·외화 유출 압력' if gap < -1.25 else '국내 금리 프리미엄' if gap > 1.25 else '금리차 중간대'}"
                    ),
                })

    rp = fred.get("us_recession_smoothed_prob") or {}
    if rp.get("pct") is not None:
        p = float(rp["pct"])
        if p >= 35:
            diags.append({
                "type": "risk",
                "text": f"미국 리세션 스무딩 확률 {p:.1f}% — 생존·현금 비중·저베타 우선",
            })
        elif p >= 18:
            diags.append({
                "type": "warning",
                "text": f"미국 리세션 스무딩 확률 {p:.1f}% — 경기 하방 시나리오 염두",
            })

    if not diags:
        diags.append({"type": "neutral", "text": "특이 매크로 이벤트 없음 — 개별 종목 중심 접근"})

    return diags


def _compute_capital_flow(data: dict) -> dict:
    """3-섹터(원자재/채권·달러/주식) 자금 흐름 방향 추정
    ECOS 기준금리·국고채, FRED M2·CPI를 가중 반영."""

    def _avg(keys):
        vals = [data.get(k, {}).get("change_pct", 0) for k in keys]
        # NaN(v != v) 도 제외 — yfinance 가 NaN close 반환 시 change_pct=NaN 전파.
        # None 만 거르면 NaN 이 sum 으로 새어들어가 _to_score round(NaN) ValueError 유발.
        valid = [v for v in vals if v is not None and v == v]
        return round(sum(valid) / len(valid), 3) if valid else 0

    def _dominant(keys):
        # .get(k,{}).get("change_pct",0) 의 default 0 은 키 부재 시만 적용 —
        # 값이 명시적 None 이면 None 그대로 반환 → abs(None) TypeError.
        # (_avg 가 None 을 거르는 것과 동형: None 발생은 실재.) None/NaN → 0 정규화.
        def _abs(k):
            v = data.get(k, {}).get("change_pct", 0)
            if v is None or v != v:  # None 또는 NaN
                return 0
            return abs(v)

        best_k, best_v = keys[0], _abs(keys[0])
        for k in keys[1:]:
            v = _abs(k)
            if v > best_v:
                best_k, best_v = k, v
        return best_k

    comm_keys = ["gold", "silver", "copper", "wti_oil"]
    bond_keys = ["us_10y", "us_2y"]
    eq_keys = ["sp500", "nasdaq"]

    comm_chg = _avg(comm_keys)
    bond_chg = _avg(bond_keys)
    eq_chg = _avg(eq_keys)

    def _to_score(chg):
        # belt-and-suspenders: chg 가 NaN 이면 round(NaN) ValueError → 중립 50 폴백.
        if chg is None or chg != chg:
            return 50
        return max(0, min(100, round(50 + chg * 8)))

    comm_score = _to_score(comm_chg)
    bond_score = _to_score(bond_chg)
    eq_score = _to_score(eq_chg)

    # --- ECOS/FRED 보정 ---
    ecos = data.get("ecos") or {}
    fred = data.get("fred") or {}
    ecos_note = []

    kr_rate = ecos.get("korea_policy_rate") or {}
    kr_rate_val = kr_rate.get("value")
    kr10 = (ecos.get("korea_gov_10y") or fred.get("korea_gov_10y") or {})
    kr10_yoy = kr10.get("yoy_pp")

    if kr10_yoy is not None and float(kr10_yoy) == float(kr10_yoy):
        # 한국 10Y 금리 YoY 상승 → 채권 수익률 매력 ↑ → bond_score 가산
        # NaN(x != x) 제외 — round(float(NaN)) 도 동일 ValueError 클래스.
        adj = max(-8, min(8, round(float(kr10_yoy) * 4)))
        bond_score = max(0, min(100, bond_score + adj))
        ecos_note.append(f"KR10Y_yoy={kr10_yoy:+.2f}pp→bond{adj:+d}")

    if kr_rate_val is not None:
        if float(kr_rate_val) >= 3.5:
            bond_score = min(100, bond_score + 5)
            eq_score = max(0, eq_score - 3)
            ecos_note.append(f"기준금리{kr_rate_val}%≥3.5→bond+5,eq-3")
        elif float(kr_rate_val) <= 2.0:
            eq_score = min(100, eq_score + 5)
            bond_score = max(0, bond_score - 3)
            ecos_note.append(f"기준금리{kr_rate_val}%≤2.0→eq+5,bond-3")

    m2 = fred.get("m2") or {}
    m2_yoy = m2.get("yoy_pct")
    if m2_yoy is not None:
        # M2 YoY 양수(유동성 확대) → 주식·원자재 유리
        if float(m2_yoy) > 5:
            eq_score = min(100, eq_score + 4)
            comm_score = min(100, comm_score + 3)
            ecos_note.append(f"M2_yoy={m2_yoy}%>5→eq+4,comm+3")
        elif float(m2_yoy) < -2:
            eq_score = max(0, eq_score - 4)
            bond_score = min(100, bond_score + 3)
            ecos_note.append(f"M2_yoy={m2_yoy}%<-2→eq-4,bond+3")

    cpi = fred.get("core_cpi") or {}
    cpi_yoy = cpi.get("yoy_pct")
    if cpi_yoy is not None:
        # CPI 높으면 원자재·금 선호, 주식 할인율 부담
        if float(cpi_yoy) >= 4.0:
            comm_score = min(100, comm_score + 4)
            eq_score = max(0, eq_score - 3)
            ecos_note.append(f"CPI_yoy={cpi_yoy}%≥4→comm+4,eq-3")
        elif float(cpi_yoy) <= 1.5:
            eq_score = min(100, eq_score + 3)
            ecos_note.append(f"CPI_yoy={cpi_yoy}%≤1.5→eq+3")

    sectors = [
        ("commodities", comm_chg, comm_score),
        ("bonds", bond_chg, bond_score),
        ("equities", eq_chg, eq_score),
    ]
    sectors_sorted = sorted(sectors, key=lambda x: x[2], reverse=True)
    strongest = sectors_sorted[0][0]
    weakest = sectors_sorted[-1][0]

    flow_dir = f"{weakest}_to_{strongest}"

    mood = data.get("market_mood", {}).get("score", 50)
    if strongest == "commodities" and mood < 45:
        interp = "안전자산(원자재) 쏠림 — 주식 신규 진입 자제"
    elif strongest == "bonds" and mood < 45:
        interp = "채권·달러 선호 — 위험자산 회피 국면"
    elif strongest == "equities" and mood >= 55:
        interp = "위험자산 선호 — 주식 적극 검토 구간"
    elif strongest == "equities" and mood < 45:
        interp = "주식 반등 시도 중이나 매크로 불안 지속"
    elif strongest == "commodities" and mood >= 55:
        interp = "인플레이션 수혜 자산 강세 — 원자재·자원주 주목"
    else:
        interp = "3-섹터 균형 — 특정 방향 쏠림 미약"

    usd_chg = data.get("usd_krw", {}).get("change_pct", 0)

    return {
        "commodities": {
            "score": comm_score,
            "change_pct": comm_chg,
            "dominant": _dominant(comm_keys),
        },
        "bonds": {
            "score": bond_score,
            "change_pct": bond_chg,
            "dominant": _dominant(bond_keys),
            "usd_change_pct": round(usd_chg, 3) if usd_chg else 0,
            "kr_policy_rate": kr_rate_val,
            "kr_10y": kr10.get("value"),
        },
        "equities": {
            "score": eq_score,
            "change_pct": eq_chg,
            "dominant": _dominant(eq_keys),
        },
        "flow_direction": flow_dir,
        "interpretation": interp,
        "ecos_adjustments": ecos_note or None,
    }


def _get_micro_signals() -> list:
    """미시 지표: 네이버 금융에서 업종/투자자 동향 스크래핑"""
    signals = []
    try:
        url = "https://finance.naver.com/sise/sise_group.naver?type=upjong"
        headers = {"User-Agent": "Mozilla/5.0"}
        resp = requests.get(url, headers=headers, timeout=request_timeout(5))
        resp.encoding = "euc-kr"
        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select("table.type_1 tr")
        sectors = []
        for row in rows:
            cols = row.select("td")
            if len(cols) >= 4:
                name_tag = cols[0].select_one("a")
                if not name_tag:
                    continue
                name = name_tag.text.strip()
                try:
                    change_text = cols[1].text.strip().replace(",", "").replace("%", "")
                    change = float(change_text)
                except (ValueError, IndexError):
                    continue
                sectors.append({"name": name, "change_pct": change})

        if sectors:
            sectors.sort(key=lambda x: x["change_pct"], reverse=True)
            top3 = sectors[:3]
            bottom3 = sectors[-3:]
            signals.append({"type": "hot_sector", "label": "상승 업종 TOP3", "data": top3})
            signals.append({"type": "cold_sector", "label": "하락 업종 TOP3", "data": bottom3})
    except Exception as error:
        # The bounded stage records failure without exposing request URLs/keys.
        sys.stderr.write(f"[macro_data] source=micro_signals outcome={type(error).__name__}\n")
        raise

    return signals
