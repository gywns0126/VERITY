from datetime import date, datetime
import json
import sys
from types import ModuleType

from api.builders import dart_batch_builder as batch
from api.builders import smallcap_corner_filters_builder as filters
from api.utils.dart_period import reportable_quarters


AS_OF = datetime(2026, 12, 7, 3, tzinfo=batch.KST)


def test_fiscal_deadlines_and_calendar_boundaries():
    assert reportable_quarters(AS_OF.date(), "06") == [
        (date(2026, 9, 30), "11013"), (date(2026, 6, 30), "11011")]
    assert reportable_quarters(AS_OF.date(), "12") == [
        (date(2026, 9, 30), "11014"), (date(2026, 6, 30), "11012")]
    assert reportable_quarters(date(2027, 3, 1), "06", 1) == [
        (date(2026, 12, 31), "11012")]
    assert reportable_quarters(date(2024, 5, 1), "11", 1) == [
        (date(2024, 2, 29), "11013")]
    assert not reportable_quarters(AS_OF.date(), "06", 0)


def test_forward_batches_cover_smallcap_and_reject_wrong_returned_period(monkeypatch, tmp_path):
    monkeypatch.setattr(batch, "_fiscal_cache", {"050860": "06", "021820": "06"})
    monkeypatch.setattr(batch, "_now_kst", lambda: AS_OF)
    monkeypatch.setattr(batch, "_build_kr_universe_tickers", lambda: ["021820", "002920"])
    monkeypatch.setattr(batch, "OUTPUT_PATH", str(tmp_path / "dart_fundamentals_kr.json"))
    (tmp_path / "smallcap_corner.json").write_text(json.dumps({"stocks": [
        {"ticker": "050860"}, {"ticker": "072470"}, {"ticker": "002920"}]}))
    requests = {}
    fake = ModuleType("api.collectors.dart_fundamentals")

    def fetch(tickers, *, max_workers, bsns_year, reprt_code):
        requests[reprt_code] = (bsns_year, set(tickers))
        if reprt_code != "11013":
            return {}
        first = {"source": "DART", "reprt_code": "11013", "total_assets": 1,
                 "period_basis": "source_reported", "rcept_no": "20261116001790", "fs_div": "OFS",
                 "period_end": "2026-09-30", "period_start": "2026-07-01",
                 "net_income": -3_294_724_789}
        return {"050860": first, "021820": {**first, "period_end": "2025-09-30"}}

    fake.fetch_dart_fundamentals_batch = fetch
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    assert batch.refresh_forward_quarters() == 1
    assert requests == {
        "11013": ("2026", {"050860", "021820"}), "11011": ("2026", {"021820"}),
        "11014": ("2026", {"002920", "072470"}), "11012": ("2026", {"002920"}),
    }
    row = json.loads((tmp_path / "dart_quarterly_snapshots.jsonl").read_text())
    assert (row["ticker"], row["quarter_end"], row["net_income"], row["rcept_no"]) == (
        "050860", "2026-09-30", -3_294_724_789, "20261116001790")


def test_public_filter_hides_stale_earnings_but_preserves_disclosure_only(monkeypatch, tmp_path):
    monkeypatch.setattr(batch, "_fiscal_cache", {"050860": "06"})
    files = {k: tmp_path / k for k in ("CORNER_PATH", "FORENSICS_PATH", "OUTPUT_PATH", "CHART_DIR")}
    for k, v in files.items():
        monkeypatch.setattr(filters, k, str(v))
    monkeypatch.setattr(filters, "_now_kst", lambda: AS_OF)
    files["FORENSICS_PATH"].write_text(json.dumps({"stocks": [
        {"ticker": "050860", "counts": {"합병": 1, "유상증자": 2, "감자": 1}}]}))

    def run(quarter_end, net_income):
        files["CORNER_PATH"].write_text(json.dumps({"stocks": [
            {"ticker": "050860", "has_forensic_depth": True, "financials": {
                "quarter_end": quarter_end, "net_income": net_income, "debt_ratio": 75.66}},
            {"ticker": "002920", "financials": {
                "quarter_end": "2026-09-30", "net_income": -8_869_951_078, "debt_ratio": 44.06}},
            {"ticker": "000001", "financials": {
                "quarter_end": "2026-09-30", "net_income": 100, "debt_ratio": 20}},
        ]}))
        assert filters.main() == 0
        payload = json.loads(files["OUTPUT_PATH"].read_text())
        return {g["key"]: {r["ticker"]: r["facts"] for r in g["tickers"]} for g in payload["filters"]}

    stale = run("2021-12-31", 1_035_738_907)
    assert "050860" not in stale["clean_fin_risky_disc"]
    assert "050860" in stale["smallcap_dilution"]
    assert stale["smallcap_distress"]["050860"]["순이익"] is None
    assert stale["smallcap_distress"]["002920"]["순이익"] == -8_869_951_078
    assert stale["neglected_quality"]["000001"]["분기말"] == "2026-09-30"
    verified = run("2026-09-30", -3_294_724_789)
    assert verified["smallcap_distress"]["050860"]["순이익"] == -3_294_724_789
    assert verified["smallcap_distress"]["050860"]["분기말"] == "2026-09-30"
    future = run("2026-12-31", 150)
    assert "050860" not in future["clean_fin_risky_disc"]
