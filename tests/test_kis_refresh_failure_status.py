"""Primary refresh status after local-only lock persistence; no real broker calls."""
import subprocess
from datetime import datetime, timezone

import pytest

from tests.test_kis_workflow_lock_persistence import (
    NEW_MARKER, OPERATOR_LOCK, ROOT_MARKER, _issue_outputs, _step, _workflow, repos,
)
from api.trading import kis_issuance_reservation as reservation


SENTINEL = "synthetic-private-diagnostic-never-print"


@pytest.mark.parametrize("status", ["confirmed", "pending"])
def test_only_confirmed_recent_reservation_has_normal_skip_type(monkeypatch, status):
    monkeypatch.setattr(reservation, "_current", lambda ref: (
        "synthetic-ref", {"status": status, "recorded_at": datetime.now(timezone.utc)},
    ))
    monkeypatch.setattr(reservation, "_advance", lambda *a: pytest.fail("must not acquire reservation"))
    with pytest.raises(reservation.IssuanceReservationError) as caught:
        with reservation.reserve_issuance("operator"):
            pytest.fail("must not call issuer")
    assert isinstance(caught.value, reservation.IssuanceWithinInterval) == (status == "confirmed")


def install_faults(primary):
    path = primary / "api/trading/kis_broker.py"
    source = path.read_text().replace("class KISBroker:", "class BaseKISBroker:")
    path.write_text(source + f'''
import logging
import sys
import json

class KISBroker(BaseKISBroker):
    def __init__(self, broker="operator"):
        print({SENTINEL!r}, file=sys.stderr)
        super().__init__(broker)
        self.mode = os.environ.get("FIXTURE_MODE") if broker == os.environ.get("FIXTURE_FAIL_SLUG", "operator") else "normal"
        if self.mode == "unconfigured":
            self.is_configured = False

    def _is_recently_issued(self, hours):
        assert hours == 24
        return self.mode == "guard" or super()._is_recently_issued(hours)

    def authenticate(self, force_refresh):
        print({SENTINEL!r})
        logging.getLogger("fixture").error({SENTINEL!r})
        if self.mode == "unsafe_reason":
            class UnsafeError(RuntimeError):
                @property
                def reason(self):
                    raise ValueError({SENTINEL!r})
            raise UnsafeError({SENTINEL!r})
        if self.mode == "reason_subclass":
            class UnsafeReason(str):
                def __format__(self, spec):
                    return {SENTINEL!r}
            error = RuntimeError({SENTINEL!r})
            error.reason = UnsafeReason("http")
            raise error
        if self.mode == "shared":
            error = RuntimeError({SENTINEL!r})
            error.reason = os.environ.get("FIXTURE_SHARED_REASON")
            error.http_status = json.loads(os.environ.get("FIXTURE_HTTP_STATUS", "null"))
            raise error
        if self.mode == "fail":
            raise RuntimeError({SENTINEL!r})
        if self.mode == "reservation_fail":
            raise reservation.IssuanceReservationError({SENTINEL!r})
        if self.mode == "reservation_guard":
            raise reservation.IssuanceWithinInterval({SENTINEL!r})
        if self.mode == "reuse":
            return "synthetic-reused-token"
        result = super().authenticate(force_refresh)
        if self.mode == "after_issue":
            raise RuntimeError({SENTINEL!r})
        return result
''')


def final_status(primary, env, outputs):
    steps = _workflow("kis_token_refresh")["jobs"]["refresh"]["steps"]
    final = next(s for s in steps if s["name"] == "Check KIS refresh result")
    assert "always()" in final["if"] and "steps.refresh.outcome == 'success'" in final["if"]
    assert final["env"]["FAILED_COUNT"] == "${{ steps.refresh.outputs.failed_count }}"
    persist_index = next(i for i, s in enumerate(steps) if s["name"] == "daily lock 파일 commit & push")
    assert persist_index < steps.index(final) == len(steps) - 1
    return subprocess.run(["bash", "-e", "-c", final["run"]], cwd=primary,
                          env={**env, **outputs}, text=True, capture_output=True, timeout=10)


@pytest.mark.parametrize("mode", ["guard", "unconfigured", "reuse", "reservation_guard"])
def test_normal_nonissuance_remains_success(repos, mode):
    primary, _, remote, git, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE=mode)
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["ISSUED_COUNT"] == outputs["FAILED_COUNT"] == "0"
    assert SENTINEL not in issue.stdout + issue.stderr
    assert not (primary / ".fixture-events").exists()
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert final_status(primary, env, outputs).returncode == 0
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER


