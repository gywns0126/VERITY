from __future__ import annotations

from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "037_community_support.sql"


def test_migration_enforces_private_feedback_and_answered_public_rls():
    sql = MIGRATION.read_text()
    assert "community_support_feedback_private" in sql
    assert "kind = 'question' OR publish_consent = false" in sql
    assert "cs_select_public_answered" in sql
    assert "status = 'answered'" in sql
    assert "UPDATE 정책 없음" in sql
    assert "DROP POLICY" not in sql
    assert "DROP TRIGGER" not in sql
