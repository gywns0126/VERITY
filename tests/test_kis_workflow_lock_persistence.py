"""Exercise workflow snippets with local-only Git and a synthetic issuer."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest
import yaml

from api.trading import kis_issuance_reservation as reservation

ROOT = Path(__file__).parents[1] / ".github/workflows"
OPERATOR_LOCK = "data/.kis_issued_date.txt"
ROOT_MARKER = "2026-11-25T10:00:00+09:00"
NEW_MARKER = "2026-11-29T10:00:00+09:00"
REMOTE_MARKER = "2026-11-29T10:00:10+09:00"

FAKE_BROKER = f"""
from pathlib import Path
import os
import time
from api.trading import kis_issuance_reservation as reservation

class KISBroker:
    is_configured = True
    _last_auth_issued = False

    def __init__(self, broker="operator"):
        self.broker = broker
        self.lock = Path("data/.kis_issued_date.txt" if broker == "operator"
                         else f"data/.kis_issued_date__{{broker}}.txt")

    def _is_recently_issued(self, hours):
        assert hours == 24
        return self.lock.exists() and self.lock.read_text() == {NEW_MARKER!r}

    def authenticate(self, force_refresh):
        assert os.environ.get("KIS_GIT_ISSUANCE_RESERVATION") == "1"
        barrier = os.environ.get("FIXTURE_CAS_BARRIER")
        if barrier:
            current = reservation._current
            def synchronize_first_read(ref):
                state = current(ref)
                folder = Path(barrier)
                (folder / Path.cwd().name).touch()
                deadline = time.monotonic() + 5
                while len(list(folder.iterdir())) != 2:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("fixture barrier")
                    time.sleep(0.01)
                return state
            reservation._current = synchronize_first_read
        if os.environ.get("FIXTURE_CONFIRM_FAIL"):
            advance = reservation._advance
            def confirm_fails(ref, parent, status):
                if status == "confirmed":
                    raise reservation.IssuanceReservationError("fixture confirmation failure")
                return advance(ref, parent, status)
            reservation._advance = confirm_fails
        with reservation.reserve_issuance(self.broker):
            with Path(".fixture-events").open("a") as output:
                output.write(self.broker + "\\n")
            if os.environ.get("FIXTURE_UNCERTAIN_ISSUE"):
                raise TimeoutError("fixture ambiguous request")
            self._last_auth_issued = True
            if self.broker != os.environ.get("FIXTURE_NO_WRITE_FOR"):
                self.lock.write_text({NEW_MARKER!r})
            return "fixture-token-content-never-logged"
