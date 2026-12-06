"""Market-clock and source provenance at the real simulated-equity entry points."""
import ast
from pathlib import Path
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from api.vams import engine, quotes


def ts(value):
    return datetime.fromisoformat(value)


def test_analysis_consumer_cannot_issue_on_cache_miss(monkeypatch):
    from api import main
    from api.trading import kis_broker

    seen = []

    class EmptyCache:
        is_configured = True

        def __init__(self, *, cache_only):
            seen.append(cache_only)

        def authenticate(self):
            raise RuntimeError("No reusable token")

    monkeypatch.delenv("KIS_CACHE_ONLY", raising=False)
    monkeypatch.setattr(main, "_KIS_BROKER_SINGLETON", None)
    monkeypatch.setattr(main, "KIS_ENABLED", True)
    monkeypatch.setattr(main, "KIS_IS_REAL", True)
    monkeypatch.setattr(kis_broker, "KISBroker", EmptyCache)
    assert main._get_kis_broker() is None
    assert seen == [True]


def quote(price=10000, at="2026-11-30T10:00:00+09:00", symbol="005930.KS"):
    is_kr = symbol.endswith((".KS", ".KQ"))
    return {"price": price, "symbol": symbol, "currency": "KRW" if is_kr else "USD",
            "source": "kis" if is_kr else "yahoo", "observed_at": at}


@pytest.mark.parametrize("observation,current,mark,fill", [
    ("2026-11-30T10:00:00+09:00", "2026-11-30T10:02:00+09:00", True, True),
    ("2026-11-30T10:00:00+09:00", "2026-11-30T10:02:01+09:00", True, False),
    ("2026-11-30T10:00:00+09:00", "2026-11-30T10:29:00+09:00", True, False),
    ("2026-11-27T15:30:00+09:00", "2026-11-28T11:00:00+09:00", True, False),
    ("2026-11-27T15:30:00+09:00", "2026-11-30T08:59:59+09:00", True, False),
    ("2026-11-27T15:30:00+09:00", "2026-11-30T09:00:00+09:00", False, False),
    ("2026-11-30T15:30:00+09:00", "2026-11-30T15:30:00+09:00", True, False),
    ("2026-09-24T09:30:00+09:00", "2026-09-24T09:30:30+09:00", False, False),
    ("2026-11-19T09:59:00+09:00", "2026-11-19T10:00:05+09:00", False, False),
    ("2026-11-19T10:00:00+09:00", "2026-11-19T10:00:05+09:00", True, True),
    ("2026-01-02T09:00:00+09:00", "2026-01-02T09:00:30+09:00", False, False),
    ("2026-01-02T10:00:00+09:00", "2026-01-02T10:00:30+09:00", True, True),
    ("2027-01-04T10:00:00+09:00", "2027-01-04T10:00:30+09:00", False, False),
])
def test_kr_regular_session(observation, current, mark, fill):
    assert quotes.assess_quote("005930", "KRW", quote(at=observation), ts(current))[:2] == (mark, fill)


@pytest.mark.parametrize("observation,current,mark,fill", [
    ("2026-07-08T13:31:00+00:00", "2026-07-08T13:32:00+00:00", True, True),
    ("2026-11-30T13:31:00+00:00", "2026-11-30T13:32:00+00:00", False, False),
    ("2026-11-30T14:31:00+00:00", "2026-11-30T14:32:00+00:00", True, True),
    ("2026-11-30T18:31:00+00:00", "2026-12-01T03:32:00+09:00", True, True),
    ("2026-11-27T12:59:00-05:00", "2026-11-27T12:59:30-05:00", True, True),
    ("2026-11-27T13:00:00-05:00", "2026-11-27T13:00:30-05:00", True, False),
    ("2026-11-27T15:05:00-05:00", "2026-11-27T15:05:00-05:00", False, False),
    ("2026-11-26T10:00:00-05:00", "2026-11-26T10:00:30-05:00", False, False),
    ("2027-01-04T12:00:00-05:00", "2027-01-04T12:00:30-05:00", True, True),
    ("2027-11-26T13:00:00-05:00", "2027-11-26T13:00:20-05:00", True, False),
    ("2027-12-31T15:30:00-05:00", "2027-12-31T15:30:10-05:00", True, True),
    ("2028-01-03T12:00:00-05:00", "2028-01-03T12:00:30-05:00", False, False),
])
def test_us_dst_holiday_and_half_days(observation, current, mark, fill):
    q = quote(at=observation, symbol="MSFT")
    assert quotes.assess_quote("MSFT", "USD", q, ts(current))[:2] == (mark, fill)


