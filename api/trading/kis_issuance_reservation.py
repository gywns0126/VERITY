"""A durable Git reservation for the two GitHub KIS issuers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import re
import subprocess
from uuid import uuid4


class IssuanceReservationError(RuntimeError):
    """No new KIS request is allowed without a confirmed reservation."""


class IssuanceWithinInterval(IssuanceReservationError):
    """A confirmed issuance is still inside the normal 24-hour guard."""


def _git(*args: str, body: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", *args], input=body, text=True, capture_output=True,
            check=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise IssuanceReservationError("KIS 발급 예약의 Git 상태 확인 또는 기록 실패") from exc
    return result.stdout.strip()


def _current(ref: str) -> tuple[str | None, dict | None]:
    tip = _git("ls-remote", "--refs", "origin", ref)
    if not tip:
        return None, None
    _git("fetch", "--no-tags", "origin", ref)
    tip = _git("rev-parse", "--verify", "FETCH_HEAD")
    try:
        state = json.loads(_git("show", f"{tip}:reservation.json"))
        recorded_at = datetime.fromisoformat(state["recorded_at"])
        if state["status"] not in ("pending", "confirmed") or recorded_at.tzinfo is None:
            raise ValueError("invalid reservation")
    except (KeyError, TypeError, ValueError) as exc:
        raise IssuanceReservationError("KIS 발급 예약 상태를 읽을 수 없음") from exc
    return tip, {**state, "recorded_at": recorded_at}


def _advance(ref: str, parent: str | None, status: str) -> str:
    state = {
        "status": status,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        # Two processes with the same clock must still propose distinct tips.
        "nonce": uuid4().hex,
    }
    blob = _git("hash-object", "-w", "--stdin", body=json.dumps(state))
    # Vercel reads each project's config from its root on the pushed branch.
    # These state-only commits need both roots but no application source.
    config = _git("hash-object", "-w", "--stdin", body='{"git":{"deploymentEnabled":false}}\n')
    project_tree = _git("mktree", body=f"100644 blob {config}\tvercel.json\n")
    tree = _git("mktree", body=(
        f"040000 tree {project_tree}\toperator-web\n"
        f"100644 blob {blob}\treservation.json\n"
        f"040000 tree {project_tree}\tvercel-api\n"
    ))
    ancestry = ("-p", parent) if parent else ()
    commit = _git(
        "-c", "user.name=VERITY KIS issuer", "-c", "user.email=verity-kis-issuer@users.noreply.github.com",
        "commit-tree", tree, *ancestry, "-m", f"KIS issuance reservation: {status}",
    )
    # A normal, non-forced push only accepts our child if the old state is
    # still the ref's tip. A racing reservation cannot be an ancestor.
    _git("push", "origin", f"{commit}:{ref}")
    return commit


@contextmanager
def reserve_issuance(slug: str):
    """Hold a broker slot before making an irreversible request.

    If the request outcome or the final push is inconclusive, the pending
    marker survives. A later run may still reuse a verified cached token.
    """
    if not re.fullmatch(r"[a-z0-9_-]+", slug):
        raise IssuanceReservationError("KIS 발급 예약 계좌 식별자 오류")
    ref = f"refs/heads/verity-kis-issuer/{slug}"
    tip, state = _current(ref)
    if state:
        if state["status"] == "pending":
            raise IssuanceReservationError("KIS 발급 예약의 이전 요청 결과가 미확인")
        if datetime.now(timezone.utc) - state["recorded_at"] < timedelta(hours=24):
            raise IssuanceWithinInterval("KIS 발급 예약의 확인 시각에서 24시간 이내")
    reservation = _advance(ref, tip, "pending")
    yield
    _advance(ref, reservation, "confirmed")
