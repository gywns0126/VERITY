"""A scoring pass must preserve a damaged input for recovery."""
import json

import pytest

from api.intelligence import prediction_scoring


@pytest.mark.parametrize("bad_line", ['{"pred_id":', 'null', '[]'])
def test_damaged_trail_is_not_partially_scored(tmp_path, monkeypatch, bad_line):
    trail = tmp_path / "predictions.jsonl"
    history = tmp_path / "scores.jsonl"
    valid = {"target_type": "stock", "target": "TEST", "direction": "up",
             "horizon": "short", "created_at": "2020-01-01", "eval_date": "2020-01-02"}
    source = (json.dumps(valid) + "\n" + bad_line + "\n").encode()
    trail.write_bytes(source)
    history.write_bytes(b'{"previous":true}\n')
    monkeypatch.setattr(prediction_scoring, "list_available_dates", lambda: [])
    monkeypatch.setattr(prediction_scoring, "_realized_stock_return", lambda *args: 2.0)

    with pytest.raises(ValueError, match="predictions.jsonl:2"):
        prediction_scoring.score_predictions(str(trail), str(history))

    assert trail.read_bytes() == source
    assert history.read_bytes() == b'{"previous":true}\n'
