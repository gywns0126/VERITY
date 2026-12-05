import base64
import json
import subprocess
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from api.trading import kis_operator_rotation as rotation
from api.trading import kis_issuance_reservation as reservation


def response(status, data=None):
    return SimpleNamespace(status_code=status, json=Mock(return_value=data))


@pytest.fixture
def handoff(tmp_path, monkeypatch):
    monkeypatch.setattr(rotation, "reserve_issuance", lambda slug: nullcontext())
    lock = tmp_path / "operator-rotation" / ".kis_issued_date.txt"
    lock.parent.mkdir()
    monkeypatch.setattr(rotation, "LOCK", lock)
    now = datetime.now(rotation.KST).replace(microsecond=0)
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(rotation, "datetime", FixedClock)
    previous = now - timedelta(days=2)
    lock.write_text(previous.isoformat())
    env = {
        "KIS_APP_KEY": "current-key",
        "KIS_APP_SECRET": "current-secret",
        "SUPABASE_SERVICE_ROLE_KEY": "store-secret",
        "SUPABASE_URL": "https://example.supabase.co",
        "KIS_OPENAPI_BASE_URL": rotation._PROD_URL,
        "KIS_OPERATOR_PREVIOUS_LOCK": previous.isoformat(),
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ATTEMPT": "1",
        "ROTATION_GITHUB_TOKEN": "repo-secret",
        "GITHUB_OUTPUT": str(tmp_path / "results"),
    }
    old_row = {
        "app_key_fp": "123456789abc",
        "issued_at": previous.isoformat(),
        "expires_at": (previous + timedelta(days=1)).isoformat(),
        "updated_at": (previous + timedelta(seconds=1)).isoformat(),
    }
    next_expiry = now + timedelta(days=1)
    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response(200, {"content": base64.b64encode(previous.isoformat().encode()).decode()}),
        response(200, [old_row]),
        requests.Timeout,
    ]
    session.post.side_effect = [
        response(201),
        response(200, {"access_token": "provider-token", "access_token_token_expired":
                       next_expiry.strftime("%Y-%m-%d %H:%M:%S")}),
    ]
    session.patch.return_value = response(200, [{
        "app_key_fp": rotation._kis_app_key_fp(env["KIS_APP_KEY"]),
        "issued_at": now.isoformat(), "expires_at": next_expiry.isoformat(),
    }])
    return session, env, old_row, now


def test_rotates_once_and_conditions_the_replacement(handoff, capsys):
    session, env, old, now = handoff
    rotation.rotate(session, env)
    assert [call[0] for call in session.mock_calls] == ["get", "get", "post", "post", "patch", "get"]
    tag, provider = session.post.call_args_list
    assert tag.args[0].endswith("/git/refs")
    assert tag.kwargs["json"]["ref"].startswith("refs/tags/kis-operator-rotation-")
    assert provider.args[0] == f"{rotation._PROD_URL}/oauth2/tokenP"
    assert provider.kwargs["allow_redirects"] is False
    assert rotation.LOCK.read_text().strip() == now.isoformat()
    filters = session.patch.call_args.kwargs["params"]
    assert filters["id"] == "eq.kis_rest"
    for field, value in old.items():
        assert filters[field] == f"eq.{value}"
    assert "access_token" not in filters["select"]
    logs = capsys.readouterr().out
    assert "shared_row=rotated" in logs
    assert not any(value in logs for value in ("provider-token", "current-key", old["app_key_fp"]))


@pytest.mark.parametrize("problem", ["wrong_ref", "rerun", "wrong_host", "changed_lock",
                                     "valid_old_token", "recent_issuance", "already_bound", "store_unavailable"])
def test_preflight_refuses_before_attempt(handoff, problem):
    session, env, old, now = handoff
    if problem == "wrong_ref":
        env["GITHUB_REF"] = "refs/heads/example"
    elif problem == "rerun":
        env["GITHUB_RUN_ATTEMPT"] = "2"
    elif problem == "wrong_host":
        env["KIS_OPENAPI_BASE_URL"] = "https://different.example"
    elif problem == "changed_lock":
        env["KIS_OPERATOR_PREVIOUS_LOCK"] = (now - timedelta(days=5)).isoformat()
    elif problem == "valid_old_token":
        old["expires_at"] = (now + timedelta(hours=1)).isoformat()
    elif problem == "recent_issuance":
        old["issued_at"] = (now - timedelta(minutes=2)).isoformat()
        old["expires_at"] = (now - timedelta(minutes=1)).isoformat()
        old["updated_at"] = now.isoformat()
    elif problem == "already_bound":
        old["app_key_fp"] = rotation._kis_app_key_fp(env["KIS_APP_KEY"])
    else:
        session.get.side_effect = [next(session.get.side_effect), response(503)]
    with pytest.raises(rotation.RotationStopped):
        rotation.rotate(session, env)
    session.post.assert_not_called()
    session.patch.assert_not_called()


