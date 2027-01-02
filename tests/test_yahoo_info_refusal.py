"""야후가 기본정보만 거절한 날: 빈 값을 실패로 세고, 다시 받고, 후보에서 뺀다.

2027-01-01 실사고 — 401 4,207건인데 yf_info_failed=0, 미국 후보 15개 전부 재무 0 으로 채점됐다.
"""
import json
from http.cookiejar import Cookie

import pandas as pd
import pytest

from api.analyzers import stock_filter as filters
from api.builders import universe_scan_builder as builder
from api.collectors import stock_data, universe_builder, yfinance_safe
from api.observability import ramp_up_monitor
from api.utils.universe_candidates import snapshot_rejection, withheld_us_zero

GOOD = {"maxAge": 86400, "sector": "Technology", "marketCap": 10**10, "trailingPE": 12.0, "priceToBook": 2.0,
        "debtToEquity": 20.0, "returnOnEquity": 0.2, "operatingMargins": 0.1, "exchange": "NMS", "currency": "USD"}


def test_refresh_works_with_the_installed_yfinance(tmp_path):
    """비공개 속성을 쓰므로 CI 가 설치한 버전에서 실제로 바뀌는지 본다 (네트워크 0)."""
    yf_cache = pytest.importorskip("yfinance.cache")
    data_module = pytest.importorskip("yfinance.data")
    yf_cache.set_cache_location(str(tmp_path))
    data = data_module.YfData()
    cookie = Cookie(0, "A3", "stale", None, False, ".yahoo.com", True, True, "/", True, True, 4102444800,
                    False, None, None, {})
    yf_cache.get_cookie_cache().store("curlCffi", {".yahoo.com": {"/": {"A3": cookie}}})
    assert yf_cache.get_cookie_cache().lookup("curlCffi") is not None
    data._crumb, data._cookie, data._cookie_strategy, before = "stale", True, "csrf", data._session
    assert yfinance_safe.refresh_yahoo_session() is True
    assert data._session is not before
    assert (data._crumb, data._cookie, data._cookie_strategy) == (None, None, "basic")
    assert yf_cache.get_cookie_cache().lookup("curlCffi") is None


@pytest.fixture
def yahoo(monkeypatch):
    """refused(ticker, 세션 번호) 가 참이면 yfinance 의 401 동작처럼 빈 dict 를 준다."""
    state = {"session": 0, "refused": lambda ticker, session: False, "asked": []}

    class Ticker:
        def __init__(self, ticker):
            self.ticker = ticker

        def history(self, **kwargs):
            index = pd.date_range("2026-12-01", periods=30, tz="America/New_York")
            return pd.DataFrame({"Close": 100.0, "High": 110.0, "Low": 90.0, "Volume": 10**7}, index=index)

        @property
        def info(self):
            state["asked"].append(self.ticker)
            return {} if state["refused"](self.ticker, state["session"]) else dict(GOOD)

    def refresh():
        state["session"] += 1
        return True

    monkeypatch.setattr(stock_data.yf, "Ticker", Ticker)
    monkeypatch.setattr(stock_data, "_us_market_cap_cached", lambda ticker: (0, ""))
    monkeypatch.setattr(yfinance_safe, "refresh_yahoo_session", refresh)
    monkeypatch.setattr(yfinance_safe.time, "sleep", lambda seconds: None)
    yfinance_safe.reset_state()
    return state


def collect(n):
    metrics = {}
    universe = {f"T{i:03d}": f"T{i:03d}" for i in range(n)}
    return stock_data.get_all_stock_data(custom_universe=universe, _metrics=metrics), metrics


def test_normal_day_is_unchanged(yahoo):
    rows, metrics = collect(5)
    assert len(rows) == 5 and not any("info_unavailable" in row for row in rows)
    assert (metrics["yf_info_unavailable"], metrics["yf_info_failed"], yahoo["session"]) == (0, 0, 0)
    assert len(yahoo["asked"]) == 5


def test_refusal_is_counted_even_though_price_arrived(yahoo):
    yahoo["refused"] = lambda ticker, session: True
    rows, metrics = collect(40)
    assert len(rows) == 40 and metrics["yf_failed"] == 0
    assert all(row["info_unavailable"] and row["price"] == 100 for row in rows)
    assert metrics["yf_info_unavailable"] == 40 and metrics["yf_info_recovered"] == 0
    # 계속 거절되면 재수집을 10건에서 멈춘다 — 막힌 곳을 두드리지 않는다.
    assert len(yahoo["asked"]) == 40 + stock_data._INFO_RETRY_GIVE_UP_STREAK
    assert metrics["yf_info_failed"] == len(yahoo["asked"])


def test_new_session_recovers_rest_and_retries_the_blank_ones_in_place(yahoo):
    yahoo["refused"] = lambda ticker, session: session == 0
    rows, metrics = collect(20)
    assert [row["ticker"] for row in rows] == [f"T{i:03d}" for i in range(20)]
    assert not any("info_unavailable" in row for row in rows)
    assert all(row["debt_ratio"] == 20 for row in rows)
    assert (metrics["yf_info_recovered"], metrics["yf_info_unavailable"]) == (3, 0)
    assert len(yahoo["asked"]) == 23


