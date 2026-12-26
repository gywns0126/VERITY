from datetime import date, datetime

import pytest

from api.trading import kis_broker
from api.utils import market_calendar


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 3, 30, tzinfo=tz)


@pytest.fixture
def broker(monkeypatch):
    monkeypatch.setattr(kis_broker, "datetime", FrozenDatetime)
    monkeypatch.setattr(market_calendar, "_load_holidays", lambda region: {date(2026, 12, 25)})
    return kis_broker.KISBroker.__new__(kis_broker.KISBroker)


def day(session, quantity):
    return {"stck_bsop_date": session, "whol_smtn_ntby_qty": quantity,
            "ntby_qty": "999", "whol_smtn_ntby_tr_pbmn": "99999"}


def serve(broker, body):
    def get(path, tr, params):
        if tr == "FHPPG04650201":
            assert path.endswith("/program-trade-by-stock-daily")
            assert params == {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": "035900",
                              "FID_INPUT_DATE_1": ""}
            return body
        return {"rt_cd": "0", "output": []}

    broker._get = get


@pytest.mark.parametrize("latest,total", [("0", 0), ("-11", -11), ("+14", 14)])
def test_official_krx_rows_feed_brain(broker, latest, total):
    data = [day("20261202", "4"), day("20261204", latest), day("20261203", "-4")]
    serve(broker, {"rt_cd": "0", "output": data, "output1": [day("20261204", "888")]})
    result = broker.build_brain_snapshot("035900")["program_trade"]
    assert result == {"net_buy_3d": total, "latest_net_buy": int(latest),
                      "sessions": ["20261204", "20261203", "20261202"], "source": "kis"}


@pytest.mark.parametrize("body", [
    {"rt_cd": "1"}, {"rt_cd": "0", "output1": []}, {"rt_cd": "0", "output": {}},
    {"rt_cd": "0", "output": []},
    {"rt_cd": "0", "output": [day("20261202", 4), day("20261204", 1)]},
    {"rt_cd": "0", "output": [day("20261201", 7), day("20261202", 4), day("20261204", 1)]},
    {"rt_cd": "0", "output": [day("20261204", 1)] * 3},
    {"rt_cd": "0", "output": [day("20261130", 1), day("20261201", 2), day("20261202", 3)]},
])
def test_unverified_window_is_omitted(broker, body):
    serve(broker, body)
    assert "program_trade" not in broker.build_brain_snapshot("035900")


@pytest.mark.parametrize("value", [None, "", "1.2", "1e2", False])
def test_missing_or_non_integer_net_is_not_zero(broker, value):
    with pytest.raises(ValueError, match="net shares"):
        broker.program_net_by_day([day("20261204", value)])


def test_explicit_historical_request(broker):
    params = {}
    def get(path, tr, query):
        params.update(query)
        return {"rt_cd": "0", "output": [day("20261204", "-12")]}
    broker._get = get
    rows = broker.get_program_trade("035900", end_date="20261204")
    assert params["FID_INPUT_DATE_1"] == "20261204"
    assert broker.program_net_by_day(rows) == {"20261204": -12}


def test_premarket_partial_day_is_excluded(broker):
    serve(broker, {"rt_cd": "0", "output": [
        day("20261207", ""), day("20261204", -8), day("20261203", 3), day("20261202", 12)]})
    assert broker.build_brain_snapshot("035900")["program_trade"]["net_buy_3d"] == 7


def test_close_boundary_and_holiday(broker):
    assert broker._completed_program_sessions(datetime(2026, 12, 28, 19, 59)) == [
        "20261224", "20261223", "20261222"]
    assert broker._completed_program_sessions(datetime(2026, 12, 28, 20)) == [
        "20261228", "20261224", "20261223"]


def test_uncovered_holiday_year_is_not_guessed(broker):
    # 2026 holidays only: a window reaching into 2027 must not assume a trading calendar.
    with pytest.raises(ValueError, match="calendar does not cover"):
        broker._completed_program_sessions(datetime(2027, 1, 5, 21))
