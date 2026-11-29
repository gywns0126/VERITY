"""Elapsed reset time is not a sample-size gate; fixture-only file writes."""
import importlib.util
import json
from datetime import date, datetime, timezone
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load_script(name, monkeypatch):
    config = types.ModuleType("api.config")
    config.now_kst = lambda: datetime(2026, 5, 25, tzinfo=timezone.utc)
    monkeypatch.setitem(sys.modules, "api.config", config)
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_counter_keeps_reset_history_but_not_sample_gates(tmp_path, monkeypatch, capsys):
    counter = load_script("n_counter", monkeypatch)
    policy = {
        "version": 1,
        "history": [
            {"date": "2026-05-01", "trigger": "old", "n_before": 14},
            {"date": "2026-05-17", "trigger": "vams_reset", "note": "preserve", "n_before": 14, "n_after": 0},
        ],
        "milestones": {"n_252": "IC gate", "n_684": "DSR gate"},
    }
    policy_path = tmp_path / "policy.json"
    original = json.dumps(policy).encode()
    policy_path.write_bytes(original)
    monkeypatch.setattr(counter, "POLICY_PATH", policy_path)
    monkeypatch.setattr(counter, "COUNTER_PATH", tmp_path / "counter.json")
    monkeypatch.setattr(counter, "_today_kst", lambda: date(2026, 5, 25))
    monkeypatch.setattr(counter, "_is_trading_day_kr", lambda d, region: d.weekday() < 5 and d != date(2026, 5, 20))
    assert counter.main() == 0
    result = json.loads(counter.COUNTER_PATH.read_text())
    assert policy_path.read_bytes() == original
    assert result["last_reset"] == {"date": "2026-05-17", "trigger": "vams_reset", "note": "preserve"}
    assert result["history_count"] == 2 and result["policy_version"] == 1
    assert result["t_calendar_days"] == result["n_calendar_days"] == 8
    assert result["t_trading_days"] == result["n_trading_days"] == 5
    assert result["n_independent"] is None
    assert result["next_milestone"]["next_n"] is None
    assert result["next_milestone"]["days_remaining"] is None
    text = capsys.readouterr().out
    assert "T_trading=5" in text and "독립 관측 N: 미집계" in text
    assert "252" not in text and "684" not in text


@pytest.mark.parametrize("elapsed", [0, 251, 252, 683, 684, 1000])
def test_legacy_milestones_never_reactivate(monkeypatch, elapsed):
    counter = load_script("n_counter", monkeypatch)
    result = counter._next_milestone(elapsed, {"n_252": "IC gate", "n_684": "DSR gate", "n_invalid": "old extension"})
    assert result["status"] == "retired"
    assert result["next_n"] is None and result["days_remaining"] is None
    assert "reached" not in result["label"]


@pytest.mark.parametrize("counter,expected_t,expected_n", [
    ({"n_trading_days": 200, "n_calendar_days": 280, "next_milestone": {"next_n": 252, "label": "IC gate"}}, 200, None),
    ({"t_trading_days": 0, "n_trading_days": 999, "n_independent": 0}, 0, 0),
    ({"t_trading_days": 20, "n_trading_days": 999, "n_independent": 7}, 20, 7),
    ({}, None, None),
])
def test_system_map_normalizes_legacy_without_derived_n(monkeypatch, capsys, counter, expected_t, expected_n):
    system_map = load_script("system_map", monkeypatch)
    monkeypatch.setattr(system_map, "_load_json", lambda path: counter if path.endswith("n_counter.json") else None)
    monkeypatch.setattr(system_map, "_git_files", lambda *a: [])
    monkeypatch.setattr(system_map, "_count_lines", lambda *a: 0)
    monkeypatch.setattr(system_map, "_file_age_hours", lambda *a: None)
    monkeypatch.setattr(system_map, "_latest_investable", lambda: None)
    result = system_map.build_map()
    value = result["subsystems"]["validation"]
    assert value["t_trading_days"] == value["n_trading_days"] == expected_t
    assert value["n_independent"] == expected_n
    assert value["next_milestone"]["next_n"] is None
    assert value["next_milestone"]["days_remaining"] is None
    system_map._print_summary(result)
    text = capsys.readouterr().out
    assert "경과 T =" in text and "IC gate" not in text
    assert "None 거래일" not in text
    assert "독립 관측 N: " + (str(expected_n) if expected_n is not None else "미집계") in text
