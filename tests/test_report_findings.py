from api.metadata import report_findings


def test_daily_findings_round_trip_ranks_buy_picks_by_brain_score(tmp_path, monkeypatch):
    monkeypatch.setattr(report_findings, "_PATH", str(tmp_path / "report_findings.jsonl"))
    recommendations = [
        {"ticker": f"CASE_{score}", "name": f"Case {score}",
         "verity_brain": {"grade": "BUY", "brain_score": score, "vci": {"vci": 2}}}
        for score in (70, 71, 72, 73, 74, 90)
    ]
    recommendations.append({
        "ticker": "CASE_WATCH", "recommendation": "BUY",
        "verity_brain": {"grade": "WATCH", "brain_score": 100},
    })

    saved = report_findings.log({"recommendations": recommendations})
    [entry] = report_findings.load_recent(report_type="daily")
    assert entry == saved
    findings = entry["findings"]
    assert findings["top_buy_picks"] == [
        {"ticker": f"CASE_{score}", "name": f"Case {score}", "grade": "BUY", "score": score, "vci": 2}
        for score in (90, 74, 73, 72, 71)
    ]
    assert findings["grade_distribution"] == {"BUY": 6, "WATCH": 1}


def test_daily_findings_preserves_legacy_score_and_keeps_canonical_zero():
    recommendations = [
        {"ticker": "CASE_MISSING", "recommendation": "BUY"},
        {"ticker": "CASE_ZERO", "verity_brain": {"grade": "BUY", "brain_score": 0, "score": 99}},
        {"ticker": "CASE_LEGACY", "verity_brain": {"grade": "STRONG_BUY", "score": 61}},
        {"ticker": "CASE_NULL", "verity_brain": {"grade": "매수", "brain_score": None, "score": 60}},
    ]

    findings = report_findings.extract_daily({"recommendations": recommendations})

    assert [(pick["ticker"], pick["score"]) for pick in findings["top_buy_picks"]] == [
        ("CASE_LEGACY", 61), ("CASE_NULL", 60), ("CASE_ZERO", 0), ("CASE_MISSING", None),
    ]
