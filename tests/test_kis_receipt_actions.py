"""Broker transport, local journal and report boundaries. All responses are synthetic."""
import json
from datetime import datetime

import pytest
import requests

from api.metadata import user_actions
from api.trading.kis_broker import KISBroker, OrderSide, _PROD_URL


@pytest.fixture
def journal(monkeypatch, tmp_path):
    path = tmp_path / "trade_log.jsonl"
    monkeypatch.setattr(user_actions, "_PATH", str(path))
    monkeypatch.delenv("VERITY_SUPABASE_TRADE_LOG", raising=False)
    return path


@pytest.mark.parametrize("overseas", [False, True])
@pytest.mark.parametrize("http,body,expected", [
    (200, {"rt_cd": "0", "output": {"ODNO": "0000042"}}, "accepted"),
    (200, {"rt_cd": "0", "output": {"ODNO": " 0000042 "}}, "accepted"),
    (200, {"rt_cd": "503"}, "unknown"),
    (200, {"rt_cd": "0", "output": {"KRX_FWDG_ORD_ORGNO": "999"}}, "unknown"),
    (200, {"rt_cd": "0", "output": {"ODNO": "0000000"}}, "unknown"),
    (200, {"rt_cd": "1", "msg_cd": "SYNTHETIC"}, "rejected"),
    (400, {"rt_cd": "1", "msg_cd": "SYNTHETIC"}, "rejected"),
    (500, {"rt_cd": "0", "output": {"ODNO": "42"}}, "unknown"),
    (200, {"output": {"ODNO": "42", "rt_cd": "0"}}, "unknown"),
    (307, {"rt_cd": "0", "output": {"ODNO": "42"}}, "unknown"),
    (200, [], "unknown"),
    (None, {}, "unknown"),
])
def test_order_response_is_one_post_and_no_fill(journal, monkeypatch, overseas, http, body, expected):
    broker = object.__new__(KISBroker)
    broker.base_url = _PROD_URL
    broker.account_cano = "TESTONLY"
    broker.account_prdt = "XX"
    monkeypatch.setattr(broker, "_auth_headers", lambda: {})
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        if http is None:
            raise requests.Timeout("synthetic")
        reply = requests.Response()
        reply.status_code = http
        reply._content = json.dumps(body).encode()
        reply.headers["Location"] = "https://unused.invalid/should-never-run"
        return reply

    monkeypatch.setattr(requests, "post", post)
    # The broker's transport catches timeouts and updates its process-wide circuit counter.
    monkeypatch.setattr(broker, "_cb_record_conn_fail", lambda: None)
    monkeypatch.setattr(broker, "_cb_record_ok", lambda: None)
    monkeypatch.setattr(broker, "_cb_check_open", lambda: None)
    if overseas:
        result = broker.overseas_order("NAS", "EXAMPLE", "sell", 3, 45.75)
    else:
        result = broker.place_order("000000", OrderSide.BUY, 3, 45000)
    assert len(calls) == 1
    record = json.loads(journal.read_bytes())
    assert record["order_status"] == expected
    assert record["event_kind"] == "order_response" and record["execution_mode"] == "live"
    assert record["action"] == ("SELL" if overseas else "BUY")
    assert record["filled_at"] is None and record["qty"] is None and record["price"] is None
    assert record["requested_qty"] == 3
    assert record["requested_price"] == (45.75 if overseas else 45000)
    if expected == "accepted":
        assert user_actions.summarize()["accepted_by_mode"]["live"] == 1
        assert result.order_id == "0000042" and result.rt_cd == "0"
        assert record["has_broker_order_id"] is True and "0000042" not in journal.read_text()
    if expected == "unknown":
        assert not result.success
    if expected == "rejected":
        assert result.rt_cd == "1" and result.success is False
    if http == 307 or http is None:
        assert result.success is False and result.rt_cd is None
    assert "TESTONLY" not in journal.read_text()


