"""Editorial dates must not rewrite audit time or promote notices implicitly."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from tests.test_site_notice_contract import admin, editorial_module, response


def test_display_date_is_independent_and_partial_edit_preserves_metadata(admin):
    assert admin._notice_payload({"display_date": "2026-09-14", "created_at": "2026-09-14", "updated_at": "2026-09-14"}) == {"display_date": "2026-09-14"}
    assert admin._notice_payload({"title": "changed"}) == {"title": "changed"}
    assert admin._notice_payload({"display_date": ""}) == {"display_date": None}


@pytest.mark.parametrize("payload", [
    {"display_date": "2026-02-30"}, {"display_date": "2026-09-14T00:00:00Z"},
    {"home_visible": "false"}, {"related_tickers": ["AAPL),is_active.eq.false"]},
    {"related_tickers": "AAPL"}, {"related_topics": ["invented"]},
])
def test_invalid_metadata_never_reaches_a_write(admin, monkeypatch, payload):
    post = Mock()
    monkeypatch.setattr(admin.requests, "post", post)
    result = admin.handle_notices(SimpleNamespace(), "POST", {"title": "Notice", **payload})
    assert result["_status"] == 400
    post.assert_not_called()


def test_old_editorial_schema_does_not_break_admin(admin, monkeypatch):
    replies = [response(400, {"code": "42703", "message": "display_date missing"}), response(200, [{"id": "existing"}])]
    monkeypatch.setattr(admin.requests, "get", Mock(side_effect=replies))
    result = admin.handle_notices(SimpleNamespace(path="/api/admin?type=notices"), "GET", {})
    assert result["_status"] == 200
    assert result["_body"]["editorial_ready"] is False
    assert result["_body"]["items"] == [{"id": "existing"}]
