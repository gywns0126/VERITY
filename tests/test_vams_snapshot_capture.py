import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.workflows import archiver


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setattr(archiver, "HISTORY_DIR", str(tmp_path))
    monkeypatch.setattr(archiver, "RUNS_DIR", str(tmp_path / "runs"))
    recorded = datetime(2026, 11, 30, 10, 2, tzinfo=timezone.utc)
    monkeypatch.setattr(archiver, "now_kst", lambda: recorded)
    monkeypatch.setenv("GITHUB_RUN_ID", "321")
    return tmp_path


def test_same_instant_captures_remain_distinct_without_claiming_completion(archive):
    portfolio = {"analysis_provenance": {"status": "started"}, "recommendations": ["ABC"]}
    archiver.archive_daily_snapshot(portfolio, mode="quick")
    portfolio["recommendations"] = []
    canonical = Path(archiver.archive_daily_snapshot(portfolio, mode="quick"))
    stored = [json.loads(p.read_text()) for p in (archive / "runs").iterdir()]
    assert sorted(len(s["recommendations"]) for s in stored) == [0, 1]
    assert all(s["analysis_provenance"] == {"status": "started"} for s in stored)
    assert all(s["snapshot_provenance"]["workflow_run_id"] == "321" for s in stored)
    assert all(s["snapshot_provenance"]["captured_at"] == "2026-11-30T10:02:00+00:00" for s in stored)
    assert json.loads(canonical.read_text())["recommendations"] == []
    assert "snapshot_provenance" not in portfolio


def test_interrupted_capture_preserves_previous_bytes(archive, monkeypatch):
    canonical = Path(archiver.archive_daily_snapshot({"recommendations": []}, "quick"))
    previous = canonical.read_bytes()

    def interrupt(payload, stream, **kwargs):
        stream.write("{")
        raise OSError("interrupted")

    monkeypatch.setattr(archiver.json, "dump", interrupt)
    with pytest.raises(OSError, match="interrupted"):
        archiver.archive_daily_snapshot({"recommendations": ["ABC"]}, "quick")
    assert canonical.read_bytes() == previous
    assert len(list((archive / "runs").iterdir())) == 1
    assert not list(archive.glob(".snapshot-*"))
