from unittest.mock import Mock

import pytest

from tests import test_nest_reliability


@pytest.fixture
def nest():
    harness = test_nest_reliability.NestReliability()
    harness.setUp()
    try:
        yield harness
    finally:
        harness.tearDown()


def _get_summary(nest, rows):
    select = Mock(side_effect=[rows.copy(), []])
    status, result = nest.request("trades", "GET", select=select)
    assert status == 200
    assert result["trades"] == rows
    assert select.call_args_list[0].args[1]["user_id"] == "eq.account-A"
    assert select.call_args_list[0].kwargs["user_jwt"] == "test"
    return result["summary"]


def test_same_ticker_trades_are_reported_in_each_market_currency(nest):
    rows = []
    trades = [
        ("kr", "buy", 2, 10), ("us", "buy", 2, 20),
        ("kr", "sell", 1, 20), ("us", "sell", 1, 22),
    ]
    for day, (market, side, shares, price) in enumerate(trades, 1):
        # The fields match the Nest add form and the ticker is allowed by both markets.
        status, row = nest.request("trades", "POST", {
            "ticker": "abcdef", "name": f"Case {market}", "market": market,
            "side": side, "shares": shares, "price": price, "traded_at": f"2026-11-0{day}",
        })
        assert status == 200
        rows.append({**row, "id": f"row-{day}"})

    summary = _get_summary(nest, rows)

    assert summary == {
        "by_ticker": [
            {"ticker": "ABCDEF", "name": "Case kr", "market": "kr",
             "realized_pnl": 10, "open_shares": 1, "open_avg_cost": 10},
            {"ticker": "ABCDEF", "name": "Case us", "market": "us",
             "realized_pnl": 2, "open_shares": 1, "open_avg_cost": 20},
        ],
        "total_realized_pnl": None,
        "realized_by_currency": {"KRW": 10, "USD": 2},
        "unmatched_sell_shares": 0,
    }


def test_same_ticker_buy_cannot_match_other_market_sell(nest):
    # Legacy records without market retain the KR default.
    rows = [
        {"id": "row-1", "ticker": "ABCDEF", "market": "us", "side": "buy",
         "shares": 2, "price": 20, "traded_at": "2026-11-01"},
        {"id": "row-2", "ticker": "ABCDEF", "side": "sell",
         "shares": 1, "price": 1000, "traded_at": "2026-11-02"},
    ]

    summary = _get_summary(nest, rows)

    positions = {row["market"]: row["open_shares"] for row in summary["by_ticker"]}
    assert positions == {"us": 2, "kr": 0}
    assert summary["unmatched_sell_shares"] == 1
    assert summary["realized_by_currency"] == {"KRW": 0, "USD": 0}
    assert summary["total_realized_pnl"] is None
