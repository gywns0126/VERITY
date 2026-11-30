from datetime import datetime
import json

import pytest

from api.metadata import backtest_gap
from api.reports.long_horizon_admin import _render_chap2_system


class _SectionText:
    GRAY = INK_TERTIARY = WHITE = RED = GREEN = YELLOW = ()

    def __init__(self):
        self.lines = []

    def subsection_title(self, title):
        self.lines.append(title)

    def text_block(self, text, **kwargs):
        self.lines.append(text)

    def add_page(self):
        pass

    def chapter_title(self, *args):
        pass

    def metric_row(self, rows):
        pass


@pytest.fixture
def gap_journal(tmp_path, monkeypatch):
    path = tmp_path / "backtest_gap.jsonl"
    monkeypatch.setattr(backtest_gap, "_PATH", str(path))
    monkeypatch.setattr(backtest_gap, "now_kst",
                        lambda: datetime.fromisoformat("2026-11-30T18:00:00+09:00"))
    from api.metadata import brain_learning, llm_cost, user_actions
    monkeypatch.setattr(brain_learning, "trend_summary", lambda **_: {})
    monkeypatch.setattr(llm_cost, "summarize_cost", lambda **_: {"calls": 0})
    monkeypatch.setattr(user_actions, "summarize", lambda **_: {})
    return path


def _write(path, rows):
    path.write_text("".join(json.dumps({"date": "2026-11-30", **row}) + "\n" for row in rows))


def _section():
    pdf = _SectionText()
    _render_chap2_system(pdf, "quarterly", {}, {})
    start = next(i for i, line in enumerate(pdf.lines) if line.startswith("2-H."))
    return "\n".join(pdf.lines[start:])


def test_price_only_legacy_rows_do_not_report_zero_return_gap_or_actual_fill(gap_journal):
    _write(gap_journal, [{
        "backtest_entry": 100,
        "sim_entry": 101,
        "entry_slippage_pct": 1.0,
        "return_gap_pct": None,
        "note": "VAMS auto-trade BUY",
    }])
    report = _section()
    assert "신호가 대비 기록가격 차이 평균 +1.00% (1건)" in report
    assert "수익률 차이 미측정 (0건)" in report
    assert "모형·출처 미확인" in report
    assert "실제 체결 대조 미측정" in report
    assert "증권사 체결 응답과 신호가 차이 미측정 (0건" in report
    assert "누적 갭" not in report


def test_zero_is_a_measured_gap_and_return_denominator_is_independent(gap_journal):
    _write(gap_journal, [
        {"entry_slippage_pct": 0.0, "execution_mode": "live", "receipt_status": "filled"},
        {"return_gap_pct": 0.0, "backtest_return_pct": 2.0, "sim_return_pct": 2.0},
        {"return_gap_pct": 0.0, "backtest_return_pct": 1.0, "sim_return_pct": 1.0},
    ])
    report = _section()
    assert "신호가 대비 기록가격 차이 평균 +0.00% (1건)" in report
    assert "수익률 차이 평균 +0.00%p (2건)" in report
    assert "실제 체결 대조 미측정" in report
    assert backtest_gap.summarize_gap()["samples"] == 1


def test_return_only_rows_render_independent_of_the_entry_sample_count(gap_journal):
    _write(gap_journal, [
        {"return_gap_pct": 1.0}, {"return_gap_pct": -0.5},
        {"return_gap_pct": float("nan")}, {"return_gap_pct": True}, {"return_gap_pct": "+2.0"},
        {"date": "2026-12-01", "return_gap_pct": 9.0}, {"date": "2026-01-01", "return_gap_pct": 9.0},
    ])
    report = _section()
    assert "신호가 대비 기록가격 차이 미측정 (0건)" in report
    assert "수익률 차이 평균 +0.25%p (2건)" in report


def test_absent_journal_has_no_measured_percentages(gap_journal):
    report = _section()
    assert "신호가 대비 기록가격 차이 미측정 (0건)" in report
    assert "수익률 차이 미측정 (0건)" in report
    assert "실제 체결 대조 미측정" in report
    assert "%" not in report