@pytest.mark.parametrize("invalid", [
    0, 12345, {}, quote(0), quote(float("nan")), quote(float("inf")),
    {**quote(), "source": "analysis"}, {**quote(), "currency": "USD"},
    quote(symbol="005930.KQ"), quote(at="2026-11-30"), quote(at="2026-11-30T10:01:00+09:00"),
])
def test_reject_unverified_prices(invalid):
    assert quotes.assess_quote("005930", "KRW", invalid, ts("2026-11-30T10:00:00+09:00"))[:2] == (False, False)


def test_same_record_bound_source_lookup(monkeypatch):
    from api import main
    from api.collectors import yfinance_safe

    now = ts("2026-11-30T10:01:00+09:00")
    monkeypatch.setattr(main, "now_kst", lambda: now)
    data = {"ticker": "005930", "currency": "KRW", "price": 999}
    pf = {"recommendations": [data], "vams": {"holdings": [dict(data)]}}
    calls = []
    def minute(ticker, **kwargs):
        calls.append((ticker, kwargs["time_from"]))
        return [{"stck_bsop_date": "20261130", "stck_cntg_hour": "100000", "stck_prpr": "10000", "cntg_vol": "4"},
                {"stck_bsop_date": "20261130", "stck_cntg_hour": "100100", "stck_prpr": "11000", "cntg_vol": "0"}]
    meta = {"exchangeName": "KSC", "exchangeTimezoneName": "Asia/Seoul", "currency": "KRW", "symbol": "005930.KS",
            "regularMarketPrice": 10100, "regularMarketTime": int(now.timestamp())}
    monkeypatch.setattr(yfinance_safe, "yf_ticker", lambda symbol: SimpleNamespace(get_history_metadata=lambda: meta))
    broker = SimpleNamespace(_cache_only=True, is_paper=False, get_minute_chart=minute)
    assert main.build_price_map(pf, broker) == {"005930": quote()}
    assert calls == [("005930", "100100")]
    broker._cache_only = False
    assert main.build_price_map(pf, broker)["005930"]["source"] == "yahoo"
    assert len(calls) == 1
    meta["exchangeName"] = "KOE"
    assert main.build_price_map(pf, broker) == {}
    meta.update(exchangeName="KSC", regularMarketTime=None)
    assert main.build_price_map(pf, broker) == {}


