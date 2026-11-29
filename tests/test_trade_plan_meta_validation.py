"""Synthetic followups for the entry-candidate metadata producer."""

import json

from api.observability import trade_plan_meta_validation as meta


def _row(*, closed=False, score=50, **returns):
    return {
        "suggested_at": "2026-01-02T00:00:00Z",
        "closed_at": "2026-01-04T00:00:00Z" if closed else None,
        "snapshot": {"sector": "fixture", "multi_score": score, "rsi": score},
        "followups": {horizon: {"return_pct": value} for horizon, value in returns.items()},
    }


def _summarize(tmp_path, rows):
    path = tmp_path / "followups.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return meta.summarize(str(path))


def test_h14_only_keeps_zero_in_completed_sample(tmp_path):
    values = [0, 0, 0, -1, 3]
    summary = _summarize(tmp_path, [_row(h14=value) for value in values])

    h14 = summary["horizon_summary"]["h14"]
    assert (h14["n"], h14["hit_rate_pct"], h14["median_return_pct"]) == (5, 20, 0)
    assert summary["sample_size"] == {
        "total": 5, "open": 5, "closed": 0,
        "with_h5": 0, "with_h14": 5, "with_h30": 0, "min_for_decompose": 30,
    }
    assert summary["sector_breakdown"] == {
        "fixture": {"n": 5, "hit_rate_pct": 20, "median_return_pct": 0},
    }
    assert summary["feature_decomposition"] == {
        "status": "insufficient_data", "n": 5, "need_more_rows": 25,
    }
    assert summary["verdict_strength"] == {"status": "insufficient_data", "n": 5}
    assert summary["timeseries_baseline"]["windows"]["first_30d"] == {
        "n": 5, "hit_rate_pct": 20, "median_return_pct": 0,
    }


def test_single_h30_followup_does_not_interrupt_summary(tmp_path):
    summary = _summarize(tmp_path, [_row(closed=True, h30=1)])

    assert summary["status"] == "insufficient_data"
    assert summary["horizon_summary"]["h14"]["n"] == 0
    assert summary["horizon_summary"]["h30"]["median_return_pct"] == 1
    assert summary["sector_breakdown"] == {}


def test_h30_only_attaches_and_preserves_labeled_h30_summary(tmp_path, monkeypatch):
    path = tmp_path / "followups.jsonl"
    returns = [0] * 15 + [2] * 15
    rows = [_row(closed=True, score=idx, h30=value) for idx, value in enumerate(returns)]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    output = tmp_path / "meta.json"
    persist = meta.persist
    monkeypatch.setattr(meta, "persist", lambda data: persist(data, str(output)))
    portfolio = {}

    summary = meta.summarize_and_attach(portfolio, str(path))

    assert portfolio["trade_plan_meta"] == summary == json.loads(output.read_text(encoding="utf-8"))
    assert summary["status"] == "active"
    assert summary["sample_size"] == {
        "total": 30, "open": 0, "closed": 30,
        "with_h5": 0, "with_h14": 0, "with_h30": 30, "min_for_decompose": 30,
    }
    assert summary["horizon_summary"]["h14"] == {
        "horizon_days": 14, "n": 0, "hit_rate_pct": None, "median_return_pct": None, "ic": None,
    }
    assert summary["horizon_summary"]["h30"] == {
        "horizon_days": 30, "n": 30, "hit_rate_pct": 50,
        "median_return_pct": 1, "mean_return_pct": 1, "ic": 1,
    }
    assert summary["feature_decomposition"] == {"status": "insufficient_data", "n": 0}
    assert summary["sector_breakdown"] == {}
    assert summary["verdict_strength"] == {"status": "insufficient_data", "n": 0}
    assert summary["timeseries_baseline"]["windows"]["first_30d"] == {
        "n": 0, "hit_rate_pct": None, "median_return_pct": None,
    }


def test_mixed_horizons_keep_independent_cohorts(tmp_path):
    rows = [_row(h14=v) for v in [0, 0, 0, -1]]
    rows += [_row(h14=3, h30=-4), _row(closed=True, h30=10), _row()]
    summary = _summarize(tmp_path, rows)

    assert summary["sample_size"] == {
        "total": 7, "open": 6, "closed": 1,
        "with_h5": 0, "with_h14": 5, "with_h30": 2, "min_for_decompose": 30,
    }
    h14 = summary["horizon_summary"]["h14"]
    h30 = summary["horizon_summary"]["h30"]
    assert (h14["n"], h14["hit_rate_pct"], h14["median_return_pct"]) == (5, 20, 0)
    assert (h30["n"], h30["hit_rate_pct"], h30["median_return_pct"]) == (2, 50, 3)
    assert summary["sector_breakdown"] == {
        "fixture": {"n": 5, "hit_rate_pct": 20, "median_return_pct": 0},
    }
    assert summary["feature_decomposition"]["n"] == 5
    assert summary["verdict_strength"]["n"] == 5
    assert summary["timeseries_baseline"]["windows"]["first_30d"]["n"] == 5


def test_empty_followup_log_keeps_empty_status(tmp_path):
    summary = _summarize(tmp_path, [])

    assert summary["status"] == "empty"
    assert summary["sample_size"] == {"total": 0, "open": 0, "closed": 0}
    assert "horizon_summary" not in summary