def test_action_counts_compare_only_evaluable_actions_and_preserve_legacy(journal):
    user_actions.log_action("KIS_AUTO", "EXAMPLE", "BUY", brain_grade="BUY",
                            order_status="accepted", order_id="42")
    user_actions.log_action("KIS_AUTO", "EXAMPLE", "BUY", brain_grade="BUY", order_status="unknown")
    user_actions.log_action("KIS_AUTO", "EXAMPLE", "BUY", brain_grade="BUY", order_status="rejected")
    user_actions.log_action("VERCEL_MANUAL", "EXAMPLE", "SELL", brain_grade="BUY")
    user_actions.log_action("VERCEL_MANUAL", "EXAMPLE", "HOLD", brain_grade=None)
    stamp = datetime.now().astimezone().isoformat()
    legacy = dict(source="KIS_AUTO", ticker="EXAMPLE", action="BUY", agreement="agree",
                  timestamp=stamp, filled_at=stamp, qty=9, price=100)
    with journal.open("a") as stream:
        stream.write(json.dumps(legacy) + "\n")
    before = journal.read_bytes()
    summary = user_actions.summarize()
    assert summary["total_actions"] == 6 and summary["legacy_unclassified"] == 1
    assert summary["order_outcomes"] == {"accepted": 1, "rejected": 1, "unknown": 1}
    assert summary["agreement_comparable"] == 2 and summary["agreement_rate"] == 50
    assert summary["verified_fill_count"] is None
    assert "체결" in user_actions.report_lines(summary)[-1] and journal.read_bytes() == before


def test_no_records_has_no_fill_estimate(journal):
    stats = user_actions.summarize()
    assert stats["agreement_rate"] is None and stats["verified_fill_count"] is None
    assert "실체결 미측정" in user_actions.report_lines(stats)[0]


def test_reported_time_and_paper_receipt_are_not_real_fills(journal):
    stamp = datetime.now().astimezone().isoformat()
    row = user_actions.log_action("VERCEL_MANUAL", "EXAMPLE", "BUY", filled_at=stamp)
    assert row["reported_filled_at"] == stamp and row["filled_at"] is None
    user_actions.log_action("KIS_AUTO", "EXAMPLE", "BUY", order_status="accepted",
                            order_id="41", execution_mode="kis_paper")
    summary = user_actions.summarize()
    assert summary["accepted_by_mode"] == {"live": 0, "kis_paper": 1, "unverified": 0}
    assert summary["verified_fill_count"] is None
    assert summary["agreement_comparable"] == 0 and summary["agreement_rate"] is None


@pytest.mark.parametrize("overseas", [False, True])
@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("body, expected", [
    ({"rt_cd": "0", "output1": []}, []),
    ({"rt_cd": "0", "output1": [{"synthetic": "holding"}]}, [{"synthetic": "holding"}]),
    ({"rt_cd": "1", "output1": []}, None), ({"output1": []}, None),
    ({"rt_cd": "0"}, None), ({"rt_cd": "0", "output1": None}, None),
    ({"rt_cd": "0", "output1": {}}, None), ({"rt_cd": "0", "output1": ["bad"]}, None),
])
def test_balance_failure_never_becomes_an_empty_portfolio(monkeypatch, overseas, paper, body, expected):
    broker = object.__new__(KISBroker)
    broker.base_url = "https://openapivts.koreainvestment.com:29443" if paper else _PROD_URL
    broker.account_cano = "TESTONLY"
    broker.account_prdt = "XX"
    monkeypatch.setattr(broker, "_get", lambda *args: body)
    query = broker.overseas_balance if overseas else lambda: broker.get_balance()["holdings"]
    if expected is None:
        with pytest.raises(RuntimeError):
            query()
    else:
        assert query() == expected