def test_full_cycle_reuses_existing_kis_broker_before_yahoo(monkeypatch):
    """Run the actual quote assignment immediately preceding the full VAMS cycle."""
    from api import main

    tree = ast.parse(Path(main.__file__).read_text(encoding="utf-8"))
    blocks = [node for node in ast.walk(tree) if isinstance(node, ast.With)
              and any(isinstance(item.context_expr, ast.Call) and item.context_expr.args
                      and isinstance(item.context_expr.args[0], ast.Constant)
                      and item.context_expr.args[0].value == "vams_cycle" for item in node.items)]
    assert len(blocks) == 1
    lookup, cycle = blocks[0].body
    assert isinstance(cycle.value.func, ast.Name) and cycle.value.func.id == "run_vams_cycle"
    assert isinstance(cycle.value.args[2], ast.Name) and cycle.value.args[2].id == "price_map"
    code = compile(ast.Module(body=[lookup], type_ignores=[]), main.__file__, "exec")

    now = ts("2026-11-30T10:01:00+09:00")
    monkeypatch.setattr(main, "now_kst", lambda: now)
    calls = []
    provider_rows = [{"stck_bsop_date": "20261130", "stck_cntg_hour": "100000",
                      "stck_prpr": "10000", "cntg_vol": "1"}]
    def minute(ticker, **_):
        calls.append(("kis", ticker))
        return provider_rows
    def yahoo(symbol, currency):
        calls.append(("yahoo", symbol))
        return {**quote(10100), "source": "yahoo"}

    monkeypatch.setattr(quotes, "yahoo_quote", yahoo)
    pf = {"recommendations": [{"ticker": "005930", "currency": "KRW"}]}
    broker = SimpleNamespace(_cache_only=True, is_paper=False, get_minute_chart=minute)
    scope = {"portfolio": pf, "kis": broker, "build_price_map": main.build_price_map}
    exec(code, scope)
    assert calls == [("kis", "005930")]
    assert scope["price_map"]["005930"] == quote()
    provider_rows.clear()
    calls.clear()
    exec(code, scope)
    assert calls == [("kis", "005930"), ("yahoo", "005930.KS")]
    assert scope["price_map"]["005930"]["price"] == 10100

    for broker in [None, SimpleNamespace(_cache_only=False, is_paper=False),
                   SimpleNamespace(_cache_only=True, is_paper=True)]:
        calls.clear()
        scope["kis"] = broker
        exec(code, scope)
        assert calls == [("yahoo", "005930.KS")]


def test_us_mark_uses_verified_fx_once_and_preserves_prior(monkeypatch):
    now = ts("2026-11-30T15:01:00-05:00")
    monkeypatch.setattr(engine, "now_kst", lambda: now)
    holding = {"ticker": "MSFT", "currency": "USD", "current_price": 120000, "buy_price": 120000}
    fx = {"value": 1300, "source": "yfinance", "source_as_of": "2026-11-30"}
    pf = {"vams": {"holdings": [holding]}, "macro": {"usd_krw": fx}}
    q = quote(100, now.isoformat(), "MSFT")
    engine.update_holdings_price(pf, {"MSFT": q})
    assert holding["current_price"] == 130000
    assert (holding["mark_evidence"]["price"], holding["mark_evidence"]["fx_rate"]) == (100, 1300)
    before = deepcopy(holding)
    for wrong in (quote(99, (now - timedelta(minutes=1)).isoformat(), "MSFT"), {**q, "price": 111}, 0):
        engine.update_holdings_price(pf, {"MSFT": wrong})
        assert holding == before
    fx["source_as_of"] = "2026-11-20"
    engine.update_holdings_price(pf, {"MSFT": q})
    assert pf["vams"]["quote_status"]["MSFT"] == "missing_verified_fx" and holding == before


