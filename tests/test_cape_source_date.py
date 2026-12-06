"""CAPE observations keep the source day or month apart from collection time."""
from datetime import date, datetime
import sys
from types import SimpleNamespace

import pytest
import requests

from api.collectors import cape_multpl as C
from api.collectors import fred_macro as F


NOW = datetime.fromisoformat("2026-12-07T03:32:51+09:00")
WORKBOOK = "https://img1.wsimg.com/blobby/go/test/downloads/ie_data.xls?ver=42"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network call during CAPE tests")

    monkeypatch.setattr(requests.sessions.Session, "request", unexpected)
    monkeypatch.setattr(C, "now_kst", lambda: NOW)


def table(day="Oct 16, 2026", value="40.54"):
    return (f'<table id="datatable"><tr><th>Date</th><th>Value</th></tr>'
            f'<tr class="odd"><td>{day}</td><td>&#x2002;\n{value}</td></tr>'
            '<tr><td>Oct 1, 2026</td><td>40.54</td></tr></table>')


def test_explicit_date_tied_to_current_value():
    assert C._source_date(table(), 40.54) == "2026-10-16"


@pytest.mark.parametrize("html", [
    '<div id="timestamp">4:00 PM EDT, Fri Oct 16</div>',
    table("Oct 16"), table("Feb 30, 2026"), table("Foo 16, 2026"),
    table(value="40.55"), table(value="bad"),
    table().replace('<td>&#x2002;\n40.54</td>', '', 1),
    table().replace('id="datatable"', 'id="other"'),
])
def test_missing_invalid_or_mismatched_date_stays_unknown(html):
    assert C._source_date(html, 40.54) is None


def test_single_fetch_preserves_receipt_and_source_date(monkeypatch):
    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, text=(
            '<meta content="Current Shiller PE Ratio is 40.54, '
            'a change of -0.46 from previous market close.">' + table("Dec 4, 2026")))
    monkeypatch.setattr(C.requests, "get", get)
    result = C.fetch_cape()
    assert calls == [C.MULTPL_URL]
    assert result["value"] == 40.54 and result["change_from_prev_close"] == -0.46
    assert result["source_as_of"] == "2026-12-04"
    assert result["source_url"] == C.MULTPL_URL
    assert result["as_of"] == NOW.isoformat()


def capes(*observations):
    rows = [["Date", "CAPE", "TR CAPE"]]
    rows.extend([period, cape, 999] for period, cape in observations)
    rows.append(["", "Publisher notes", ""])
    return SimpleNamespace(nrows=len(rows), row_values=rows.__getitem__,
                           cell_value=lambda row, col: rows[row][col])


@pytest.mark.parametrize("primary", ["timeout", "http", "old", "missing_meta"])
def test_fred_falls_back_to_dated_publisher_workbook(monkeypatch, primary):
    calls = []
    workbook_bytes = b"offline workbook fixture"

    def get(url, **kwargs):
        calls.append(url)
        assert 0 < kwargs["timeout"] <= 8
        if url == C.MULTPL_URL:
            if primary == "timeout":
                raise requests.Timeout("synthetic timeout")
            if primary == "http":
                response = requests.Response()
                response.status_code = 503
                return response
            html = table("Nov 23, 2026", "38.21")
            if primary == "old":
                html = '<meta content="Current Shiller PE Ratio is 38.21">' + html
            return SimpleNamespace(raise_for_status=lambda: None, text=html)
        if url == C.SHILLER_URL:
            return SimpleNamespace(raise_for_status=lambda: None, text=(
                '<a href="https://other.example/ie_data.xls">Wrong source</a>'
                f'<a href="{WORKBOOK[6:]}">Workbook</a>'))
        assert url == WORKBOOK
        return SimpleNamespace(raise_for_status=lambda: None, content=workbook_bytes)

    def open_workbook(*, file_contents, on_demand):
        assert file_contents == workbook_bytes and on_demand
        return SimpleNamespace(sheet_by_name=lambda name: {
            "Data": capes((2026.1, 40.27), (2026.11, 38.37), (2026.12, 38.33)),
        }[name], release_resources=lambda: None)

    monkeypatch.setattr(C.requests, "get", get)
    monkeypatch.setitem(sys.modules, "xlrd", SimpleNamespace(open_workbook=open_workbook))
    monkeypatch.setattr(F, "FRED_API_KEY", "offline-test")
    monkeypatch.setattr(F, "_fetch_series", lambda *args: [])
    monkeypatch.setattr(F, "now_iso", NOW.isoformat)

    row = F.get_fred_macro_block()["cape"]
    assert calls == [C.MULTPL_URL, C.SHILLER_URL, WORKBOOK]
    assert row["value"] == 38.33 and row["change_from_prev_close"] is None
    assert row["source_url"] == WORKBOOK and row["series_id"] == "SHILLER_MONTHLY_CAPE"
    assert row["source_as_of"] == "2026-12" and row["source_period_kind"] == "month"
    assert row["source_date_status"] == "ok" and not row["stale"] and not row["reused"]
    assert row["fetched_at"] == row["last_successful_at"] == NOW.isoformat()


def test_previous_month_is_valid_through_a_calendar_rollover():
    assert C._shiller_month(capes((2026.12, 40.27)), date(2027, 1, 4)) == ("2026-12", 40.27)
    assert C._shiller_month(capes((2026.1, 40.27)), date(2026, 11, 2)) == ("2026-10", 40.27)


@pytest.mark.parametrize("newest", [(2026.1, 40.27), (2027.01, 39), (2026.12, ""),
                                    (2026.12, float("nan")), (2026.12, 0)])
def test_stale_future_or_invalid_latest_workbook_row_fails(newest):
    # A future/invalid current-period row must not be hidden by a valid older one.
    rows = [newest] if newest[0] < 2026.11 else [(2026.11, 38.37), newest]
    with pytest.raises(ValueError):
        C._shiller_month(capes(*rows), NOW.date())


@pytest.mark.parametrize("source_date,status", [
    ("2026-10-16", "ok"), (None, "missing"), ("2026-10-20", "invalid"),
])
def test_fred_uses_only_valid_source_day(monkeypatch, source_date, status):
    monkeypatch.setattr(F, "FRED_API_KEY", "offline-test")
    monkeypatch.setattr(F, "_fetch_series", lambda *args: [])
    monkeypatch.setattr(F, "now_iso", lambda: "2026-10-19T20:00:00+09:00")
    monkeypatch.setattr(C, "fetch_cape", lambda: {
        "value": 40.54, "as_of": "2026-10-19T19:59:59+09:00",
        "source_as_of": source_date,
    })
    row = F.get_fred_macro_block()["cape"]
    assert row["source_date_status"] == status
    assert row["source_as_of"] == (source_date if status == "ok" else None)
    assert row["stale"] is (status != "ok")
    assert row["fetched_at"] == "2026-10-19T20:00:00+09:00"
