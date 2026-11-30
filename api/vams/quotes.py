"""Regular-session quote evidence for simulated equity marks and fills."""
import math
import re
from datetime import date, datetime, time, timedelta
from functools import lru_cache

from api.builders.briefing_timeline import CALENDAR_FROM, CALENDAR_TO, HOLIDAYS, US_TZ, trading_day
from api.utils.kr_pulse_quote import DATA, KST, _session_bounds, aware_time, read_listings

# One minute of source granularity plus one minute of processing tolerance.
MAX_FILL_AGE = timedelta(minutes=2)


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


@lru_cache(maxsize=1)
def _listings():
    return read_listings()


def symbol_for(ticker, currency):
    if not isinstance(ticker, str):
        return None
    if currency == "KRW":
        code = ticker.zfill(6)
        market = (_listings().get(code) or {}).get("market")
        return f"{code}.{market}" if market in ("KS", "KQ") else None
    if currency == "USD" and re.fullmatch(r"[A-Z][A-Z0-9]*(?:[.-][A-Z0-9]+)?", ticker):
        return ticker.replace(".", "-")
    return None


def _bounds(day, currency):
    if currency == "KRW":
        # The verified KRX holiday table corrects conflicting legacy CSV dates.
        if CALENDAR_FROM <= day <= CALENDAR_TO:
            if day.weekday() >= 5 or day.isoformat() in HOLIDAYS:
                return None
            opening, closing = (time(10), time(16, 30)) if day == date(2026, 11, 19) else (time(9), time(15, 30))
            return datetime.combine(day, opening, KST), datetime.combine(day, closing, KST)
        return _session_bounds(day)
    session = trading_day(day, "US")
    if session.get("status") != "open":
        return None
    midnight = datetime.combine(day, time(), US_TZ)
    return (midnight + timedelta(minutes=session["open_minute"]),
            midnight + timedelta(minutes=session["close_minute"]))


def latest_session(now, currency):
    tz = US_TZ if currency == "USD" else KST
    local = now.astimezone(tz)
    if currency == "USD" and trading_day(local.date(), "US").get("status") == "unknown":
        return None
    if currency == "KRW" and not (DATA / "calendar" / f"kr_holidays_{local.year}.csv").is_file():
        return None
    for offset in range(11):
        bounds = _bounds(local.date() - timedelta(days=offset), currency)
        if bounds and now >= bounds[0]:
            return bounds
    return None


def assess_quote(ticker, currency, quote, now):
    """Return eligibility to mark, eligibility to fill, and an auditable reason."""
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return False, False, "invalid_clock"
    if not isinstance(quote, dict) or not positive(quote.get("price")):
        return False, False, "missing_verified_price"
    symbol = symbol_for(ticker, currency)
    if not symbol or quote.get("symbol") != symbol or quote.get("currency") != currency:
        return False, False, "symbol_or_currency_mismatch"
    if quote.get("source") not in (("kis", "yahoo") if currency == "KRW" else ("yahoo",)):
        return False, False, "unknown_price_source"
    stamp = aware_time(quote.get("observed_at"))
    if not stamp or stamp > now:
        return False, False, "invalid_observation_time"
    bounds = latest_session(now, currency)
    if not bounds:
        return False, False, "session_unknown"
    opening, close = bounds
    if not opening <= stamp < close + timedelta(minutes=1):
        return False, False, "outside_latest_regular_session"
    if not opening <= now < close:
        return True, False, "market_closed"
    if now - stamp > MAX_FILL_AGE:
        return True, False, "stale_for_execution"
    return True, True, "regular_session_quote"


def yahoo_quote(symbol, currency):
    """Read price and observation time from the same Yahoo regular-market record."""
    from api.collectors.yfinance_safe import yf_ticker
    meta = yf_ticker(symbol).get_history_metadata()
    if not isinstance(meta, dict) or meta.get("symbol") != symbol or meta.get("currency") != currency:
        return None
    if currency == "KRW":
        exchange = {"KS": "KSC", "KQ": "KOE"}.get(symbol.rsplit(".", 1)[-1])
        if not exchange or meta.get("exchangeName") != exchange or meta.get("exchangeTimezoneName") != "Asia/Seoul":
            return None
    elif (meta.get("exchangeName") not in {"NYQ", "NMS", "NGM", "NCM", "ASE", "PCX", "BTS"}
          or meta.get("exchangeTimezoneName") != "America/New_York"):
        return None
    timestamp = meta.get("regularMarketTime")
    if positive(timestamp):
        timestamp = datetime.fromtimestamp(timestamp, tz=KST)
    price = meta.get("regularMarketPrice")
    if not positive(price) or not isinstance(timestamp, datetime) or timestamp.utcoffset() is None:
        return None
    return {"source": "yahoo", "symbol": symbol, "currency": currency,
            "price": float(price), "observed_at": timestamp.isoformat()}


def valuation_fx(portfolio, now):
    """Reject absent, undated or stale FX; never reprice a US stock at a default."""
    macro = portfolio.get("macro")
    row = macro.get("usd_krw") if isinstance(macro, dict) else None
    if (not isinstance(row, dict) or not positive(row.get("value")) or row.get("source") != "yfinance"
            or row.get("stale") or row.get("status", "ok") != "ok"):
        return None
    try:
        value_day = date.fromisoformat(row["source_as_of"])
    except (KeyError, TypeError, ValueError):
        return None
    # Weekend close can still mark USD holdings. FX markets normally close Friday
    # and run through weekdays; skip only the weekend when bounding age.
    today = now.astimezone(KST).date()
    previous = today - timedelta(days=1)
    while previous.weekday() >= 5:
        previous -= timedelta(days=1)
    return float(row["value"]) if previous <= value_day <= today else None
