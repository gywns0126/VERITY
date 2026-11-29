from __future__ import annotations

import importlib.util
from unittest.mock import Mock, patch
from pathlib import Path
import sys
import types


ROOT = Path(__file__).resolve().parents[1]
API = ROOT / "vercel-api" / "api" / "support.py"
MIGRATION = ROOT / "supabase" / "migrations" / "037_community_support.sql"
COMMUNITY = ROOT / "framer-components" / "public-probe" / "PublicCommunityPage.tsx"
ADMIN = ROOT / "framer-components" / "pages" / "admin" / "NoticeAdminCard.tsx"


def _load_support():
    fake = types.ModuleType("api.supabase_client")
    fake.is_configured = lambda: True
    fake.verify_jwt = lambda _token: "user-1"
    fake.select = lambda *_args, **_kwargs: []
    fake.insert = lambda _table, data, **_kwargs: {"id": "s1", **data}
    fake.delete = lambda *_args, **_kwargs: None
    import api
    spec = importlib.util.spec_from_file_location("community_support_api", API)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    with patch.object(api, "supabase_client", fake, create=True), patch.dict(sys.modules, {"api.supabase_client": fake}):
        spec.loader.exec_module(module)
    return module


def test_new_payload_forces_feedback_private_and_ignores_admin_fields():
    support = _load_support()
    payload, error = support._new_payload(
        "user-1",
        {
            "kind": "feedback",
            "title": "기능 의견",
            "body": "이 기능이 필요해요",
            "publish_consent": True,
            "status": "answered",
            "answer": "client answer",
            "hidden": True,
            "user_id": "other-user",
        },
    )
    assert error is None
    assert payload == {
        "user_id": "user-1",
        "kind": "feedback",
        "title": "기능 의견",
        "body": "이 기능이 필요해요",
        "publish_consent": False,
        "status": "open",
    }


def test_public_item_has_no_identity_or_admin_fields():
    support = _load_support()
    item = support._public_item(
        {
            "id": "s1",
            "user_id": "secret-user",
            "title": "질문",
            "body": "내용",
            "answer": "답변",
            "answered_at": "2026-09-05T00:00:00Z",
            "created_at": "2026-09-04T00:00:00Z",
            "hidden": False,
        }
    )
    assert set(item) == {"id", "title", "body", "answer", "answered_at", "created_at"}


def test_migration_enforces_private_feedback_and_answered_public_rls():
    sql = MIGRATION.read_text()
    assert "community_support_feedback_private" in sql
    assert "kind = 'question' OR publish_consent = false" in sql
    assert "cs_select_public_answered" in sql
    assert "status = 'answered'" in sql
    assert "UPDATE 정책 없음" in sql
    assert "DROP POLICY" not in sql
    assert "DROP TRIGGER" not in sql


def test_framer_surfaces_declare_three_main_tabs_and_both_support_consumers():
    community = COMMUNITY.read_text()
    admin = ADMIN.read_text()
    assert '"커뮤니티"' in community
    assert '"공지·Q&A"' in community
    assert '"내 관점"' in community
    assert "/api/support" in community
    assert "/api/thesis" in community
    assert "/api/support?admin=1" in admin


def test_admin_update_requires_an_affected_row_before_logging_success(monkeypatch):
    support = _load_support()
    request = types.SimpleNamespace(path="/api/support?admin=1", headers={})
    actor = {"id": "moderator-id"}
    monkeypatch.setattr(support, "_admin_identity", lambda _token: actor)
    monkeypatch.setattr(support, "_service_ready", lambda: True)
    monkeypatch.setattr(support, "_body", lambda _request: {"id": "item-id", "action": "close"})
    monkeypatch.setattr(support, "_json", lambda _request, body, status=200: (status, body))
    audit = Mock()
    response = Mock()
    update = Mock(return_value=response)
    monkeypatch.setattr(support, "_audit", audit)
    monkeypatch.setattr(support.requests, "patch", update)

    response.json.return_value = []
    status, body = support.handler.do_POST(request)
    assert status == 404 and set(body) == {"error"} and "item-id" not in body["error"]
    audit.assert_not_called()
    update.assert_called_once()
    assert update.call_args.kwargs["headers"]["Prefer"] == "return=representation"
    assert update.call_args.kwargs["params"]["id"] == "eq.item-id"
    assert not {"user_id", "answered_by"} & set(update.call_args.kwargs["params"]["select"].split(","))

    response.json.return_value = {}
    status, body = support.handler.do_POST(request)
    assert status == 500 and set(body) == {"error"}
    audit.assert_not_called()

    update.reset_mock()
    response.json.return_value = [{"id": "item-id", "status": "closed", "hidden": False,
                                   "user_id": "author-id", "answered_by": "moderator-id"}]
    status, body = support.handler.do_POST(request)
    assert status == 200 and body == {"id": "item-id", "status": "closed", "hidden": False}
    update.assert_called_once()
    audit.assert_called_once_with(actor, "support_close", "item-id", {"fields": ["status"]})
