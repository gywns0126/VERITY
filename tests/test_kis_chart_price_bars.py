"""The operator chart must not receive a fabricated zero closing quote."""
import pytest

from server import kis_rest_client as kis


@pytest.mark.parametrize("overseas", [False, True])
def test_index_requires_complete_prices_and_keeps_adjacent_valid_days(monkeypatch, overseas):
    prefix = "ovrs_nmix_" if overseas else "bstp_nmix_"
    complete = {
        prefix + "oprc": "101",
        prefix + "hgpr": "104",
        prefix + "lwpr": "99",
        prefix + "prpr": "102",
        "acml_vol": "0",
    }
    rows = [
        {**complete, "stck_bsop_date": "20261127"},
        {**complete, prefix + "prpr": "", "stck_bsop_date": "20261126"},
        {**complete, prefix + "oprc": "105", "stck_bsop_date": "20261125"},
        {**complete, prefix + "lwpr": "NaN", "stck_bsop_date": "20261124"},
        {**complete, "stck_bsop_date": "20261123"},
    ]
    monkeypatch.setattr(kis, "_get", lambda *args: {"output2": rows})
    result = kis.fetch_us_index_daily("nasdaq") if overseas else kis.fetch_index_daily("0001")
    assert [row["date"] for row in result] == ["20261123", "20261127"]
    assert all(row["close"] == 102 and row["volume"] == 0 for row in result)
