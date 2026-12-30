"""Local-only contract tests for the private member map API and validator."""
from pathlib import Path
import pytest


ROOT = Path(__file__).resolve().parents[1]

def test_migration_contains_rls_rpc_lock_and_validation_guards():
    sql = (ROOT / "supabase/migrations/2026092701_member_map_state.sql").read_text()
    assert "jsonb_object_length" not in sql
    assert "FROM jsonb_object_keys(v_layout->'marks')" in sql
    assert "jsonb_typeof(v_anchor->'kind') <> 'string'" in sql
    assert "read_revision" in sql and "'inbox','later','irrelevant'" in sql
    assert "USING (auth.uid() = user_id)" in sql
    assert "SET search_path = ''" in sql
    assert "FROM PUBLIC, anon, service_role" in sql
    assert "pg_advisory_xact_lock" in sql
    assert "v_current_revision IS DISTINCT FROM p_expected_revision" in sql
    assert "public_event_cursor_at" in sql