def test_only_structured_live_fills_enter_directional_gap(gap_journal):
    legacy = {"backtest_entry": 100, "sim_entry": 101, "entry_slippage_pct": 1,
              "note": "VAMS auto-trade BUY live FILLED"}
    _write(gap_journal, [legacy] * 280)
    common = dict(ticker="FIXTURE", backtest_entry_price=100, sim_entry_price=102,
                  side="BUY", execution_mode="live", price_source="broker_reported_fill",
                  receipt_status="FILLED", filled_qty=3)
    backtest_gap.log_gap(**common)  # buy above signal: 2% worse
    backtest_gap.log_gap(**{**common, "sim_entry_price": 100})  # genuine zero
    backtest_gap.log_gap(**{**common, "side": "SELL", "backtest_entry_price": None,
                            "sim_entry_price": None, "backtest_exit_price": 100,
                            "sim_exit_price": 99, "receipt_status": "PARTIALLY_FILLED"})
    for fields in [{"execution_mode": "mock"}, {"execution_mode": "kis_paper"},
                   {"price_source": None}, {"receipt_status": "SUBMITTED"},
                   {"filled_qty": 0}, {"filled_qty": True}]:
        backtest_gap.log_gap(**{**common, **fields})
    stats = backtest_gap.summarize_gap()
    assert stats["broker_fill_samples"] == 3
    assert stats["avg_broker_adverse_gap_pct"] == 1.0
    assert "증권사 체결 응답과 신호가 차이 평균 +1.00% (3건" in _section()
    assert stats["samples"] == 288 and stats["recorded_exit_samples"] == 1
    assert stats["avg_exit_slippage_pct"] == -1.0


def test_actual_order_writer_records_direction_and_source(gap_journal, monkeypatch, tmp_path):
    from api.trading import auto_trader as trader
    from api.trading.kis_broker import KISBroker, OrderResult
    from api.trading.mock_kis_broker import MockKISBroker

    class Broker(KISBroker):
        def __init__(self, base_url):
            self.base_url = base_url
            self.result = OrderResult(True, "synthetic", filled_qty=1, filled_price=99)

        def get_current_price(self, ticker):
            return {"stck_prpr": 100}

        def place_order(self, **kwargs):
            return self.result

    monkeypatch.setattr(trader, "_HISTORY_PATH", str(tmp_path / "orders.json"))
    live = Broker(trader._PROD_URL)
    sell = trader.TradeOrder("SELL", "100001", "fixture", 2, 100)
    buy = trader.TradeOrder("BUY", "100002", "fixture", 1, 100)
    assert trader.execute([sell], live, dry_run=False)[0]["status"] == "PARTIALLY_FILLED"
    paper = Broker("https://openapivts.koreainvestment.com:29443")
    trader.execute([buy], paper, dry_run=False)
    trader.execute([buy], MockKISBroker(initial_cash=500, price_map={"100002": 100}), dry_run=False)
    live.result = OrderResult(True, "synthetic-ack")
    assert trader.execute([buy], live, dry_run=False)[0]["status"] == "SUBMITTED"
    public = [json.loads(line) for line in gap_journal.read_text().splitlines()]
    private_path = gap_journal.with_name(gap_journal.name + ".private")
    private = [json.loads(line) for line in private_path.read_text().splitlines()]
    assert [(r["execution_mode"], r["price_source"]) for r in public] == [("mock", "model_fill")]
    assert [(r["execution_mode"], r["price_source"]) for r in private] == [
        ("live", "broker_reported_fill"), ("kis_paper", "broker_paper_fill")]
    assert private_path.stat().st_mode & 0o777 == 0o600
    sell_row = private[0]
    assert (sell_row["side"], sell_row["receipt_status"], sell_row["filled_qty"]) == ("SELL", "PARTIALLY_FILLED", 1)
    assert sell_row["entry_slippage_pct"] is sell_row["sim_entry"] is None
    assert (sell_row["backtest_exit"], sell_row["sim_exit"], sell_row["exit_slippage_pct"]) == (100, 99, -1.0)
    stats = backtest_gap.summarize_gap()
    assert stats["broker_fill_samples"] == 1 and stats["avg_broker_adverse_gap_pct"] == 1.0
