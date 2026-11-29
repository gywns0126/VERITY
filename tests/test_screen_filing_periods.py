import json
from datetime import datetime

import pytest

from api.builders import (
    alpha_nest_filters_builder as alpha,
    smallcap_corner_builder as kr,
    smallcap_corner_filters_builder as kr_filters,
    us_smallcap_corner_filters_builder as us,
)


@pytest.fixture(params=[kr, alpha])
def financial_source(request, tmp_path, monkeypatch):
    source = request.param
    recommendations = tmp_path / "dart.jsonl"
    monkeypatch.setattr(source, "FINANCIALS_PATH", str(recommendations))
    monkeypatch.setattr(source, "_now_kst", lambda: datetime(2026, 5, 20))

    def selected(*rows):
        recommendations.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return source._latest_financials().get("000001")

    return selected


def _quarter(**updates):
    return {
        "ticker": "000001", "quarter_end": "2026-03-31", "reprt_code": "11013",
        "fs_div": "CFS", "debt_ratio": 80, "net_income": 10,
        "fetched_at": "2026-05-17T01:00:00+09:00", "rcept_no": "20260501000001",
        **updates,
    }


def test_dated_same_quarter_correction_wins_entire_row_in_both_orders(financial_source):
    original = _quarter(fetched_at="2026-05-19T16:00:00+09:00")
    corrected = _quarter(rcept_no="20260515000002", debt_ratio=120, net_income=-20)
    assert financial_source(original, corrected) == corrected
    assert financial_source(corrected, original) == corrected
    assert kr_filters._match("neglected_quality", {"financials": original}, {}, False)
    assert kr_filters._match("neglected_quality", {"financials": corrected}, {}, False) is None
    filing = {"counts": {"유상증자": 2}}
    assert alpha._match("clean_fin_risky_disc", filing, original)
    assert alpha._match("clean_fin_risky_disc", filing, corrected) is None


def test_unknown_or_conflicting_same_day_does_not_infer_new_filing(financial_source):
    original = _quarter()
    correction = _quarter(rcept_no="20260515000002", debt_ratio=120, net_income=-20)
    undated = _quarter(rcept_no="", fetched_at="2026-05-20", debt_ratio=130)
    same_day = _quarter(rcept_no="20260515000003", net_income=55)
    different_scope = _quarter(rcept_no="20260516000002", fs_div="OFS", debt_ratio=120)
    assert financial_source(original, correction, undated) == original
    assert financial_source(original, correction, same_day) == original
    assert financial_source(original, different_scope) == original


def test_receipt_after_observation_excludes_row_before_quarter_selection(financial_source):
    impossible = _quarter(rcept_no="20260518000002", debt_ratio=120)
    valid = _quarter()
    earlier_quarter = _quarter(quarter_end="2025-12-31", reprt_code="11011", rcept_no="20260301000001")
    assert financial_source(impossible, valid) == financial_source(valid, impossible) == valid
    assert financial_source(impossible, earlier_quarter) == earlier_quarter
    assert financial_source(impossible) is None
    undated = _quarter(rcept_no="")
    assert financial_source(impossible, undated) == undated


def test_public_screen_does_not_admit_future_or_placeholder_snapshots(financial_source):
    original = _quarter()
    after_cutoff = _quarter(rcept_no="20260521000002", debt_ratio=120)
    future_quarter = _quarter(quarter_end="2026-06-30", fetched_at="2026-06-30")
    placeholder = _quarter(debt_ratio=None, rcept_no="20260519000001")
    assert financial_source(future_quarter, original, after_cutoff, placeholder) == original


def test_us_screen_preserves_membership_without_claiming_two_year_absence(tmp_path, monkeypatch):
    corner = tmp_path / "corner.json"
    forensics = tmp_path / "forensics.json"
    out = tmp_path / "filters.json"
    monkeypatch.setattr(us, "CORNER_PATH", str(corner))
    monkeypatch.setattr(us, "FORENSICS_PATH", str(forensics))
    monkeypatch.setattr(us, "OUTPUT_PATH", str(out))
    corner.write_text(json.dumps({"stocks": [
        {"ticker": ticker, "financials": {"debt_to_equity": 0.5, "net_margin_pct": 5}}
        for ticker in ("CASE_SHORT", "CASE_MISSING", "CASE_UNPROCESSED", "CASE_RISK")
    ]}))
    forensics.write_text(json.dumps({"stocks": [
        {"ticker": "CASE_SHORT", "classification_window_days": 90, "collection_status": "covered", "counts": {}},
        {"ticker": "CASE_UNPROCESSED", "classification_window_days": 90, "collection_status": "unprocessed"},
        {"ticker": "CASE_RISK", "classification_window_days": 90, "counts": {"dilution": 2}},
    ]}))

    assert us.main() == 0
    groups = {group["key"]: group for group in json.loads(out.read_text())["filters"]}
    quiet = groups["neglected_quality"]
    assert [row["ticker"] for row in quiet["tickers"]] == ["CASE_SHORT", "CASE_MISSING", "CASE_UNPROCESSED"]
    assert [row["ticker"] for row in groups["smallcap_dilution"]["tickers"]] == ["CASE_RISK"]
    assert "최근 2년 위험 8-K 없음" not in quiet["criteria_text"]
    assert "미확인" in quiet["criteria_text"]
    assert "최근 2년 위험 공시 여부는 미확인" in quiet["read_how"]