def test_only_the_still_blank_ones_remain_marked(yahoo):
    yahoo["refused"] = lambda ticker, session: ticker in ("T001", "T004")
    rows, metrics = collect(6)
    assert [row["ticker"] for row in rows if row.get("info_unavailable")] == ["T001", "T004"]
    assert metrics["yf_info_unavailable"] == 2


def test_withhold_keeps_dart_filled_and_partially_reported_stocks():
    all_three = ["debt_ratio", "roe", "operating_margin"]
    rows = [
        {"ticker": "US_BLANK", "currency": "USD", "info_unavailable": True, "fundamental_missing_fields": all_three},
        {"ticker": "KR_BLANK", "currency": "KRW", "info_unavailable": True, "fundamental_missing_fields": all_three},
        {"ticker": "KR_DART", "currency": "KRW", "info_unavailable": True, "fundamental_missing_fields": []},
        {"ticker": "US_NO_RATIO", "currency": "USD", "fundamental_missing_fields": all_three},
        {"ticker": "US_OK", "currency": "USD", "fundamental_missing_fields": []},
    ]
    metrics = {}
    kept = filters.withhold_unavailable_fundamentals(rows, metrics)
    assert [row["ticker"] for row in kept] == ["KR_DART", "US_NO_RATIO", "US_OK"]
    assert metrics["us_scan"]["info_withheld"] == 1


@pytest.mark.parametrize("blank,fires", [(0, False), (50, False), (51, True)])
def test_monitor_alarms_above_five_percent(tmp_path, monkeypatch, blank, fires):
    monkeypatch.setattr(ramp_up_monitor, "LOG_PATH", tmp_path / "runtime.jsonl")
    triggers = ramp_up_monitor.log_runtime_load(
        mode="universe_scan", ramp_up_stage=5000, execution_time_seconds=1,
        extra={"yf_attempted": 1000, "yf_info_unavailable": blank})["fail_triggers"]
    assert (f"yf_info_unavailable_{blank}/1000" in triggers) is fires


@pytest.fixture
def scan(tmp_path, monkeypatch):
    out = tmp_path / "universe_candidates.json"
    for module, name, value in (
        (builder, "OUTPUT_PATH", str(out)), (builder, "PROMOTE_PATH", str(tmp_path / "none.json")),
        (filters, "_ROTATION_STATE_PATH", str(tmp_path / "state.json")),
        (filters, "_ROTATION_LOG_PATH", str(tmp_path / "rotation.jsonl")),
        (filters, "UNIVERSE_RAMP_UP_STAGE", 500), (filters, "_is_within_phase2a_window", lambda: True),
        (filters, "_log_w1_runtime", lambda **kwargs: None),
    ):
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr("api.observability.data_pipeline_health.write_data_pipeline_health", lambda: None)
    monkeypatch.setattr("api.utils.dart_pre_attach.attach_dart_to_stocks", lambda *a, **kw: {})
    monkeypatch.setattr("api.analyzers.wide_scan.run_wide_scan_shadow", lambda *a: {"skipped": True})
    recorded = []
    monkeypatch.setattr("api.utils.quarterly_history.append_universe_snapshot",
                        lambda rows: recorded.extend(row["ticker"] for row in rows) or {})
    monkeypatch.setattr(universe_builder, "build_extended_universe", lambda market, **kwargs: (
        [{"ticker": "005930", "market": "KOSPI"}] if market == "KR"
        else [{"ticker": t, "source": "sp1500"} for t in ("AAPL", "MSFT", "KO")]))
    return out, recorded


def test_refused_us_is_left_out_but_korea_is_still_published(yahoo, scan):
    out, recorded = scan
    yahoo["refused"] = lambda ticker, session: not ticker.endswith(".KS")
    assert builder.main() == 0
    doc = json.loads(out.read_text())
    assert [row["ticker"] for row in doc["candidates"]] == ["005930"] == recorded
    us = doc["diagnostics"]["us_scan"]
    assert us["info_withheld"] == 3 and withheld_us_zero(us)
    assert snapshot_rejection(doc, 26, builder._now_kst()) is None


def test_partly_refused_us_nominates_only_observed_ones(yahoo, scan):
    out, _ = scan
    yahoo["refused"] = lambda ticker, session: ticker == "AAPL"
    assert builder.main() == 0
    assert {row["ticker"] for row in json.loads(out.read_text())["candidates"]} == {"005930", "MSFT", "KO"}


@pytest.mark.parametrize("change", [{"info_withheld": 0}, {"collected": 90}, {"nominated": 1},
                                    {"universe_error": "OSError"}, {"source": None}, {"info_withheld": 101}])
def test_other_us_zeros_are_still_rejected(change):
    scan = {"source": "sp1500", "attempted": 100, "collected": 99, "passed": 0, "nominated": 0, "info_withheld": 99}
    assert withheld_us_zero(scan)
    assert not withheld_us_zero({**scan, **change})
