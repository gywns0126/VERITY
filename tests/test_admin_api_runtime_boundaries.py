"""Offline regressions for one-request budgets and KST visitor dates."""
import datetime as dt
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def adm(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "vercel-api/api/admin.py"
    spec = importlib.util.spec_from_file_location("admin_runtime_boundaries", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.requests.sessions.Session, "request", Mock(side_effect=AssertionError("network forbidden")))
    monkeypatch.setattr(module, "_sec_is_blocked", Mock(return_value=False))
    monkeypatch.setattr(module, "_sec_note_unauthorized", Mock())
    monkeypatch.setattr(module, "_read_body", lambda h: {})
    monkeypatch.setattr(module, "write_response", Mock())
    return module


def request(adm, endpoint, method="GET"):
    h = object.__new__(adm.handler)
    h.path = "/api/admin?type=" + endpoint
    h.headers = {}
    getattr(h, "do_" + method)()
    return adm.write_response.call_args.args[1:]


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_moderation_auth_runs_once_and_retains_elapsed_budget(adm, monkeypatch, method):
    clock = [100.0]
    monkeypatch.setattr(adm.time, "monotonic", lambda: clock[0])
    def authorize(headers, require_owner=False):
        assert require_owner is False
        clock[0] += 10
        return True, ""
    auth = Mock(side_effect=authorize)
    monkeypatch.setattr(adm, "authorize", auth)
    def route(h, received_method, body):
        assert received_method == method
        return {"_body": {"remaining": adm._t(10)}}
    monkeypatch.setattr(adm, "MOD_ROUTES", {"growth_stats": route})
    status, body = request(adm, "growth_stats", method)
    assert auth.call_count == 1
    assert status == 200
    assert body["remaining"] == pytest.approx(2)
    assert adm._sec_is_blocked.call_count == 1


def test_moderation_exhausted_auth_keeps_original_start(adm, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(adm.time, "monotonic", lambda: clock[0])
    def authorize(headers, require_owner=False):
        clock[0] += 11.5
        return True, ""
    monkeypatch.setattr(adm, "authorize", Mock(side_effect=authorize))
    monkeypatch.setattr(adm, "MOD_ROUTES", {"growth_stats": lambda *args: adm._t(10)})
    status, body = request(adm, "growth_stats")
    assert adm.authorize.call_count == 1
    assert status == 503
    assert body["stage"] == "growth_stats"
    assert body["spent_sec"] == 11.5


@pytest.mark.parametrize("endpoint,owner", [("growth_stats", False), ("brain_health", True)])
def test_denied_auth_cannot_reach_either_route(adm, monkeypatch, endpoint, owner):
    monkeypatch.setattr(adm, "authorize", Mock(return_value=(False, "denied")))
    route = Mock(side_effect=AssertionError("unauthorized dispatch"))
    monkeypatch.setattr(adm, "MOD_ROUTES", {"growth_stats": route})
    monkeypatch.setattr(adm, "ROUTES", {"brain_health": route})
    assert request(adm, endpoint)[0] == 401
    assert adm.authorize.call_count == 1
    assert adm.authorize.call_args.kwargs.get("require_owner", False) is owner
    route.assert_not_called()


@pytest.mark.parametrize("utc_hour,expected_day", [(14, "2026-11-28"), (15, "2026-11-29"), (23, "2026-11-29")])
def test_aware_visitor_window_uses_kst_midnight(adm, utc_hour, expected_day):
    now = dt.datetime(2026, 11, 28, utc_hour, 30, tzinfo=dt.timezone.utc)
    rows = [{"visitor_id": "fixture", "visit_date": expected_day, "visit_count": 1}]
    stats = adm._visit_stats_from_rows(rows, now)
    assert stats["today"] == 1
    assert stats["daily"][-1]["date"] == expected_day


def test_growth_query_and_result_share_kst_window_without_changing_signup_utc(adm, monkeypatch):
    now = dt.datetime(2026, 11, 28, 15, 30, tzinfo=dt.timezone.utc)
    class FixedDatetime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(dt, "datetime", FixedDatetime)
    monkeypatch.setattr(adm, "_svc_ready", lambda: True)
    monkeypatch.setattr(adm, "_svc_headers", lambda *args: {})
    monkeypatch.setattr(adm, "SUPABASE_URL", "https://fixture.invalid")
    visit_params = []
    def get(url, **kwargs):
        params = kwargs["params"]
        if url.endswith("/site_visit_days"):
            visit_params.append(params)
            return Mock(status_code=200, json=lambda: [
                {"visitor_id": "current", "visit_date": "2026-11-29", "visit_count": 1},
                {"visitor_id": "old", "visit_date": "2026-10-30", "visit_count": 1},
                {"visitor_id": "edge", "visit_date": "2026-10-31", "visit_count": 1},
            ])
        assert url.endswith(("/profiles", "/user_thesis"))
        return Mock(status_code=200, headers={"Content-Range": "0-0/0"}, json=lambda: [])
    monkeypatch.setattr(adm.requests, "get", get)
    result = adm.handle_growth_stats(None, "GET", {})
    assert visit_params[0]["visit_date"] == "gte.2026-10-31"
    stats = result["_body"]["visitors"]
    assert stats["today"] == 1
    assert stats["d30"] == 2
    assert stats["daily"][0]["date"] == "2026-10-31"
    assert result["_body"]["signups_daily"][-1]["date"] == "2026-11-28"
