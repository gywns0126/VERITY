"""Explicit operator AppKey handoff inside the existing GitHub issuer."""

import base64
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import requests

from api.trading.kis_issuance_reservation import IssuanceReservationError, reserve_issuance

from api.trading.kis_broker import KST, _PROD_URL, _kis_app_key_fp, _kis_store_id


LOCK = Path("data/.kis_issued_date.txt")
INTERVAL = timedelta(hours=24)
METADATA = "app_key_fp,issued_at,expires_at,updated_at"


class RotationStopped(Exception):
    """Only fixed status markers are suitable for the public Actions log."""


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("timezone required")
    return result


def read_json(response, status, failure):
    if response.status_code != status:
        raise RotationStopped(f"{failure} http={response.status_code}")
    return response.json()


def rotate(session, env):
    if (env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or env.get("GITHUB_RUN_ATTEMPT") != "1"):
        raise RotationStopped("invalid_workflow_context")
    app_key = env["KIS_APP_KEY"].strip().strip('"')
    app_secret = env["KIS_APP_SECRET"].strip().strip('"')
    service = env["SUPABASE_SERVICE_ROLE_KEY"].strip()
    origin = urlsplit(env["SUPABASE_URL"].strip().rstrip("/"))
    configured_kis = env["KIS_OPENAPI_BASE_URL"].strip().strip('"').rstrip("/")
    if not (app_key and app_secret and service and configured_kis in ("", _PROD_URL)):
        raise RotationStopped("invalid_production_configuration")
    if (origin.scheme != "https" or not origin.hostname
            or not origin.hostname.endswith(".supabase.co") or origin.netloc != origin.hostname
            or origin.path or origin.query or origin.fragment):
        raise RotationStopped("invalid_store_origin")

    expected_lock = timestamp(env["KIS_OPERATOR_PREVIOUS_LOCK"])
    checkout_lock = timestamp(LOCK.read_text().strip())
    repo = env["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise RotationStopped("invalid_repository")
    github = f"https://api.github.com/repos/{repo}"
    gh_headers = {"Authorization": f"Bearer {env['ROTATION_GITHUB_TOKEN']}",
                  "Accept": "application/vnd.github+json"}
    remote = read_json(session.get(f"{github}/contents/{LOCK}", params={"ref": "main"},
                                   headers=gh_headers, timeout=8, allow_redirects=False),
                       200, "lock_read_failed")
    main_lock = timestamp(base64.b64decode(remote["content"]).decode().strip())
    now = datetime.now(KST)
    if main_lock != expected_lock or checkout_lock != main_lock or now - main_lock < INTERVAL:
        raise RotationStopped("lock_changed_or_recent")

    endpoint = f"https://{origin.hostname}/rest/v1/kis_shared_token"
    headers = {"apikey": service, "Authorization": f"Bearer {service}"}
    select = {"id": f"eq.{_kis_store_id()}", "select": METADATA}
    rows = read_json(session.get(endpoint, params=select, headers=headers, timeout=8,
                                 allow_redirects=False), 200, "store_read_failed")
    if not isinstance(rows, list) or len(rows) != 1:
        raise RotationStopped("operator_row_unverified")
    old = rows[0]
    old_fp = old["app_key_fp"]
    new_fp = _kis_app_key_fp(app_key)
    issued, expires, updated = (timestamp(old[field]) for field in
                                ("issued_at", "expires_at", "updated_at"))
    if not isinstance(old_fp, str) or not re.fullmatch(r"[0-9a-f]{12}", old_fp):
        raise RotationStopped("operator_binding_unverified")
    if old_fp == new_fp:
        raise RotationStopped("already_bound")
    if not (issued < expires <= now and issued <= updated <= now
            and now - max(issued, updated) >= INTERVAL):
        raise RotationStopped("store_record_active_or_recent")

    # Keep the previous-lock marker, and use the same per-operator CAS as the
    # scheduled and backup issuers before any one of them can contact KIS.
    with reserve_issuance("operator"):
        reserve_rotation(session, env, github, gh_headers, main_lock)
        issue_and_publish(session, env, app_key, app_secret, new_fp, endpoint, headers, select, old)


def reserve_rotation(session, env, github, gh_headers, main_lock):
    # The tag is a durable reservation tied to the last confirmed lock, even if
    # the runner disappears, the provider times out, or a second dispatch arrives.
    ref = f"refs/tags/kis-operator-rotation-{int(main_lock.timestamp())}"
    reservation = session.post(f"{github}/git/refs", headers=gh_headers, timeout=8,
                               json={"ref": ref, "sha": env["GITHUB_SHA"]},
                               allow_redirects=False)
    if reservation.status_code != 201:
        raise RotationStopped(f"reservation_unconfirmed http={reservation.status_code}")
    print("KIS_ROTATION reservation=created", flush=True)


def issue_and_publish(session, env, app_key, app_secret, new_fp, endpoint, headers, select, old):
    try:
        body = {"grant_type": "client_credentials", "appkey": app_key, "appsecret": app_secret}
        reply = session.post(f"{_PROD_URL}/oauth2/tokenP", json=body, timeout=10,
                             allow_redirects=False)
        if reply.status_code != 200:
            raise RotationStopped(f"provider_unconfirmed http={reply.status_code}")
        data = reply.json()
        token = data["access_token"]
        expiry = datetime.strptime(data["access_token_token_expired"],
                                   "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        accepted_at = datetime.now(KST)
        if (not isinstance(token, str) or not token.strip() or expiry <= accepted_at
                or expiry > accepted_at + INTERVAL + timedelta(minutes=1)):
            raise RotationStopped("provider_unconfirmed invalid_token_metadata")
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        raise RotationStopped("provider_unconfirmed response_unavailable") from exc

    print(f"KIS_ROTATION provider=accepted accepted_at={accepted_at.isoformat()} "
          f"expires_at={expiry.isoformat()}", flush=True)
    # The API may return an existing token and supplies no issue timestamp.
    # Anchor the 24h guard to the acceptance time, never infer it from expiry.
    # Keep the prior row until a valid token is
    # received and the exact row generation verified above can still be replaced.
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write("issued_count=1\n")
    LOCK.write_text(accepted_at.isoformat() + "\n")
    filters = {**select, **{field: f"eq.{old[field]}" for field in METADATA.split(",")}}
    fields = {"access_token": token, "app_key_fp": new_fp, "issued_at": accepted_at.isoformat(),
              "expires_at": expiry.isoformat(), "updated_at": datetime.now(KST).isoformat()}
    try:
        replaced = read_json(session.patch(endpoint, params=filters, json=fields, timeout=8,
                                           headers={**headers, "Prefer": "return=representation"},
                                           allow_redirects=False), 200, "publication_unconfirmed")
        if (len(replaced) != 1 or replaced[0]["app_key_fp"] != new_fp
                or timestamp(replaced[0]["issued_at"]) != accepted_at
                or timestamp(replaced[0]["expires_at"]) != expiry):
            raise RotationStopped("publication_unconfirmed changed_row")
    except (KeyError, TypeError, ValueError, requests.RequestException) as exc:
        raise RotationStopped("publication_unconfirmed response_unavailable") from exc
    print("KIS_ROTATION shared_row=rotated", flush=True)
    print(f"KIS_ROTATION consumer_binding={consumer_binding(session, new_fp)}", flush=True)


def consumer_binding(session, expected):
    """Report only comparison status from AlphaConsole's Railway service."""
    url = "https://verity-production-1e44.up.railway.app/health"
    try:
        response = session.get(url, timeout=5, allow_redirects=False)
        if response.status_code == 200:
            actual = response.json()["kis_rest_token"]["app_key_fp"]
            if isinstance(actual, str) and re.fullmatch(r"[0-9a-f]{12}", actual):
                return "match" if actual == expected else "mismatch"
    except (KeyError, TypeError, ValueError, requests.RequestException):
        pass
    return "unverified"


def main():
    try:
        with requests.Session() as session:
            session.trust_env = False
            rotate(session, os.environ)
    except IssuanceReservationError:
        print("KIS_ROTATION shared_reservation_unconfirmed", flush=True)
        return 1
    except RotationStopped as exc:
        print(f"KIS_ROTATION {exc}", flush=True)
        return 1
    except (OSError, KeyError, TypeError, ValueError, requests.RequestException):
        print("KIS_ROTATION runtime_unconfirmed", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
