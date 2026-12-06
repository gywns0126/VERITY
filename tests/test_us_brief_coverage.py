import json
from datetime import datetime, timezone

from api.analyzers.consensus_score import build_consensus_block, merge_fundamental_with_consensus
from api.collectors.us_flow import compute_us_flow
from api.intelligence.factors import sentiment
from api.utils.equity_brief_attach import attach_briefs_to_stocks, summarize_brief_coverage


def test_zero_attachment_records_observed_neutral_and_missing_separately(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sentiment, "_load_constitution", lambda: {})
    stocks = [
        {"ticker": "A", "market": "NYSE", "currency": "USD", "insider_sentiment": {"mspr": 0}},
        {"ticker": "B", "market": "NYSE", "currency": "USD"},
        {"ticker": "C", "market": "NYSE", "currency": "USD", "options_flow": {"put_call_ratio": 0.4}},
    ]
    receipt = {}
    assert attach_briefs_to_stocks(stocks, base_dir=tmp_path, receipt=receipt) == 0
    brain = {}
    for stock in stocks:
        consensus = build_consensus_block({}, 123, compute_us_flow(stock))
        stock["consensus"] = consensus
        merge_fundamental_with_consensus(80, consensus, record=True)
        brain[stock["ticker"]] = {"sentiment_score": sentiment._compute_sentiment_score(stock, {}),
                                  "fact_score": {"weights_effective": {"graham_value": 0.28}}}
    # This stale previous grade is on the candidate, but no current Brain result exists for C.
    stocks[-1]["verity_brain"] = brain.pop("C")
    rows = [*stocks, {"ticker": "KR", "currency": "KRW"},
            {"ticker": "OLD", "currency": "USD", "_carried": {"reason": "other_scope"}}]
    result = summarize_brief_coverage(rows, receipt, brain)
    assert (result["input_status"], result["eligible_count"], result["attached_count"]) == ("partial", 3, 0)
    assert result["carried_us_count"] == 1 and result["affected_tickers"] == ["A", "B", "C"]
    log = capsys.readouterr().out
    assert "'us_flow': 2" in log and "'neutral_missing_us_flow_inputs': 1" in log
    assert "insider_sentiment.mspr" not in log and "options_flow.put_call_ratio" not in log
    a, b, c = result["affected_candidates"]
    assert a["flow_observed_fields"] == ["insider_sentiment.mspr"]
    assert a["consensus_score"] == b["consensus_score"] == 50
    assert a["consensus_source"] == "us_flow" and b["consensus_source"] == "neutral_missing_us_flow_inputs"
    assert b["fundamental_blend"] == {"fundamental_input": 80, "consensus_input": 50,
                                      "merged_before_adjustments": 75}
    assert a["sentiment_opinion_source"] == "neutral_missing_opinion"
    assert a["sentiment_opinion_weighted"] is True and a["sentiment_opinion_score"] == 50
    assert a["direct_fact_consensus_weight"] == 0
    assert c["consensus_score"] == 56 and c["flow_observed_fields"] == ["options_flow.put_call_ratio"]
    assert c["direct_fact_consensus_weight"] is None and c["sentiment_opinion_weighted"] is None


def test_actual_attachment_late_candidates_and_failure_denominators(tmp_path):
    (tmp_path / "A.json").write_text(json.dumps({"ticker": "A", "generated_at": datetime.now(timezone.utc).isoformat()}))
    stocks = [{"ticker": "A", "market": "NYSE", "currency": "USD"}]
    receipt = {}
    assert attach_briefs_to_stocks(stocks, receipt=receipt, base_dir=tmp_path) == 1
    assert summarize_brief_coverage(stocks, receipt, {})["input_status"] == "complete"
    # Extra candidates can join after the initial attachment stage.
    late = {"ticker": "LATE", "currency": "USD", "equity_research_brief": {"ticker": "LATE"}}
    result = summarize_brief_coverage([*stocks, late], receipt, {})
    assert result["initial_attachment_count"] == 1 and result["initial_lookup_count"] == 1
    assert result["unattached_count"] == 1 and result["missing_count"] == 0
    assert result["affected_candidates"][0]["attach_attempted"] is False
    assert result["affected_candidates"][0]["brief_available_to_scoring"] is True
    assert summarize_brief_coverage(stocks, {}, {})["input_status"] == "unknown"
    assert summarize_brief_coverage([], {"completed": True}, {})["input_status"] == "unknown"
    assert summarize_brief_coverage([{"ticker": "X"}], receipt, {})["input_status"] == "unknown"
    assert summarize_brief_coverage([{"currency": "KRW"}], receipt, {})["input_status"] == "not_applicable"


def test_numeric_opinion_and_missing_consensus_distinguish_branch_receipts(monkeypatch):
    monkeypatch.setattr(sentiment, "_load_constitution", lambda: {})
    for raw, expected in [(2.5, "consensus.investment_opinion_numeric"), ("bad", "neutral_invalid_opinion")]:
        stock = {"currency": "USD", "consensus": {"investment_opinion_numeric": raw}}
        report = sentiment._compute_sentiment_score(stock, {})
        assert report["components"]["consensus_opinion"] == 50
        assert report["consensus_opinion_source"] == expected
    block = {}
    assert merge_fundamental_with_consensus(60, block, record=True) == 60
    assert "fundamental_blend_receipt" not in block