@pytest.mark.parametrize("mode", ["fail", "reservation_fail"])
def test_issuance_failure_is_not_reported_as_success(repos, mode):
    primary, _, remote, git, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE=mode)
    assert issue.returncode == 0  # Defer failure so issued accounts can persist locks.
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == "1" and outputs["ISSUED_COUNT"] == "0"
    assert SENTINEL not in issue.stdout + issue.stderr
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert final_status(primary, env, outputs).returncode == 1
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER


def test_successful_account_lock_is_pushed_before_other_account_failure(repos):
    primary, _, remote, git, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE="fail", BROKER_SLUGS="operator,friend")
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == outputs["ISSUED_COUNT"] == "1"
    assert outputs["ISSUED_LOCKS"] == "data/.kis_issued_date__friend.txt"
    assert SENTINEL not in issue.stdout + issue.stderr
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert git(remote, "show", "main:data/.kis_issued_date__friend.txt") == NEW_MARKER
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER
    assert final_status(primary, env, outputs).returncode == 1


def test_post_issuance_exception_preserves_both_issue_and_failure(repos):
    primary, _, remote, git, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE="after_issue")
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == outputs["ISSUED_COUNT"] == "1"
    assert SENTINEL not in issue.stdout + issue.stderr
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == NEW_MARKER
    assert final_status(primary, env, outputs).returncode == 1


def test_unconfigured_optional_account_ignores_dormant_bad_lock(repos):
    primary, _, _, git, env = repos
    install_faults(primary)
    lock = "data/.kis_issued_date__friend.txt"
    (primary / lock).write_text("synthetic-invalid-date")
    git(primary, "add", lock)
    git(primary, "commit", "-m", "fixture dormant optional marker")
    git(primary, "push", "origin", "main")
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE="unconfigured",
                  FIXTURE_FAIL_SLUG="friend", BROKER_SLUGS="operator,friend")
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == "0" and outputs["ISSUED_COUNT"] == "1"
    assert (primary / ".fixture-events").read_text().splitlines() == ["operator"]
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert final_status(primary, env, outputs).returncode == 0


@pytest.mark.parametrize("count", ["", "not-a-count"])
def test_missing_final_status_is_not_silent_success(repos, count):
    primary, _, _, _, env = repos
    assert final_status(primary, env, {"FAILED_COUNT": count}).returncode == 1


@pytest.mark.parametrize("reason,status,expected", [
    ("http", "403", "shared_http_403"),
    ("issued_time_invalid", "null", "shared_issued_time_invalid"),
    ("fingerprint_mismatch", "null", "shared_fingerprint_mismatch"),
    (SENTINEL, "null", "authentication_failed"),
    ("http", '"' + SENTINEL + '"', "shared_http"),
])
def test_only_safe_shared_reason_reaches_final_failure(repos, reason, status, expected):
    primary, _, _, _, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE="shared",
                  FIXTURE_SHARED_REASON=reason, FIXTURE_HTTP_STATUS=status)
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == "1" and outputs["FAILURE_REASONS"] == expected
    final = final_status(primary, env, outputs)
    assert final.returncode == 1 and expected in final.stdout
    assert SENTINEL not in issue.stdout + issue.stderr + final.stdout + final.stderr


def test_final_reason_channel_rejects_unrecognized_text(repos):
    primary, _, _, _, env = repos
    final = final_status(primary, env, {"FAILED_COUNT": "1", "FAILURE_REASONS": SENTINEL})
    assert final.returncode == 1 and "unknown" in final.stdout
    assert SENTINEL not in final.stdout + final.stderr


@pytest.mark.parametrize("mode", ["unsafe_reason", "reason_subclass"])
def test_untrusted_reason_attributes_cannot_interrupt_lock_persistence(repos, mode):
    primary, _, remote, git, env = repos
    install_faults(primary)
    issue = _step(primary, "primary", "issue", env, FIXTURE_MODE=mode, BROKER_SLUGS="operator,friend")
    assert issue.returncode == 0
    outputs = _issue_outputs(primary)
    assert outputs["FAILED_COUNT"] == outputs["ISSUED_COUNT"] == "1"
    assert outputs["FAILURE_REASONS"] == "authentication_failed"
    assert _step(primary, "primary", "persist", env, **outputs).returncode == 0
    assert git(remote, "show", "main:data/.kis_issued_date__friend.txt") == NEW_MARKER
    final = final_status(primary, env, outputs)
    assert final.returncode == 1
    assert SENTINEL not in issue.stdout + issue.stderr + final.stdout + final.stderr