def test_monthly_and_long_horizon_show_receipts_and_decision_denominators(journal, monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    from api.metadata import backtest_gap, brain_learning, llm_cost
    from api.reports.long_horizon_admin import _render_chap2_system
    from api.reports.monthly_admin_pdf import _render_chap8_postmortem_horizon

    for module in (backtest_gap, brain_learning, llm_cost):
        monkeypatch.setattr(module, "_PATH", str(tmp_path / (module.__name__ + ".jsonl")))
    user_actions.log_action("KIS_AUTO", "EXAMPLE", "BUY", order_status="accepted",
                            order_id="42", brain_grade="BUY", execution_mode="kis_paper")
    for render, args in [(_render_chap2_system, ("quarterly", {}, {})),
                         (_render_chap8_postmortem_horizon, ({},))]:
        pdf = MagicMock()
        render(pdf, *args)
        lines = [call.args[0] for call in pdf.text_block.call_args_list]
        assert any("주문 접수 1건" in line for line in lines)
        assert any("실전 0건 · 모의 1건" in line for line in lines)
        assert any("판단 방향 비교 1건 중 일치 1건" in line for line in lines)
        assert any("실체결 건수와 투자 적중률 미측정" in line for line in lines)


@pytest.mark.parametrize("overseas", [False, True])
@pytest.mark.parametrize("paper", [False, True])
@pytest.mark.parametrize("marker,cursor,complete", [
    ("F", "", False), ("M", "", False), ("X", "", False),
    ("", "next", False), ("E", "", True), ("D", "echo", True), ("", "", True),
])
def test_first_balance_page_requires_completion_before_empty_counts(monkeypatch, overseas, paper,
                                                                   marker, cursor, complete):
    broker = object.__new__(KISBroker)
    broker.base_url = "https://openapivts.koreainvestment.com:29443" if paper else _PROD_URL
    broker.account_cano = "TESTONLY"
    broker.account_prdt = "XX"
    monkeypatch.setattr(broker, "_auth_headers", lambda: {})
    monkeypatch.setattr(broker, "_cb_check_open", lambda: None)
    monkeypatch.setattr(broker, "_cb_record_ok", lambda: None)
    calls = []

    def get(url, headers, params, timeout):
        calls.append(headers["tr_id"])
        reply = requests.Response()
        reply.status_code = 200
        reply.headers["Tr_Cont"] = marker
        reply._content = json.dumps({"rt_cd": "0", "output1": [],
                                     ("ctx_area_nk200" if overseas else "ctx_area_nk100"): cursor}).encode()
        return reply
    monkeypatch.setattr(requests, "get", get)
    read = broker.overseas_balance if overseas else lambda: broker.get_balance()["holdings"]
    if complete:
        assert read() == []
    else:
        with pytest.raises(RuntimeError):
            read()
    assert calls == [("V" if paper else "T") + ("TTS3012R" if overseas else "TTC8434R")]


def test_paper_us_balance_only_proves_explicit_nasdaq_coverage(monkeypatch):
    from api.trading import auto_trader
    broker = object.__new__(KISBroker)
    broker.base_url = "https://openapivts.koreainvestment.com:29443"
    monkeypatch.setattr(broker, "get_balance", lambda: {"holdings": []})
    received = []
    monkeypatch.setattr(broker, "overseas_balance", lambda: received.append("NASD") or [])
    monkeypatch.setenv("AUTO_TRADE_ALLOW_OVERSEAS", "1")
    base = dict(currency="USD", price=10, safety_score=99, timing={"action": "BUY", "timing_score": 99},
                recommendation="BUY")
    positions = [dict(base, ticker="A", market="NASDAQ"), dict(base, ticker="B", market="NYSE"),
                 dict(base, ticker="C"), dict(base, ticker="D", excd="NAS", market="NYSE"),
                 dict(base, ticker="E", exchange="AMEX")]
    orders, blocks = auto_trader.plan_orders({"recommendations": positions}, broker)
    assert [(o.ticker, o.excd) for o in orders] == [("A", "NAS")]
    assert {b["ticker"] for b in blocks} == {"B", "C", "D", "E"}
    assert received == ["NASD"]