def test_collector_exception_is_a_neutral_default_and_legacy_origin_stays_unknown():
    failed = {"flow_score": 50, "_us_flow_detail": {"us_flow_observed_fields": [], "collection_failed": True}}
    modern = build_consensus_block({}, 100, failed)
    legacy = build_consensus_block({}, 100, {"flow_score": 50})
    stocks = [{"ticker": "FAIL", "currency": "USD", "consensus": modern},
              {"ticker": "LEGACY", "currency": "USD", "consensus": legacy}]
    result = summarize_brief_coverage(stocks, {"completed": True}, {})
    assert [r["consensus_source"] for r in result["affected_candidates"]] == [
        "neutral_flow_collection_error", "flow_fallback_origin_unknown"]


def test_brief_identity_and_exact_clock_even_with_prepopulated_copy(tmp_path):
    from datetime import timedelta
    checked = datetime(2026, 12, 3, 0, tzinfo=timezone.utc)
    threshold = checked - timedelta(days=10)
    cases = [
        ("EDGE", {"generated_at": threshold.isoformat()}, "available"),
        ("STALE", {"generated_at": (threshold - timedelta(microseconds=1)).isoformat()}, "expired"),
        ("FUTURE", {"generated_at": (checked + timedelta(microseconds=1)).isoformat()}, "future"),
        ("MISSING", {}, "missing_generated_at"),
        ("TZ", {"generated_at": "2026-12-03T00:00:00"}, "unknown_timezone"),
        ("BAD", {"generated_at": "not-an-iso-date"}, "invalid_generated_at"),
        ("WRONG", {"ticker": "UNRELATED", "generated_at": checked.isoformat()}, "identity_mismatch"),
        ("ZULU", {"generated_at": "2026-12-03T00:00:00Z"}, "available"),
    ]
    stocks = [{"ticker": ticker, "currency": "USD", "equity_research_brief": {"stale": True}}
              for ticker, _, _ in cases]
    for ticker, fields, _ in cases:
        (tmp_path / f"{ticker}.json").write_text(json.dumps({"ticker": ticker, **fields}))
    receipt = {}
    assert attach_briefs_to_stocks(stocks, base_dir=tmp_path, receipt=receipt, as_of=checked) == 2
    for stock, (ticker, _, status) in zip(stocks, cases):
        assert ("equity_research_brief" in stock) == (status == "available")
        assert receipt["observations"][ticker]["status"] == status
    assert receipt["observations"]["STALE"]["generated_at"] == (threshold - timedelta(microseconds=1)).isoformat()


def test_unresolved_carried_brief_freezes_only_affected_us_names(tmp_path):
    from api.utils.equity_brief_attach import discard_invalid_carried_briefs
    def row(ticker):
        return {"ticker": ticker, "currency": "USD", "_carried": {"as_of": "old"},
                "verity_brain": {"grade": "WATCH"}}
    old = row("OLD")
    old["equity_research_brief"] = {"ticker": "OLD", "generated_at": "2016-01-01T10:00:00Z"}
    old["consensus"] = {"score_source": "us_perplexity_consensus", "consensus_score": 60}
    orphan = row("ORPHAN")
    orphan["consensus"] = {"score_source": "us_perplexity_consensus"}
    good = row("GOOD")
    good["equity_research_brief"] = {"ticker": "GOOD", "generated_at": datetime.now(timezone.utc).isoformat()}
    plain = row("PLAIN")
    independent = row("INDEPENDENT")
    independent["equity_research_brief"] = {"ticker": "OTHER"}
    independent["consensus"] = {"score_source": "consensus", "consensus_score": 60}
    receipt = {}
    frozen = discard_invalid_carried_briefs([old, orphan, good, plain, independent], receipt)
    assert frozen == {"OLD", "ORPHAN", "INDEPENDENT"}
    assert receipt["carried_rejections"]["ORPHAN"]["status"] == "missing_brief"
    assert receipt["carried_reused_at"] == {"GOOD": good["equity_research_brief"]["generated_at"]}
    assert summarize_brief_coverage([old, good], {**receipt, "completed": True}, {})["input_status"] == "partial"
    assert "consensus" not in old and "equity_research_brief" not in old
    assert old["verity_brain"] == {"grade": "WATCH"} and "equity_research_brief" in good
    assert independent["consensus"]["score_source"] == "consensus"
    assert discard_invalid_carried_briefs([old, orphan, good, independent], {}) == frozen
    old.pop("_carried")  # next fresh analysis can recompute its inputs
    assert discard_invalid_carried_briefs([old], {}) == set()


def test_generator_will_not_relabel_another_company():
    from api.intelligence.equity_research_brief import _parse_brief_json
    assert _parse_brief_json('{"ticker":"MSFT"}', "AAPL") is None
    assert _parse_brief_json('{"brief_verdict":"BUY"}', "AAPL") is None
    assert _parse_brief_json('{"ticker":"aapl"}', "AAPL") == {"ticker": "aapl"}
