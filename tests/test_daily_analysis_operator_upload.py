from pathlib import Path

import yaml

from scripts.upload_operator_data_to_supabase import UPLOADS


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "daily_analysis.yml"


def _steps() -> list[dict]:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return doc["jobs"]["analyze"]["steps"]


def test_quick_keeps_paper_records_without_downloading_private_portfolio():
    steps = _steps()
    names = [step.get("name") for step in steps]
    analysis_i = names.index("Run analysis")
    promote_i = names.index("Promote paper summary to operator portfolio")
    private_i = names.index("Private data sync (Tranche B)")
    commit_i = names.index("Commit & push results")
    publish_i = names.index("Publish hot data to VERITY-data")

    assert analysis_i < promote_i < private_i < commit_i < publish_i
    promote = steps[promote_i]
    assert "git diff --quiet -- data/portfolio.dev.json" in promote["run"]
    assert "python scripts/promote_exec_paper_to_portfolio.py" in promote["run"]
    assert 'grep -qx "exec paper promote: 1/1"' in promote["run"]
    # 2026-12-30: 읽는 화면이 없는데 실행마다 약 16MB 를 두 번 내려받던 단계. 되살아나면 전송 한도를 넘긴다.
    assert not any("upload_operator_data_to_supabase.py" in (step.get("run") or "") for step in steps)


def test_portfolio_full_selector_matches_one_private_object_only():
    selected = [
        item
        for item in UPLOADS
        if "portfolio_full" in item[0] or "portfolio_full" in item[1]
    ]
    assert selected == [
        ("data/portfolio.json", "_operator/portfolio_full.json", "application/json")
    ]


def test_full_and_quick_portfolio_writers_remain_serialized_without_cancellation():
    quick = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    full = yaml.safe_load((WORKFLOW.parent / "daily_analysis_full.yml").read_text(encoding="utf-8"))
    assert quick["concurrency"] == full["jobs"]["analyze"]["concurrency"] == {
        "group": "verity-data-write", "cancel-in-progress": False,
    }