"""


def _workflow(name):
    return yaml.load((ROOT / f"{name}.yml").read_text(), Loader=yaml.BaseLoader)


@pytest.fixture
def repos(tmp_path):
    bin_path = tmp_path / "bin"
    bin_path.mkdir()
    (bin_path / "python").symlink_to(sys.executable)
    fixed_date = bin_path / "date"
    fixed_date.write_text(
        '#!/bin/sh\ncase "$1" in +%H) echo 10 ;; *) echo 2026-11-29 ;; esac\n'
    )
    fixed_date.chmod(0o755)
    env = {
        "PATH": f"{bin_path}:{os.defpath}",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "KIS_APP_KEY": "synthetic-app-key",
        "ISSUE_BRANCH": "main",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, text=True, capture_output=True, check=True
        ).stdout.strip()

    git(tmp_path, "init", "--bare", "--initial-branch=main", "remote.git")
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", str(remote), "primary")
    primary = tmp_path / "primary"
    (primary / "data").mkdir()
    (primary / OPERATOR_LOCK).write_text(ROOT_MARKER)
    (primary / "analysis_code.txt").write_text("checkout version")
    broker = primary / "api/trading/kis_broker.py"
    broker.parent.mkdir(parents=True)
    broker.write_text(textwrap.dedent(FAKE_BROKER))
    (broker.parent / "kis_issuance_reservation.py").write_bytes(
        Path(reservation.__file__).read_bytes()
    )
    git(primary, "add", ".")
    git(primary, "commit", "-m", "fixture initial checkout")
    git(primary, "push", "origin", "main")
    git(tmp_path, "clone", str(remote), "backup")
    return primary, tmp_path / "backup", remote, git, env


def _step(cwd, role, phase, env, **overrides):
    workflow = _workflow("kis_token_refresh" if role == "primary" else "daily_realtime")
    job = workflow["jobs"]["refresh" if role == "primary" else "analyze"]
    if phase == "issue":
        step_id = "refresh" if role == "primary" else "kis_preflight"
        step = next(s for s in job["steps"] if s.get("id") == step_id)
        env = {**env, "KIS_GIT_ISSUANCE_RESERVATION": step["env"]["KIS_GIT_ISSUANCE_RESERVATION"]}
    else:
        name = "daily lock 파일 commit & push" if role == "primary" else "Daily lock immediate push (KIS [C])"
        step = next(s for s in job["steps"] if s["name"] == name)
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], cwd=cwd,
        env={**env, "GITHUB_OUTPUT": str(cwd / ".fixture-output"), **overrides},
        text=True, capture_output=True, timeout=15, check=False,
    )


def _issue_outputs(cwd):
    return {
        name.upper(): value
        for name, value in (
            line.split("=", 1) for line in (cwd / ".fixture-output").read_text().splitlines()
        )
    }


@pytest.mark.parametrize("first", ["primary", "backup"])
def test_latest_lock_prevents_stale_second_issuer_without_replacing_code(repos, first):
    main, realtime, remote, git, env = repos
    second = "backup" if first == "primary" else "primary"
    runners = {"primary": main, "backup": realtime}
    first_runner, second_runner = runners[first], runners[second]

    # A newer code commit with an unchanged lock does not block issuance and
    # the issuance step does not replace the first runner's checkout.
    (second_runner / "analysis_code.txt").write_text("newer unrelated code")
    git(second_runner, "commit", "-am", "fixture code changed")
    git(second_runner, "push", "origin", "main")
    first_head = git(first_runner, "rev-parse", "HEAD")
    result = _step(first_runner, first, "issue", env)
    assert result.returncode == 0, result.stderr
    assert git(first_runner, "rev-parse", "HEAD") == first_head
    assert (first_runner / "analysis_code.txt").read_text() == "checkout version"
    assert "fixture-token-content" not in result.stdout + result.stderr
    outputs = _issue_outputs(first_runner)
    assert outputs["ISSUED_COUNT"] == "1"
    result = _step(first_runner, first, "persist", env, **outputs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == NEW_MARKER

    result = _step(second_runner, second, "issue", env)
    assert result.returncode == 0, result.stderr
    assert not (second_runner / ".fixture-events").exists()
    assert (second_runner / OPERATOR_LOCK).read_text() == ROOT_MARKER


def test_primary_publishes_valid_lock_but_fails_for_unrecorded_account(repos):
    primary, _, remote, git, env = repos
    issue = _step(primary, "primary", "issue", env, BROKER_SLUGS="operator, friend, FRIEND",
                  FIXTURE_NO_WRITE_FOR="friend")
    assert issue.returncode == 0, issue.stderr
    assert (primary / ".fixture-events").read_text().splitlines() == ["operator", "friend"]
    outputs = _issue_outputs(primary)
    assert outputs["ISSUED_COUNT"] == "2"
    push = _step(primary, "primary", "persist", env, **outputs)
    assert push.returncode == 1
    assert "data/.kis_issued_date__friend.txt" in push.stdout
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == NEW_MARKER


def test_same_configured_app_key_is_not_an_independent_broker_slot(repos):
    primary, _, _, _, env = repos
    issue = _step(primary, "primary", "issue", env, BROKER_SLUGS="operator,friend",
                  KIS_APP_KEY__FRIEND=env["KIS_APP_KEY"])
    assert issue.returncode == 0, issue.stderr
    assert (primary / ".fixture-events").read_text().splitlines() == ["operator"]
    assert env["KIS_APP_KEY"] not in issue.stdout + issue.stderr


def test_backup_rejects_unrecorded_issuance(repos):
    _, backup, remote, git, env = repos
    issue = _step(backup, "backup", "issue", env, FIXTURE_NO_WRITE_FOR="operator")
    assert issue.returncode == 0, issue.stderr
    outputs = _issue_outputs(backup)
    assert outputs["ISSUED_COUNT"] == "1"
    push = _step(backup, "backup", "persist", env, **outputs)
    assert push.returncode == 1
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_invalid_latest_marker_blocks_issuance(repos, role):
    primary, backup, _, git, env = repos
    runner = primary if role == "primary" else backup
    (runner / OPERATOR_LOCK).write_text("not a timestamp")
    git(runner, "commit", "-am", "fixture malformed marker")
    git(runner, "push", "origin", "main")
    assert _step(runner, role, "issue", env).returncode == 0
    assert not (runner / ".fixture-events").exists()


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_missing_established_operator_marker_blocks_issuance(repos, role):
    primary, backup, _, git, env = repos
    runner = primary if role == "primary" else backup
    git(runner, "rm", OPERATOR_LOCK)
    git(runner, "commit", "-m", "fixture lock is absent")
    git(runner, "push", "origin", "main")
    assert _step(runner, role, "issue", env).returncode == 0
    assert not (runner / ".fixture-events").exists()


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_failed_fetch_does_not_call_the_issuer(repos, role):
    primary, backup, _, _, env = repos
    runner = primary if role == "primary" else backup
    result = _step(runner, role, "issue", env, ISSUE_BRANCH="unavailable")
    assert (result.returncode == 0) == (role == "backup")
    assert not (runner / ".fixture-events").exists()


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_divergent_lock_push_fails_and_preserves_remote(repos, role):
    primary, backup, remote, git, env = repos
    issuer, other = (primary, backup) if role == "primary" else (backup, primary)
    assert _step(issuer, role, "issue", env).returncode == 0
    (other / OPERATOR_LOCK).write_text(REMOTE_MARKER)
    git(other, "commit", "-am", "fixture remote lock wins")
    git(other, "push", "origin", "main")
    result = _step(issuer, role, "persist", env, **_issue_outputs(issuer))
    assert result.returncode == 1
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == REMOTE_MARKER


def _competing_commit(other):
    return (
        "unset $(git rev-parse --local-env-vars)\n"
        f"cd '{other}'\n"
        "git pull -q --rebase origin main\n"
        "git commit -q --allow-empty -m 'fixture competing commit'\n"
        "git push -q origin main\n"
    )


def _executable(path, body):
    path.write_text("#!/bin/sh\nset -e\n" + body)
    path.chmod(0o755)


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_commits_landing_while_waiting_do_not_block_the_lock(repos, tmp_path, role):
    """2026-12-29: a wait between rebase and push let every retry go stale."""
    primary, backup, remote, git, env = repos
    issuer, other = (primary, backup) if role == "primary" else (backup, primary)
    assert _step(issuer, role, "issue", env).returncode == 0
    git(other, "commit", "--allow-empty", "-m", "fixture first competitor")
    git(other, "push", "origin", "main")
    _executable(tmp_path / "bin/sleep", _competing_commit(other))
    result = _step(issuer, role, "persist", env, **_issue_outputs(issuer))
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == NEW_MARKER


@pytest.mark.parametrize("role", ["primary", "backup"])
@pytest.mark.parametrize(("collisions", "saved"), [(7, True), (8, False)])
def test_lock_push_retries_are_bounded(repos, tmp_path, role, collisions, saved):
    primary, backup, remote, git, env = repos
    issuer, other = (primary, backup) if role == "primary" else (backup, primary)
    assert _step(issuer, role, "issue", env).returncode == 0
    _executable(tmp_path / "bin/sleep", "exit 0\n")
    attempts = tmp_path / "attempts"
    # The competitor lands after this push has read the remote tip.
    _executable(issuer / ".git/hooks/pre-push", (
        f"echo x >> '{attempts}'\n"
        f"[ $(wc -l < '{attempts}') -le {collisions} ] || exit 0\n"
        + _competing_commit(other)
    ))
    result = _step(issuer, role, "persist", env, **_issue_outputs(issuer))
    assert len(attempts.read_text().splitlines()) == 8
    assert (result.returncode == 0) == saved, result.stdout + result.stderr
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == (NEW_MARKER if saved else ROOT_MARKER)


def test_analysis_remains_an_independent_read_only_consumer():
    primary = _workflow("kis_token_refresh")
    backup = _workflow("daily_realtime")
    assert primary["jobs"]["refresh"]["concurrency"] == {"group": "verity-data-write", "cancel-in-progress": "false"}
    assert backup["concurrency"] == {"group": "verity-realtime", "cancel-in-progress": "false"}
    assert "needs" not in backup["jobs"]["analyze"]
    analysis = next(s for s in backup["jobs"]["analyze"]["steps"] if s["name"] == "Run analysis")
    assert analysis["env"]["KIS_CACHE_ONLY"] == "1"


def test_simultaneous_issuers_with_same_observed_ref_make_only_one_request(repos, tmp_path):
    primary, backup, remote, git, env = repos
    barrier = tmp_path / "git-cas-barrier"
    barrier.mkdir()
    with ThreadPoolExecutor(max_workers=2) as pool:
        runs = [
            pool.submit(_step, runner, role, "issue", env, FIXTURE_CAS_BARRIER=str(barrier))
            for runner, role in [(primary, "primary"), (backup, "backup")]
        ]
        assert all(run.result().returncode == 0 for run in runs)
    assert len(list(barrier.iterdir())) == 2
    assert sum((p / ".fixture-events").exists() for p in [primary, backup]) == 1
    state = json.loads(git(remote, "show", "verity-kis-issuer/operator:reservation.json"))
    assert state["status"] == "confirmed"
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER


@pytest.mark.parametrize("failure", ["FIXTURE_UNCERTAIN_ISSUE", "FIXTURE_CONFIRM_FAIL"])
def test_indeterminate_issuance_or_confirmation_holds_durable_pending(repos, failure):
    primary, backup, remote, git, env = repos
    assert _step(primary, "primary", "issue", env, **{failure: "1"}).returncode == 0
    assert (primary / ".fixture-events").read_text().splitlines() == ["operator"]
    assert _step(backup, "backup", "issue", env).returncode == 0
    assert not (backup / ".fixture-events").exists()
    assert _issue_outputs(backup)["FAILED"] == "true"
    final = _workflow("daily_realtime")["jobs"]["analyze"]["steps"][-1]
    assert final["if"] == "${{ always() && steps.kis_preflight.outputs.failed == 'true' }}"
    assert subprocess.run(["bash", "-e", "-c", final["run"]], capture_output=True).returncode == 1
    state = json.loads(git(remote, "show", "verity-kis-issuer/operator:reservation.json"))
    assert state["status"] == "pending"
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == ROOT_MARKER


def test_confirmed_reservation_uses_whole_24h_and_accounts_are_independent(repos, monkeypatch):
    primary, _, _, _, env = repos
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(primary)
    clock = datetime(2026, 11, 29, 1, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz):
            return clock.astimezone(tz)

    monkeypatch.setattr(reservation, "datetime", FixedClock)
    with reservation.reserve_issuance("operator"):
        clock += timedelta(seconds=10)  # POST finishes after the pending ref.
    with reservation.reserve_issuance("friend"):
        pass
    clock += timedelta(hours=24, seconds=-1)
    with pytest.raises(reservation.IssuanceReservationError, match="24시간"):
        with reservation.reserve_issuance("operator"):
            pytest.fail("issuer invoked inside the 24-hour interval")
    clock += timedelta(seconds=1)
    with reservation.reserve_issuance("operator"):
        pass


@pytest.mark.parametrize("configured", [False, True])
def test_real_broker_backup_skip_can_continue_to_analysis(repos, tmp_path, configured):
    _, runner, remote, git, env = repos
    module = Path(reservation.__file__).with_name("kis_broker.py")
    (runner / "api/trading/kis_broker.py").write_bytes(module.read_bytes())
    stamp = datetime.now(timezone.utc).isoformat()
    (runner / OPERATOR_LOCK).write_text(stamp)
    git(runner, "add", OPERATOR_LOCK)
    git(runner, "commit", "-m", "fixture recent operator lock")
    git(runner, "push", "origin", "main")
    # Use only synthetic environment values and an empty, private fixture cache.
    # A socket attempt records evidence even if the workflow handles its error.
    marker = tmp_path / "unexpected-socket"
    blocker = tmp_path / "network-guard"
    blocker.mkdir()
    (blocker / "sitecustomize.py").write_text(
        "import socket, pathlib\n"
        "def no_connect(*args, **kwargs):\n"
        f"    pathlib.Path({str(marker)!r}).touch()\n"
        "    raise AssertionError('unexpected network call')\n"
        "socket.socket.connect = socket.socket.connect_ex = no_connect\n"
    )
    env = {**env, "KIS_TOKEN_CACHE_DIR": str(tmp_path / "empty-cache"),
           "KIS_APP_SECRET": "synthetic" if configured else "", "PYTHONPATH": str(blocker)}
    skipped = _step(runner, "backup", "issue", env)
    assert skipped.returncode == 0, skipped.stderr
    assert ("24h 이내 발급" if configured else "미설정") in skipped.stdout
    assert not (runner / ".fixture-output").exists()
    assert not marker.exists()
    assert _step(runner, "backup", "persist", env, ISSUED_COUNT="0").returncode == 0
    assert git(remote, "show", f"main:{OPERATOR_LOCK}") == stamp
    assert not git(remote, "for-each-ref", "refs/heads/verity-kis-issuer")
    steps = _workflow("daily_realtime")["jobs"]["analyze"]["steps"]
    consumer = next(step for step in steps if step["name"] == "Run analysis")
    assert "if" not in consumer and consumer["env"]["KIS_CACHE_ONLY"] == "1"
