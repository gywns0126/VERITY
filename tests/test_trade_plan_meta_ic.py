"""Regression coverage for the observed Spearman IC and its PDF consumer."""

import ast
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from api.observability import trade_plan_meta_validation as meta


def test_ic_tied_ranks_are_independent_of_row_order():
    scores = [1, 1, 2, 2, 3, 3]
    returns = [0, 0, 0, 2, 2, 2]
    order = [5, 2, 0, 4, 1, 3]

    assert meta._spearman_ic(scores, returns) == 0.816
    assert meta._spearman_ic([scores[i] for i in order], [returns[i] for i in order]) == 0.816
    assert meta._spearman_ic(scores, [-value for value in returns]) == -0.816


@pytest.mark.parametrize(("scores", "returns"), [
    ([1] * 5, [1, 2, 3, 4, 5]),
    ([1, 2, 3, 4, 5], [1] * 5),
    ([1, 2, 3, 4, 5, None], [1, 2, 3, 4, 5]),
    ([1, 2, 3, 4, None], [1, 2, 3, 4, 5]),
])
def test_ic_requires_aligned_samples_and_variation(scores, returns):
    assert meta._spearman_ic(scores, returns) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_ic_is_undefined_for_nonfinite_pairs(value):
    finite = [1, 2, 3, 4, 5, 6]
    contaminated = [1, 2, value, 4, 5, 6]

    assert meta._spearman_ic(contaminated, finite) is None
    assert meta._spearman_ic(finite, contaminated) is None


def test_ic_summary_and_pdf_preserve_ties_zero_and_unavailable(tmp_path):
    path = tmp_path / "followups.jsonl"
    rows = [
        {
            "suggested_at": "2026-01-02T00:00:00Z",
            "snapshot": {"multi_score": score, "sector": "fixture"},
            "followups": {
                "h5": {"return_pct": 1},
                "h14": {"return_pct": result},
                "h30": {"return_pct": int(score in (1, 4))},
            },
        }
        for score, result in [(0, 0), (1, 0), (2, 0), (3, 2), (4, 2), (5, 2), (None, 9)]
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    summary = meta.summarize(str(path))
    horizons = summary["horizon_summary"]
    assert horizons["h5"]["ic"] is None
    assert horizons["h14"]["n"] == 7
    assert horizons["h14"]["ic"] == 0.878
    assert horizons["h30"]["ic"] == 0.0

    # Run the unchanged renderer with stub PDF cells, without loading font or app configuration.
    source = Path(__file__).resolve().parents[1] / "api" / "reports" / "daily_admin_pdf.py"
    function = next(
        node for node in ast.parse(source.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and node.name == "_render_trade_plan_meta"
    )
    scope = {"VerityPDF": object, "Dict": dict, "Any": object}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), "exec"), scope)
    color = (0, 0, 0)
    pdf = Mock(WHITE=color, GRAY=color, GREEN=color, YELLOW=color, RED=color)
    scope["_render_trade_plan_meta"](pdf, {"trade_plan_meta": summary})

    cells = [call.args[2] for call in pdf.cell.call_args_list]
    assert cells[cells.index("h5") + 4] == "-"
    assert cells[cells.index("h14") + 4] == "+0.878"
    assert cells[cells.index("h30") + 4] == "+0.000"
