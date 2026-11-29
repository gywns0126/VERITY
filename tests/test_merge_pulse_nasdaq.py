"""The Composite pulse must not supply the Nasdaq-100 portfolio series."""
import json
import runpy
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
merge_pulse = runpy.run_path(str(ROOT / ".github/actions/publish-data/merge_pulse.py"))["main"]
AS_OF = datetime.fromisoformat("2026-11-27T18:05:00+00:00")


def publish(tmp_path, summary, nasdaq):
    portfolio_path = tmp_path / "portfolio.json"
    pulse_path = tmp_path / "price_pulse.json"
    portfolio_path.write_text(json.dumps({"market_summary": summary}))
    indices = {"nasdaq": nasdaq, "sp500": {"symbol": "^GSPC", "value": 5100, "change_pct": 0.75}}
    pulse_path.write_text(json.dumps({"updated_at": AS_OF.isoformat(), "indices": indices}))
    assert merge_pulse(portfolio_path, pulse_path, as_of=AS_OF) == 0
    return json.loads(portfolio_path.read_text())["market_summary"]


@pytest.mark.parametrize("quote", [
    {"symbol": "^IXIC", "value": 20000, "change_pct": 1.5},
    {"value": 20000, "change_pct": 1.5},
    {"symbol": "^NDX", "value": 20000, "change_pct": 1.5},
], ids=["composite", "unidentified", "file-time-only"])
def test_keep_index_from_primary_nasdaq_100_source(tmp_path, monkeypatch, quote):
    from api.collectors import stock_data

    ndx = {"value": 22500, "change_pct": 2.25, "trend": {"1m": {"change_pct": 1.75}},
           "sparkline_weekly": [22000, 22500]}
    monkeypatch.setattr(stock_data, "_pykrx_index_snapshot", lambda ticker: {"value": 1234})
    monkeypatch.setattr(stock_data, "_yf_index_snapshot", {"^NDX": ndx, "^GSPC": {"value": 4900}}.__getitem__)
    result = publish(tmp_path, stock_data.get_market_index(), quote)
    assert result["ndx"] == ndx
    assert result["sp500"] == {"value": 5100, "change_pct": 0.75}
    assert result["indices_pulse"]["nasdaq"] == quote


def test_missing_primary_snapshot_is_not_created_from_composite(tmp_path):
    composite = {"symbol": "^IXIC", "value": 20500, "change_pct": -0.25}
    result = publish(tmp_path, {}, composite)
    assert "ndx" not in result
    assert result["indices_pulse"]["nasdaq"] == composite