def test_real_cycle_waits_for_fresh_decision_and_regular_print(monkeypatch, tmp_path):
    from api.collectors import dividend_kr, dividend_us
    from api.vams import currency_migration, holding_metadata_backfill, fx_hedge_regime, validation

    for key, value in {"VERITY_MODE": "prod", "DATA_DIR": str(tmp_path), "HISTORY_PATH": str(tmp_path/"history.json")}.items():
        monkeypatch.setattr(engine, key, value)
    monkeypatch.setattr(engine, "_consume_pending_fx_hedge", lambda _: None)
    monkeypatch.setattr(engine, "_append_exit_log", lambda _: None)
    monkeypatch.setattr(engine, "_apply_fractional_kelly", lambda value, _: value)
    monkeypatch.setattr(engine, "_check_portfolio_exposure", lambda *_: {})
    monkeypatch.setattr(currency_migration, "run", lambda _: {"converted": [], "unresolved": []})
    monkeypatch.setattr(holding_metadata_backfill, "run", lambda _: {"filled": 0})
    monkeypatch.setattr(fx_hedge_regime, "run", lambda *_: {})
    monkeypatch.setattr(validation, "compute_validation_report", lambda *_: {})
    monkeypatch.setattr(dividend_kr, "get_ex_dates_today", lambda *_: [])
    monkeypatch.setattr(dividend_us, "get_ex_dates_today", lambda *_: [])

    pf = engine._empty_portfolio()
    stock = {"ticker": "005930", "name": "synthetic KR", "currency": "KRW", "recommendation": "BUY",
             "safety_pct": 100, "price": 12000,
             "verity_brain": {"grade": "BUY", "red_flags": {"has_critical": False, "auto_avoid": []}},
             "display_verdict": {"owner": "brain", "base_grade": "BUY", "final": "BUY"}}
    signals = {("005930", "KRW"): ("BUY", "BUY")}
    def run(at, q, candidate=stock, decision=None, *, receipts=signals):
        now = ts(at)
        monkeypatch.setattr(engine, "now_kst", lambda: now)
        candidates = candidate if isinstance(candidate, list) else ([candidate] if candidate else [])
        return engine.run_vams_cycle(pf, candidates, {"005930": q},
                                     decision_at=ts(decision) if decision else now-timedelta(seconds=10),
                                     verified_buy_signals=receipts)

    friday = "2026-11-27T15:30:00+09:00"
    run("2026-11-28T10:00:00+09:00", quote(at=friday))
    monday = "2026-11-30T10:00:00+09:00"
    run(monday, quote(0))
    run(monday, quote(at=friday))
    run(monday, quote(at="2026-11-30T09:59:40+09:00"))
    run(monday, quote(), {**stock, "_carried": {"reason": "opposite_market_scope"}})
    run(monday, quote(), receipts=None)
    run(monday, quote(), receipts={("005930", "USD"): ("BUY", "BUY")})
    run(monday, quote(), candidate=[stock, stock.copy()])
    assert engine.load_history() == []
    run(monday, quote())
    buys = engine.load_history()
    assert len(buys) == 1 and buys[0]["type"] == "BUY" and buys[0]["price"] == 10000
    held = pf["vams"]["holdings"][0]
    assert held["current_price"] == held["highest_price"] == 10000
    assert held["buy_price"] > held["current_price"] and held["ticker_yf"] == "005930.KS"
    assert buys[0]["price_evidence"]["observed_at"] == monday
    assert buys[0]["price_evidence"]["decision_at"] == "2026-11-30T09:59:50+09:00"
    closing = "2026-11-30T15:30:00+09:00"
    run(closing, quote(5000, closing), None)
    assert pf["vams"]["holdings"][0]["current_price"] == 5000 and len(engine.load_history()) == 1
    maybe_exited = []
    original = engine.check_partial_exit
    monkeypatch.setattr(engine, "check_partial_exit", lambda *args, **kw: maybe_exited.append(True) or [])
    run("2026-12-01T09:01:00+09:00", 5000, None)
    assert len(engine.load_history()) == 1 and not maybe_exited
    monkeypatch.setattr(engine, "check_partial_exit", original)
    next_open = "2026-12-01T09:03:00+09:00"
    run(next_open, quote(4900, next_open), None, receipts=None)
    history = engine.load_history()
    assert [row["type"] for row in history] == ["BUY", "SELL"]
    assert history[-1]["price_evidence"]["observed_at"] == next_open and history[-1]["price"] == 4900


def test_close_during_sizing_does_not_mutate_cash(monkeypatch):
    before = ts("2026-11-30T15:29:50+09:00")
    after = ts("2026-11-30T15:30:01+09:00")
    clock = [before]
    pf = engine._empty_portfolio()
    rows = []
    candidate = {"ticker": "005930", "name": "fixture", "price": 10000, "currency": "KRW"}
    monkeypatch.setattr(engine, "now_kst", lambda: clock[0])
    def end_session(amount, _):
        clock[0] = after
        return amount
    monkeypatch.setattr(engine, "_apply_fractional_kelly", end_session)
    original_cash = pf["vams"]["cash"]
    assert engine.execute_buy(pf, candidate, rows, {"max_per_stock": 100_000},
                              price_evidence=quote(at=before.isoformat())) is None
    assert rows == [] and pf["vams"]["cash"] == original_cash
    assert pf["vams"]["quote_status"]["005930"] == "market_closed"
