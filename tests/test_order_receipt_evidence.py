"""Synthetic receipts only. No authentication, order history query or broker connection."""
from datetime import datetime
from pathlib import Path
import runpy
import socket
import sys

import pytest

from api.trading import auto_trader as trader
from api.trading.kis_broker import KISBroker, OrderResult
from api.trading.mock_kis_broker import MockKISBroker


class ReceiptBroker(KISBroker):
    # Exercise the real adapter's response shape without initializing an account.
    def __init__(self, reply):
        self.base_url = trader._PROD_URL
        self.reply = reply
        self.submitted = []
        self.quote = 100

    def get_current_price(self, ticker):
        return {"stck_prpr": self.quote}

    def place_order(self, **order):
        self.submitted.append(order)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.fixture(autouse=True)
def isolation(monkeypatch, tmp_path):
    def no_connection(*args, **kwargs):
        pytest.fail("offline test attempted a connection")
    monkeypatch.setattr(socket.socket, "connect", no_connection)
    monkeypatch.setattr(socket, "getaddrinfo", no_connection)
    monkeypatch.setattr(trader, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(trader, "_HISTORY_PATH", str(tmp_path / "history.json"))
    monkeypatch.setattr(trader, "_KILLSWITCH_PATH", str(tmp_path / "paused"))
    gaps = []
    monkeypatch.setattr(trader, "_log_backtest_gap_safe", lambda **kwargs: gaps.append(kwargs))
    return gaps


def order(ticker="100001", side="BUY", qty=4):
    return trader.TradeOrder(side, ticker, "fixture", qty, 100.0)


@pytest.mark.parametrize("reply,status,qty,price", [
    (OrderResult(True, "FAKE-1"), "SUBMITTED", None, None),
    (OrderResult(True, "FAKE-1", filled_qty=2, filled_price=99), "PARTIALLY_FILLED", 2, 99),
    (OrderResult(True, "FAKE-1", filled_qty=4, filled_price=99), "FILLED", 4, 99),
    (OrderResult(True, "FAKE-1", filled_qty=4), "SUBMITTED", None, None),
    (OrderResult(True, "FAKE-1", filled_qty=5, filled_price=99), "SUBMITTED", None, None),
    (OrderResult(True, "FAKE-1", filled_qty=True, filled_price=99), "SUBMITTED", None, None),
    (OrderResult(True, "FAKE-1", filled_qty=4, filled_price=float("nan")), "SUBMITTED", None, None),
    (OrderResult(True, "BRANCH", raw={"KRX_FWDG_ORD_ORGNO": "BRANCH"}), "UNKNOWN", None, None),
    (OrderResult(True, "FAKE-1", raw={"ODNO": "OTHER"}), "UNKNOWN", None, None),
    (OrderResult(False, raw={"rt_cd": "1"}), "FAILED", None, None),
    (OrderResult(False, message="upstream response lost"), "UNKNOWN", None, None),
    (TimeoutError("timeout"), "UNKNOWN", None, None),
])
def test_evidence_not_requested_price(reply, status, qty, price, isolation):
    broker = ReceiptBroker(reply)
    row, = trader.execute([order()], broker, dry_run=False)
    assert (row["status"], row["filled_qty"], row["filled_price"]) == (status, qty, price)
    assert row["execution_mode"] == "live" and len(broker.submitted) == 1
    assert len(isolation) == int(qty is not None)
    if isolation:
        assert isolation[0]["note"] == f"VAMS auto-trade BUY live {status}"
    assert trader.load_history()[0]["status"] == status


@pytest.mark.parametrize("reply", [OrderResult(True, "FAKE-1"),
    OrderResult(True, "FAKE-1", filled_qty=1, filled_price=100), TimeoutError("unconfirmed")])
def test_restart_blocks_duplicate_and_reserves_full_budget(reply, monkeypatch):
    broker = ReceiptBroker(reply)
    monkeypatch.setenv("AUTO_TRADE_MAX_DAILY_BUY_KRW", "500")
    trader.execute([order()], broker, dry_run=False)
    blocked, = trader.execute([order()], broker, dry_run=False)
    assert blocked["status"] == "BLOCKED" and len(broker.submitted) == 1
    passed, reasons = trader.apply_safety_limits([order("100002", qty=2)], force_allow_after_hours=True,
                                                 execution_mode="live")
    assert not passed and "일일" in reasons[0]["reason"]
    assert trader._today_buy_spent_krw(mode="live") == 400


def test_modes_and_legacy_limits_are_distinct(monkeypatch, isolation):
    today = datetime.now(trader.KST).isoformat()
    trader.save_history([{"date": today, "side": "BUY", "status": "FILLED", "notional_krw": 70}])
    broker = ReceiptBroker(OrderResult(True, "FAKE-2", filled_qty=4, filled_price=101))
    dry, = trader.execute([order()], broker)
    assert dry["status"] == "DRY_RUN" and dry["execution_mode"] == "dry_run"
    assert dry["filled_qty"] is dry["filled_price"] is None and not broker.submitted
    mock = MockKISBroker(initial_cash=1000, price_map={"100001": 100})
    modeled, = trader.execute([order()], mock, dry_run=False)
    assert (modeled["execution_mode"], modeled["status"]) == ("mock", "FILLED")
    broker.base_url = "https://openapivts.koreainvestment.com:29443"
    paper, = trader.execute([order()], broker, dry_run=False)
    assert (paper["execution_mode"], paper["status"]) == ("kis_paper", "FILLED")
    assert trader._today_buy_spent_krw(mode="live") == 70
    assert all(" live " not in log["note"] for log in isolation)


def test_no_new_submission_if_live_limit_would_be_exceeded(monkeypatch):
    broker = ReceiptBroker(OrderResult(True, "FAKE-1"))
    broker.quote = 102
    monkeypatch.setenv("AUTO_TRADE_MAX_DAILY_BUY_KRW", "400")
    row, = trader.execute([order()], broker, dry_run=False)
    assert row["status"] == "BLOCKED" and row["filled_price"] is None
    assert not broker.submitted


def test_unconfirmed_same_batch_and_legacy_receipt_cannot_resubmit():
    broker = ReceiptBroker(OrderResult(True, "FAKE-1"))
    trader.save_history([{"date": datetime.now(trader.KST).isoformat(), "status": "FILLED",
                          "side": "BUY", "ticker": "100002", "notional_krw": 400}])
    rows = trader.execute([order(), order(), order("100002")], broker, dry_run=False)
    assert [r["status"] for r in rows] == ["SUBMITTED", "BLOCKED", "BLOCKED"]
    assert len(broker.submitted) == 1


@pytest.mark.parametrize("dry_run", [True, False])
def test_archive_prints_simulation_locally(dry_run, monkeypatch, capsys):
    cli = Path(__file__).resolve().parents[1] / "scripts/_archive/simulate_auto_trade.py"
    monkeypatch.setenv("USE_MOCK_BROKER", "true")
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "true")
    monkeypatch.setenv("AUTO_TRADE_DRY_RUN", "true")
    main = runpy.run_path(str(cli))["main"]
    env = main.__globals__
    mock = MockKISBroker(initial_cash=1000, price_map={"100001": 100})
    monkeypatch.setattr(MockKISBroker, "from_portfolio", lambda **kwargs: mock)
    monkeypatch.setitem(env, "_load_portfolio", lambda: {"recommendations": []})
    monkeypatch.setitem(env, "run_timing_watcher", lambda *_: [])
    monkeypatch.setitem(env, "run_auto_trade_cycle", lambda *a, **kw: {
        "master_enabled": True, "dry_run": dry_run, "orders": [], "blocks": [],
        "results": trader.execute([order()], mock, dry_run=dry_run),
    })
    monkeypatch.setitem(env, "send_auto_trade_filled", lambda *_: pytest.fail("dry-run sent as a fill"))
    monkeypatch.setattr(sys, "argv", ["simulate_auto_trade.py"])
    main()
    output = capsys.readouterr().out
    assert ("미확인" if dry_run else "[ 모의 체결·주문 결과 ]") in output
    assert "[SIM] 완료." in output


