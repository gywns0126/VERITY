import json

import pytest

from scripts import system_map


@pytest.mark.parametrize(("counts", "expected"), [
    ([], None),
    ([10, 0], 0),
    ([10, None], None),
    ([10, False], None),
    ([0, 72], 72),
])
def test_latest_floor_count_preserves_zero_and_unknown(monkeypatch, tmp_path, counts, expected):
    monkeypatch.setattr(system_map, "REPO_ROOT", str(tmp_path))
    monkeypatch.setattr(system_map, "_git_files", lambda *patterns: [])
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    rows = [{"step": "c_gate_prep", "input_n": n} for n in counts]
    rows.append({"step": "other", "input_n": 99})
    (data / "wide_scan_log.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    funnel = system_map.build_map()["funnel"]
    assert funnel["investable_real"] == expected
    assert funnel["stages"] == [expected, 300, 100, 25]
    assert f"~{expected if expected is not None else '?'} →" in funnel["status"]
