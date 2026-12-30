"""계정 안내가 판촉 문구가 아니라 기록 보존 계약을 설명하는지 검증한다."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_visit_rpc_uses_named_conflict_constraint() -> None:
    source = (ROOT / "supabase" / "migrations" / "034_fix_site_visit_rpc.sql").read_text(encoding="utf-8")
    assert "on conflict on constraint site_visit_days_pkey" in source.lower()
    assert "grant execute on function public.record_site_visit(text) to anon, authenticated" in source.lower()
