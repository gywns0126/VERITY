"""꺼 둔 작업은 장애로 알리지 않고, 다시 켜면 감시가 돌아오는지 고정한다."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import cron_health_monitor as m
from scripts import freshness_shadow_monitor as freshness

ROOT = Path(__file__).resolve().parents[1]


def _gh(monkeypatch, stdout="[]", returncode=0):
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout=stdout, stderr="오류", returncode=returncode))


def test_only_manually_disabled_workflows_are_paused(monkeypatch):
    _gh(monkeypatch, json.dumps([
        {"path": ".github/workflows/off.yml", "state": "disabled_manually"},
        {"path": ".github/workflows/on.yml", "state": "active"},
        {"path": ".github/workflows/dormant.yml", "state": "disabled_inactivity"},
    ]))
    assert m._paused_workflows() == {"off.yml"}


@pytest.mark.parametrize("stdout,returncode", [("[]", 1), ("깨진 응답", 0)])
def test_lookup_failure_keeps_everything_monitored(monkeypatch, stdout, returncode):
    _gh(monkeypatch, stdout, returncode)
    assert m._paused_workflows() == set()


def test_sweep_skips_paused_and_still_reports_the_rest(monkeypatch, tmp_path):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    for name in ("off.yml", "broken.yml"):
        (wf / name).write_text("name: x\n")
    monkeypatch.setattr(m, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(m, "_gh_run_list", lambda *a, **k: [{
        "status": "completed", "conclusion": "failure", "headBranch": "main",
        "createdAt": "2026-12-30T00:00:00Z"}])
    assert [r["workflow"] for r in m._sweep_workflow_latest_failures({"off.yml"})] == ["broken.yml"]
    assert len(m._sweep_workflow_latest_failures()) == 2


@pytest.mark.parametrize("slot_active", [True, False])
@pytest.mark.parametrize("paused", [True, False])
def test_stopped_price_pulse_alerts_only_when_enabled(monkeypatch, tmp_path, slot_active, paused):
    (tmp_path / "data").mkdir(exist_ok=True)
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    (tmp_path / "data" / "price_pulse.json").write_text(json.dumps({"updated_at": old.isoformat()}))
    monkeypatch.setattr(m, "_REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(m, "_paused_workflows", lambda: {"price_pulse.yml"} if paused else set())
    monkeypatch.setattr(m, "_gh_run_list", lambda *a, **k: [])
    monkeypatch.setattr(m, "_sweep_workflow_latest_failures", lambda *a: [])
    monkeypatch.setattr(m, "_kis_monitor_status", lambda now: (1, [], "정상"))
    monkeypatch.setattr(m, "_count_expected_daily_full_in_window", lambda *a, **k: 0)
    monkeypatch.setattr(m, "_count_expected_price_pulse_in_window", lambda *a, **k: 100)
    monkeypatch.setattr(m, "_is_price_pulse_slot_active", lambda *a: slot_active)
    monkeypatch.setattr(freshness, "build_observations", lambda: {"checked": 0, "rows": []})
    report = m.analyze()
    assert any("price_pulse" in f for f in report["findings"]) is not paused
    assert report["dispatch_chain_summary"]["paused"] is paused
    assert any("꺼 둔 작업" in line for line in m._format_summary(report)) is paused


def test_only_stopped_streams_leave_freshness_alarms():
    streams = {s["id"]: s for s in json.loads(
        (ROOT / "data" / "freshness_sla.json").read_text(encoding="utf-8"))["streams"]}
    for sid in ("broker_guide", "equity_research"):
        assert streams[sid]["active_check"] is False
    # 되찾기 어려운 기록을 남기는 작업과 수집은 계속 감시한다.
    for sid in ("price_pulse", "daily_briefing", "portfolio", "macro_snapshot", "crypto"):
        assert streams[sid].get("active_check") is not False
