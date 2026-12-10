import json

from scripts import cron_health_monitor as monitor
from scripts.daily_analysis_health import classify, summarize


def job(outcome="success"):
    return [{"name": "analyze", "conclusion": "success", "steps": [
        {"name": "Run analysis", "startedAt": "2026-12-03T07:00:00Z",
         "completedAt": "2026-12-03T07:30:00Z", "conclusion": outcome},
    ]}]


def receipt(run_id, status, attempt=1):
    return {"analysis_run_id": str(run_id), "analysis_run_attempt": attempt,
            "analysis_completed_at": "2026-12-03T16:28:00+09:00", "input_status": status}


def test_workflow_success_separate_from_analysis_and_attempt_quality(tmp_path):
    path = tmp_path
    rows = [receipt(1, "partial"), receipt(1, "complete", 2), receipt(2, "partial"),
            receipt(3, "complete"), receipt(5, "complete", 1), receipt(7, "unknown")]
    for row in rows:
        (path / f"{row['analysis_run_id']}-{row['analysis_run_attempt']}.json").write_text(json.dumps(row))
    # Wrong identity inside a plausible filename must remain unverified.
    (path / "5-2.json").write_text(json.dumps(receipt(5, "complete", 1)))
    runs = [{"databaseId": i, "attempt": 2 if i in (1, 5) else 1,
             "createdAt": "2026-12-03T06:00:00Z"} for i in range(1, 8)]
    def fetch(run_id, attempt):
        if run_id == 1:
            assert attempt == 2
        if run_id == 3:
            return [{"name": "analyze", "conclusion": "skipped"}]
        if run_id == 4:
            return job("failure")
        if run_id == 6:
            return []
        return job()
    out = summarize(runs, path, fetch)
    assert out["counts"] == dict(completed=1, partial=1, skipped=1, failed=1, unknown=3)
    assert out["step_success"] == 4
    assert [row["status"] for row in out["runs"]] == [
        "completed", "partial", "skipped", "failed", "unknown", "unknown", "unknown"]
    assert sum(out["counts"].values()) == len(runs)


def test_missing_or_out_of_step_receipt_is_unverified():
    recent = receipt(9, "complete")
    for row in (None, dict(recent, analysis_completed_at="2026-12-03T07:35:00Z"),
                dict(recent, analysis_completed_at="2026-12-03T07:22:00")):
        assert classify(job(), row)[0] == "unknown"
    assert classify(job("skipped"), recent)[0] == "skipped"
    assert classify(job("cancelled"), recent)[0] == "failed"
    assert classify([], recent)[0] == "unknown"


def test_non_production_full_gate_is_skipped_only_with_positive_evidence():
    gated = job()
    gated[0]["steps"].append({"name": "Deliver completed operator analysis before postprocessing",
                               "conclusion": "skipped"})
    assert classify(gated, None)[0] == "skipped"
    gated[0]["conclusion"] = "cancelled"
    assert classify(gated, None)[0] == "unknown"


def test_legacy_successes_and_skipped_run_do_not_look_like_complete_inputs(tmp_path):
    runs = [{"databaseId": i, "attempt": 1} for i in range(4)]
    def fetch(run_id, attempt):
        return job() if run_id else [{"name": "analyze", "conclusion": "skipped"}]
    result = summarize(runs, tmp_path / "missing", fetch)
    lines = monitor._daily_summary_lines({"total": 4, "success": 4, "failure": 0, "analysis": result})
    assert "워크플로" in lines[0] and "성공 4/4" in lines[0]
    assert "완료 0" in lines[1] and "건너뜀 1" in lines[1]
    assert "미확인 3" in lines[1] and "단계 성공 3" in lines[1]
    assert "건수 미확인" in monitor._daily_summary_lines({"list_status": "unavailable"})[0]
