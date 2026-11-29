"""Exercise the Universe Scan producer, completion gate and persisted generation offline."""
import json

import pytest

from api.analyzers import stock_filter as filters
from api.builders import universe_scan_builder as builder
from api.collectors import stock_data, universe_builder
from api.utils.universe_candidates import snapshot_rejection


@pytest.fixture
def scan(tmp_path, monkeypatch):
    out = tmp_path / "universe_candidates.json"
    monkeypatch.setattr(builder, "OUTPUT_PATH", str(out))
    monkeypatch.setattr(builder, "PROMOTE_PATH", str(tmp_path / "no_promotions.json"))
    monkeypatch.setattr(filters, "_ROTATION_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(filters, "_ROTATION_LOG_PATH", str(tmp_path / "rotation.jsonl"))
    monkeypatch.setattr(filters, "UNIVERSE_RAMP_UP_STAGE", 500)
    monkeypatch.setattr(filters, "_is_within_phase2a_window", lambda: True)
    monkeypatch.setattr(filters, "_log_w1_runtime", lambda **kwargs: None)
    monkeypatch.setattr("api.observability.data_pipeline_health.write_data_pipeline_health", lambda: None)
    monkeypatch.setattr("api.utils.dart_pre_attach.attach_dart_to_stocks", lambda *a, **kw: {})
    monkeypatch.setattr("api.analyzers.wide_scan.run_wide_scan_shadow", lambda *a: {"skipped": True})
    monkeypatch.setattr("api.utils.quarterly_history.append_universe_snapshot", lambda *a: {})

    def run(mode):
        def universe(market, **kwargs):
            if market == "KR":
                return [{"ticker": "005930", "market": "KOSPI"}]
            if mode == "exception":
                raise OSError("test source offline")
            if mode == "empty":
                return []
            return [{"ticker": "AAPL", "source": "sp1500"}, {"ticker": "Z", "source": "sp1500"}]

        def quote(ticker, **kwargs):
            kr = ticker.endswith(".KS")
            if not kr and (mode == "all_quotes_failed" or (mode in ("partial_quotes", "partial_positive") and ticker == "Z")):
                return None
            return {"ticker": ticker.split(".")[0], "name": ticker, "currency": "KRW" if kr else "USD",
                    "price": 10, "trading_value": 10**12, "per": 10 if kr or mode in ("both", "partial_positive") else 150,
                    "pbr": 1, "debt_ratio": 20, "operating_margin": 5}

        monkeypatch.setattr(universe_builder, "build_extended_universe", universe)
        monkeypatch.setattr(stock_data, "get_stock_data", quote)
        return builder.main()

    return out, run


@pytest.mark.parametrize("mode", ["exception", "empty", "all_quotes_failed", "partial_quotes"])
def test_unknown_us_zero_preserves_last_generation(scan, mode):
    out, run = scan
    assert run("both") == 0
    before = out.read_bytes()
    assert run(mode) == 1
    assert out.read_bytes() == before


def test_complete_observation_with_no_filtered_us_is_valid(scan):
    out, run = scan
    assert run("filtered") == 0
    doc = json.loads(out.read_text())
    assert [c["ticker"] for c in doc["candidates"]] == ["005930"]
    assert doc["source_as_of"]["US"] == doc["collected_at"]
    counts = doc["diagnostics"]["us_scan"]
    assert (counts["attempted"], counts["collected"], counts["passed"], counts["nominated"]) == (2, 2, 0, 0)
    assert doc["diagnostics"]["us_universe_source"] == "sp1500"
    assert snapshot_rejection(doc, 26, builder._now_kst()) is None
    doc["diagnostics"].pop("us_scan")
    doc["source_as_of"]["US"] = None   # legacy v1 could report ok after a US exception
    assert snapshot_rejection(doc, 26, builder._now_kst())


def test_positive_us_nomination_preserves_partial_coverage_and_legacy_compatibility(scan):
    out, run = scan
    assert run("partial_positive") == 0
    doc = json.loads(out.read_text())
    assert {c["ticker"] for c in doc["candidates"]} == {"005930", "AAPL"}
    counts = doc["diagnostics"]["us_scan"]
    assert (counts["attempted"], counts["collected"], counts["passed"], counts["nominated"]) == (2, 1, 1, 1)
    doc["diagnostics"]["us_count"] = 0
    assert snapshot_rejection(doc, 26, builder._now_kst()) == "US count differs from candidate rows"
    doc["diagnostics"].pop("us_count")
    doc["diagnostics"].pop("us_scan")   # previously persisted, positively represented US market
    assert snapshot_rejection(doc, 26, builder._now_kst()) is None


def test_missing_us_source_time_or_inconsistent_counts_do_not_validate_zero(scan):
    out, run = scan
    assert run("filtered") == 0
    doc = json.loads(out.read_text())
    doc["source_as_of"]["US"] = None
    assert snapshot_rejection(doc, 26, builder._now_kst())
    doc["source_as_of"]["US"] = doc["collected_at"]
    doc["diagnostics"]["us_scan"]["attempted"] = 3
    assert snapshot_rejection(doc, 26, builder._now_kst())