@pytest.mark.parametrize("duplicate", [True, False])
def test_reservation_prevents_retry_after_unknown_response(handoff, duplicate):
    session, env, _, _ = handoff
    session.post.side_effect = [response(422 if duplicate else 201), requests.Timeout]
    with pytest.raises(rotation.RotationStopped):
        rotation.rotate(session, env)
    assert session.post.call_count == (1 if duplicate else 2)
    session.patch.assert_not_called()


def test_retains_new_issuance_lock_on_compare_and_set_conflict(handoff):
    session, env, _, now = handoff
    session.patch.return_value = response(200, [])
    with pytest.raises(rotation.RotationStopped, match="publication_unconfirmed"):
        rotation.rotate(session, env)
    assert rotation.LOCK.read_text().strip() == now.isoformat()
    assert rotation.Path(env["GITHUB_OUTPUT"]).read_text() == "issued_count=1\n"
    assert session.post.call_count == 2

def test_earlier_provider_expiry_does_not_shorten_the_guard(handoff):
    session, env, _, now = handoff
    expiry = now + timedelta(hours=20)
    session.post.side_effect = [
        response(201),
        response(200, {"access_token": "provider-token", "access_token_token_expired":
                       expiry.strftime("%Y-%m-%d %H:%M:%S")}),
    ]
    session.patch.return_value = response(200, [{
        "app_key_fp": rotation._kis_app_key_fp(env["KIS_APP_KEY"]),
        "issued_at": now.isoformat(), "expires_at": expiry.isoformat(),
    }])
    rotation.rotate(session, env)
    assert rotation.LOCK.read_text().strip() == now.isoformat()
    assert session.patch.call_args.kwargs["json"]["issued_at"] == now.isoformat()

@pytest.mark.parametrize("same", [True, False])
def test_consumer_binding_only_reads_the_runtime_status(handoff, same):
    session, env, old, _ = handoff
    expected = rotation._kis_app_key_fp(env["KIS_APP_KEY"])
    actual = expected if same else old["app_key_fp"]
    session.get.side_effect = None
    session.get.return_value = response(200, {"kis_rest_token": {"app_key_fp": actual}})
    assert rotation.consumer_binding(session, expected) == ("match" if same else "mismatch")
    assert "headers" not in session.get.call_args.kwargs
    session.post.assert_not_called()


@pytest.fixture
def local_issuer(handoff, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    upstream = tmp_path / "local.git"
    runner = tmp_path / "runner"
    subprocess.run(["git", "init", "--bare", str(upstream)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(upstream), str(runner)], check=True, capture_output=True)
    monkeypatch.chdir(runner)
    monkeypatch.setattr(rotation, "reserve_issuance", reservation.reserve_issuance)
    return handoff


def test_reservation_commits_skip_both_vercel_projects(local_issuer, tmp_path):
    with reservation.reserve_issuance("operator"):
        pass

    ref = "refs/heads/verity-kis-issuer/operator"
    git = ["git", "--git-dir", str(tmp_path / "local.git"), "show"]
    for commit, status in [(ref + "^", "pending"), (ref, "confirmed")]:
        state = json.loads(subprocess.check_output([*git, f"{commit}:reservation.json"]))
        assert state["status"] == status
        for project in ("vercel-api", "operator-web"):
            config = json.loads(subprocess.check_output([*git, f"{commit}:{project}/vercel.json"]))
            assert config["git"]["deploymentEnabled"] is False


@pytest.mark.parametrize("state", ["pending", "confirmed"])
def test_rotation_cannot_issue_over_regular_issuer(local_issuer, state):
    session, env, *_ = local_issuer
    if state == "confirmed":
        with reservation.reserve_issuance("operator"):
            pass
    else:
        with pytest.raises(TimeoutError), reservation.reserve_issuance("operator"):
            raise TimeoutError
    with pytest.raises(reservation.IssuanceReservationError):
        rotation.rotate(session, env)
    session.post.assert_not_called()
    session.patch.assert_not_called()


def test_unconfirmed_rotation_prevents_regular_or_backup_request(local_issuer):
    session, env, *_ = local_issuer
    session.post.side_effect = [response(201), requests.Timeout()]
    with pytest.raises(rotation.RotationStopped, match="provider_unconfirmed"):
        rotation.rotate(session, env)
    assert sum(call.args[0].endswith("/oauth2/tokenP") for call in session.post.call_args_list) == 1
    with pytest.raises(reservation.IssuanceReservationError, match="미확인"):
        with reservation.reserve_issuance("operator"):
            pytest.fail("attempted another provider request")
    session.patch.assert_not_called()