def test_reservation_storage_failure_prevents_post(monkeypatch):
    broker = ReceiptBroker(OrderResult(True, "fixture"))
    previous = [{"status": "DRY_RUN"}]
    trader.save_history(previous)
    def fail_replace(*unused):
        raise OSError("synthetic disk failure")
    monkeypatch.setattr(trader.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk failure"):
        trader.execute([order()], broker, dry_run=False)
    assert broker.submitted == []
    assert trader.load_history() == previous


def test_receipt_storage_failure_keeps_uncertain_amount(monkeypatch):
    broker = ReceiptBroker(OrderResult(True, "fixture", filled_qty=4, filled_price=100))
    original = trader.save_history
    def fail_receipt(history):
        if history[-1]["status"] == "FILLED":
            raise OSError("synthetic receipt save failure")
        original(history)
    monkeypatch.setattr(trader, "save_history", fail_receipt)
    with pytest.raises(OSError, match="receipt save"):
        trader.execute([order()], broker, dry_run=False)
    row, = trader.load_history()
    assert row["status"] == "UNKNOWN" and row["filled_price"] is None
    assert trader._today_buy_spent_krw(mode="live") == 400
    assert trader.execute([order()], broker, dry_run=False)[0]["status"] == "BLOCKED"
    assert len(broker.submitted) == 1


def test_two_processes_and_exit_during_submission():
    import os
    import subprocess
    # Child reaches its fake broker, waits, then exits without writing a receipt.
    # This exercises independent interpreters, a kernel lock and durable readback.
    child_code = """
import os, socket, sys
from api.trading import auto_trader as trader
from api.trading.kis_broker import KISBroker
def offline(*args, **kwargs): raise AssertionError("offline")
socket.socket.connect = socket.getaddrinfo = offline
trader._HISTORY_PATH = sys.argv[1]
class Child(KISBroker):
    def __init__(self): self.base_url = trader._PROD_URL
    def get_current_price(self, ticker): return {"stck_prpr": 100}
    def place_order(self, **kwargs):
        assert trader.load_history()[-1]["status"] == "UNKNOWN"
        print("inside simulated POST", flush=True)
        sys.stdin.readline()
        os._exit(72)
trader.execute([trader.TradeOrder("BUY", "100001", "fixture", 4, 100)], Child(), dry_run=False)
"""
    broker = ReceiptBroker(OrderResult(True, "fixture"))
    child = subprocess.Popen([sys.executable, "-c", child_code, trader._HISTORY_PATH],
                             cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    try:
        import select
        assert select.select([child.stdout], [], [], 15)[0]
        assert child.stdout.readline().strip() == "inside simulated POST"
        with pytest.raises(BlockingIOError):
            trader.execute([order()], broker, dry_run=False)
        assert not broker.submitted
        child.stdin.write("\n")
        child.stdin.flush()
        assert child.wait(timeout=15) == 72
        assert trader.execute([order()], broker, dry_run=False)[0]["status"] == "BLOCKED"
        assert not broker.submitted
        assert trader._today_buy_spent_krw(mode="live") == 400
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=15)


def test_essential_notification_uses_only_verified_live_fills(monkeypatch):
    from api.notifications import telegram
    posts = []
    monkeypatch.setattr(telegram, "send_message", lambda body, **opts: posts.append((body, opts)) or True)
    full = {"ticker": "FIXTURE", "execution_mode": "live", "fill_source": "live", "success": True,
            "status": "FILLED", "order_id": "<order>", "qty": 3, "filled_qty": 3,
            "filled_price": 101, "price": 100, "side": "BUY", "market": "KR"}
    uncertain = [None, {}, {**full, "status": "SUBMITTED"}, {**full, "status": "UNKNOWN"},
                 {**full, "status": "FAILED"}, {**full, "execution_mode": "mock"},
                 {**full, "execution_mode": "kis_paper"}, {**full, "execution_mode": "dry_run"},
                 {**full, "filled_price": None}, {**full, "filled_qty": 1},
                 {**full, "fill_source": None}, {**full, "filled_price": float("nan")},
                 {**full, "order_id": ""}, {**full, "success": False}]
    assert not telegram.send_auto_trade_filled(uncertain)
    assert not posts
    assert telegram.send_auto_trade_filled(uncertain + [full, {**full, "filled_qty": 1,
                                                               "status": "PARTIALLY_FILLED"}])
    (body, options), = posts
    assert body.count("(FIXTURE)") == 2 and "전량 체결: 3주 @ 101원" in body
    assert "부분 체결 (주문 3주): 1주 @ 101원" in body and "&lt;order&gt;" in body
    assert options == {"bypass_quiet": True, "notification_kind": "essential"}


@pytest.mark.parametrize("code,expected", [("1", "FAILED"), (None, "UNKNOWN"), ("?", "UNKNOWN"), ("503", "UNKNOWN")])
def test_explicit_provider_code_distinguishes_rejection_from_transport_loss(code, expected):
    rejected = OrderResult(False, message="fixture")
    rejected.rt_cd = code
    broker = ReceiptBroker(rejected)
    row, = trader.execute([order()], broker, dry_run=False)
    assert row["status"] == expected and row["filled_qty"] is row["filled_price"] is None
    assert trader._today_buy_spent_krw(mode="live") == (0 if expected == "FAILED" else 400)


@pytest.mark.parametrize("venue", ["live", "kis_paper"])
@pytest.mark.parametrize("bad_market", ["KR", "US"])
@pytest.mark.parametrize("bad_reply", [TimeoutError(), {}, [{}], None])
def test_broker_market_requires_observed_holdings(venue, bad_market, bad_reply, monkeypatch):
    broker = ReceiptBroker(OrderResult(True, "fixture"))
    if venue == "kis_paper":
        broker.base_url = "https://openapivts.koreainvestment.com:29443"
    def source(market):
        if market == bad_market:
            if isinstance(bad_reply, Exception):
                raise bad_reply
            return bad_reply
        return {"holdings": []} if market == "KR" else []
    broker.get_balance = lambda: source("KR")
    broker.overseas_balance = lambda: source("US")
    monkeypatch.setenv("AUTO_TRADE_ALLOW_OVERSEAS", "true")
    def rec(ticker, currency):
        return {"ticker": ticker, "excd": "NASD", "price": 100, "currency": currency, "safety_score": 80,
                "recommendation": "BUY", "timing": {"action": "BUY", "timing_score": 80}}
    portfolio = {"recommendations": [rec("100001", "KRW"), rec("ABC", "USD")],
                 "vams": {"holdings": []}}
    passed, blocks = trader.plan_orders(portfolio, broker)
    assert len(passed) == 1 and passed[0].market != bad_market
    assert len(blocks) == 1 and f"{bad_market} 증권사 보유종목 확인 필요" == blocks[0]["reason"]
    assert broker.submitted == []


@pytest.mark.parametrize("field", ["analysis_run_id", "analysis_completed_at"])
def test_final_receipt_blocks_replaying_same_analysis_after_caller_restart(field, monkeypatch):
    broker = ReceiptBroker(OrderResult(True, "fixture", filled_qty=4, filled_price=100))
    broker.get_balance = lambda: {"holdings": []}
    monkeypatch.setenv("AUTO_TRADE_ENABLED", "true")
    monkeypatch.setenv("AUTO_TRADE_DRY_RUN", "false")
    monkeypatch.setenv("AUTO_TRADE_ALLOW_AFTER_HOURS", "true")
    monkeypatch.setenv("AUTO_TRADE_MAX_PER_STOCK_KRW", "400")
    portfolio = {"analysis_provenance": {field: "fixture-one"},
                 "recommendations": [{"ticker": "100001", "price": 100, "currency": "KRW",
                                      "recommendation": "BUY", "safety_score": 80,
                                      "timing": {"action": "BUY", "timing_score": 80}}]}
    first = trader.run_auto_trade_cycle(portfolio, broker)
    second = trader.run_auto_trade_cycle(portfolio, broker)
    assert [r["status"] for run in [first, second] for r in run["results"]] == ["FILLED", "BLOCKED"]
    assert len(broker.submitted) == 1
    portfolio["analysis_provenance"][field] = "fixture-two"
    assert trader.run_auto_trade_cycle(portfolio, broker)["results"][0]["status"] == "FILLED"
    assert len(broker.submitted) == 2
