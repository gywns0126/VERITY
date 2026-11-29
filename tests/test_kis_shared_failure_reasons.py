"""Offline contract for issuance-path shared-token failures."""

from datetime import datetime, timedelta
import socket
import traceback
from unittest.mock import Mock

import pytest

from api.trading import kis_broker as kb


NOW = datetime(2026, 11, 29, 20, 0, tzinfo=kb.KST)
CANARY = "synthetic-private-diagnostic-canary"
APP_KEY = "synthetic-app-key"


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is not None else NOW.replace(tzinfo=None)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("KIS_SHARED_TOKEN", "1")
    monkeypatch.setenv("SUPABASE_URL", "unused-fixture-address")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", CANARY)
    monkeypatch.setattr(kb, "datetime", FrozenClock)
    for method in ("get", "post"):
        monkeypatch.setattr(kb.requests, method, Mock(side_effect=AssertionError("unexpected HTTP call")))
    monkeypatch.setattr(socket.socket, "connect", Mock(side_effect=AssertionError("unexpected socket")))
    monkeypatch.setattr(socket.socket, "connect_ex", Mock(side_effect=AssertionError("unexpected socket")))
    yield
    kb.requests.post.assert_not_called()
    socket.socket.connect.assert_not_called()
    socket.socket.connect_ex.assert_not_called()


def _row(**fields):
    return {
        "access_token": CANARY,
        "issued_at": (NOW - timedelta(hours=1)).isoformat(),
        "expires_at": (NOW + timedelta(hours=23)).isoformat(),
        "app_key_fp": kb._kis_app_key_fp(APP_KEY),
        **fields,
    }


def _assert_safe_error(reason, *, http_status=None):
    with pytest.raises(kb.KISSharedTokenReadError) as caught:
        kb._kis_load_shared_token(APP_KEY, fail_closed=True)
    error = caught.value
    assert isinstance(error, RuntimeError)
    assert error.reason == reason
    assert error.http_status == http_status
    assert str(error) == reason
    assert error.__cause__ is None
    assert error.__suppress_context__
    assert CANARY not in repr(error)
    assert CANARY not in "".join(traceback.format_exception(type(error), error, error.__traceback__))
    kb.requests.get.assert_called_once()


@pytest.mark.parametrize(("status", "safe_status"), [(403, 403), (503, 503), (True, None), ("403", None), (600, None)])
def test_http_failure_exposes_only_valid_http_status(monkeypatch, status, safe_status):
    response = Mock(status_code=status)
    response.raise_for_status.side_effect = kb.requests.HTTPError(CANARY, response=response)
    monkeypatch.setattr(kb.requests, "get", Mock(return_value=response))
    _assert_safe_error("http", http_status=safe_status)
    response.json.assert_not_called()


@pytest.mark.parametrize(("error_type", "reason"), [
    (kb.requests.ConnectionError, "connection"),
    (kb.requests.Timeout, "timeout"),
    (kb.requests.exceptions.ConnectTimeout, "timeout"),
    (RuntimeError, "unknown"),
])
def test_request_errors_are_distinct_and_never_retried(monkeypatch, error_type, reason):
    monkeypatch.setattr(kb.requests, "get", Mock(side_effect=error_type(CANARY)))
    _assert_safe_error(reason)


def test_invalid_json_does_not_leak_decode_exception(monkeypatch):
    response = Mock()
    response.json.side_effect = ValueError(CANARY)
    monkeypatch.setattr(kb.requests, "get", Mock(return_value=response))
    _assert_safe_error("invalid_json")


@pytest.mark.parametrize("rows", [None, {}, [None]])
def test_malformed_payload_is_not_an_empty_result(monkeypatch, rows):
    monkeypatch.setattr(kb.requests, "get", Mock(return_value=Mock(**{"json.return_value": rows})))
    _assert_safe_error("invalid_rows")


@pytest.mark.parametrize(("fields", "reason"), [
    ({"access_token": ""}, "incomplete_row"),
    ({"app_key_fp": ""}, "fingerprint_missing"),
    ({"app_key_fp": CANARY}, "fingerprint_mismatch"),
    ({"issued_at": CANARY}, "issued_time_invalid"),
    ({"issued_at": NOW.replace(tzinfo=None).isoformat()}, "issued_time_invalid"),
    ({"expires_at": CANARY}, "expiry_time_invalid"),
    ({"expires_at": NOW.replace(tzinfo=None).isoformat()}, "expiry_time_invalid"),
    ({"expires_at": NOW.isoformat()}, "expired_inside_guard"),
])
def test_strict_row_shape_and_24_hour_guard(monkeypatch, fields, reason):
    monkeypatch.setattr(kb.requests, "get", Mock(return_value=Mock(**{"json.return_value": [_row(**fields)]})))
    _assert_safe_error(reason)


@pytest.mark.parametrize("rows", [
    [],
    [_row(issued_at=(NOW - timedelta(hours=24)).isoformat(), expires_at=NOW.isoformat())],
])
def test_empty_and_expired_after_guard_remain_none(monkeypatch, rows):
    monkeypatch.setattr(kb.requests, "get", Mock(return_value=Mock(**{"json.return_value": rows})))
    assert kb._kis_load_shared_token(APP_KEY, fail_closed=True) is None
    kb.requests.get.assert_called_once()


def test_read_only_fallback_logs_only_sanitized_reason(monkeypatch, caplog):
    monkeypatch.setattr(kb.requests, "get", Mock(side_effect=kb.requests.Timeout(CANARY)))
    assert kb._kis_load_shared_token(APP_KEY) is None
    assert "timeout" in caplog.text
    assert CANARY not in caplog.text
    kb.requests.get.assert_called_once()


def test_constructor_rejects_unlisted_reason_and_non_http_status():
    error = kb.KISSharedTokenReadError(CANARY, 403)
    assert str(error) == "unknown"
    assert error.http_status is None
    assert kb.KISSharedTokenReadError("connection", 403).http_status is None


def test_issuer_preserves_typed_error_without_cache_reload_or_issuance(monkeypatch):
    broker = kb.KISBroker.__new__(kb.KISBroker)
    broker._cache_only = False
    broker.broker_slug = "operator"
    broker.app_key = APP_KEY
    broker._load_cached_token = Mock()
    broker._request_new_token = Mock()
    monkeypatch.setattr(kb.requests, "get", Mock(side_effect=kb.requests.Timeout(CANARY)))
    with pytest.raises(kb.KISSharedTokenReadError) as caught:
        broker.authenticate(force_refresh=True)
    assert caught.value.reason == "timeout"
    assert broker._last_auth_issued is False
    broker._load_cached_token.assert_not_called()
    broker._request_new_token.assert_not_called()
    kb.requests.get.assert_called_once()
