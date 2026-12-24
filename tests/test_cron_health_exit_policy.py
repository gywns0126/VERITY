"""반복 확인만 조용히 하고, 새 장애·미전송·기록 손상은 계속 실패로 끝나야 한다."""
import json
import sys

import pytest

from scripts import cron_health_monitor as monitor

KIS = "🔴 KIS 주 발급 작업 실패"
STREAK = "🔴 some_weekly.yml 4연속 실패 (3h 전) — 스스로 낫지 않는 고장, 원인 진단 필요"


@pytest.fixture
def run(tmp_path, monkeypatch):
    path = tmp_path / "cron_health.jsonl"
    monkeypatch.setattr(monitor, "_alert_history_path", lambda: str(path))
    monkeypatch.setattr(sys, "argv", ["cron_health_monitor.py", "--notify"])
    sends = []

    def execute(at, findings, delivered=True, severity="FAIL"):
        value = {"severity": severity, "findings": findings, "checked_at": at, "window_hours": 24,
                 "daily_summary": {"success": 1, "total": 1, "failure": 0},
                 "universe_scan_summary": {"success": 1, "total": 1},
                 "macro_collect_summary": {"total": 1, "fail_rate": 0.0},
                 "runtime_metrics": {"yf_fail_max": 0.0, "rate_limit_max": 0}}
        monkeypatch.setattr(monitor, "analyze", lambda hours_window: value)
        monkeypatch.setattr(monitor, "_notify_telegram",
                            lambda lines: sends.append(at) or delivered)
        return monitor.main()

    execute.path, execute.sends = path, sends
    return execute


def test_critical_fails_once_then_warns_then_fails_again_next_day(run, capsys):
    assert run("2026-12-24T10:10:00+09:00", [KIS]) == 1
    capsys.readouterr()
    assert run("2026-12-24T11:10:00+09:00", [KIS]) == 0
    assert "::warning" in capsys.readouterr().out
    assert run("2026-12-24T23:10:00+09:00", [KIS]) == 0
    assert run("2026-12-25T00:10:00+09:00", [KIS]) == 1
    assert run("2026-12-25T01:10:00+09:00", [KIS]) == 0
    rows = [json.loads(line) for line in run.path.read_text().splitlines()]
    assert [row["severity"] for row in rows] == ["FAIL"] * 5
    assert len(run.sends) == 1


def test_non_critical_keeps_second_run_escalation_before_quieting(run):
    codes = [run(f"2026-12-24T{hour}:10:00+09:00", [STREAK]) for hour in (10, 11, 12)]
    assert codes == [0, 1, 0]


def test_new_incident_and_reopened_incident_fail(run):
    assert run("2026-12-24T10:10:00+09:00", [KIS]) == 1
    assert run("2026-12-24T11:10:00+09:00", [KIS]) == 0
    assert run("2026-12-24T12:10:00+09:00", [KIS, "freshness P0 stale: macro 3h>2h"]) == 1
    assert run("2026-12-24T13:10:00+09:00", [KIS]) == 1
    assert run("2026-12-24T14:10:00+09:00", [], severity="PASS") == 0
    assert run("2026-12-24T15:10:00+09:00", [KIS]) == 1


def test_undelivered_alert_never_quiets_failure(run):
    for hour in (10, 11, 12):
        assert run(f"2026-12-24T{hour}:10:00+09:00", [KIS], delivered=False) == 1


def test_unpersisted_result_never_quiets_failure(run, monkeypatch):
    assert run("2026-12-24T10:10:00+09:00", [KIS]) == 1
    monkeypatch.setattr(monitor, "_persist_report", lambda report: None)
    assert run("2026-12-24T11:10:00+09:00", [KIS]) == 1
