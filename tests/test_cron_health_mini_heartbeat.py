"""맥미니 생존 신호가 이틀 끊기면 텔레그램이 실제로 나가는 상태가 되는지 본다."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from scripts import cron_health_monitor as m


@pytest.fixture
def analyze(monkeypatch):
    from scripts import freshness_shadow_monitor as freshness
    monkeypatch.setattr(m, "_paused_workflows", set)
    monkeypatch.setattr(m, "_gh_run_list", lambda *a, **k: [])
    monkeypatch.setattr(m, "_load_runtime_log", lambda: [])
    monkeypatch.setattr(m, "_sweep_workflow_latest_failures", lambda *a: [])
    monkeypatch.setattr(m, "_workflow_stream_map", lambda: {})
    monkeypatch.setattr(m, "_count_expected_daily_full_in_window", lambda *a, **k: 0)
    monkeypatch.setattr(m, "_count_expected_price_pulse_in_window", lambda *a, **k: 0)
    monkeypatch.setattr(m, "_is_price_pulse_slot_active", lambda *a, **k: False)
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="one-lock"))
    monkeypatch.setattr(freshness, "build_observations", lambda: {"checked": 0, "rows": []})

    def run(health):
        monkeypatch.setattr(m, "_load_json",
                            lambda path: health if path == "data/local_lake_health.json" else None)
        return m.analyze()
    return run


def beat(hours):
    return {"heartbeat_at": (m._now_kst() - timedelta(hours=hours)).isoformat(), "artifacts": []}


def mini(report):
    return [f for f in report["findings"] if "맥미니" in f]


@pytest.mark.parametrize("hours", [1, 26, 47.6])
def test_one_missed_beat_is_quiet(analyze, hours):
    # 매일 21:40 발행, 감시는 매시 10분대. 한 번만 빠지면 최대 47.6시간이다.
    assert mini(analyze(beat(hours))) == []


@pytest.mark.parametrize("hours", [48.5, 72, 241])
def test_two_missed_beats_open_an_alert(analyze, hours):
    report = analyze(beat(hours))
    assert report["severity"] == "FAIL" and len(mini(report)) == 1
    healthy = {"severity": "WARNING", "findings": [], "alert_notification_status": "not_needed"}
    plan = m._plan_alert(report, healthy, notify_enabled=True, always_notify=False)
    assert plan["event"] == "opened" and plan["should_notify"]


def test_alert_is_sent_once_while_the_mini_stays_off(analyze):
    first, later = analyze(beat(49)), analyze(beat(75))
    assert m._incident_fingerprint(first) == m._incident_fingerprint(later)


def test_it_is_a_new_alert_even_during_another_failure(analyze):
    other = "🔴 rss_scout.yml 3연속 실패 (13h 전)"
    before = {"severity": "FAIL", "findings": [other], "alert_notification_status": "sent"}
    report = analyze(beat(49))
    report["findings"].append(other)
    assert m._plan_alert(report, before, notify_enabled=True, always_notify=False)["event"] == "changed"


@pytest.mark.parametrize("value", ["", "어제", None])
def test_unreadable_time_is_not_silent(analyze, value):
    report = analyze({"heartbeat_at": value, "artifacts": []})
    assert report["severity"] == "FAIL" and len(mini(report)) == 1


def test_missing_file_is_skipped(analyze):
    assert mini(analyze(None)) == []
