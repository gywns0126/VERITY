"""Vercel Blob 전송 요금: 같은 내용을 되풀이해 내려받지 않는다. 네트워크 없음."""
import gzip
import io
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from api.intelligence import ticker_facts
from scripts import publish_verify as pv

NAME = "stock_report_public.json"
CFG = pv.GUARD[NAME]


def previous(hours=1, **changes):
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    return {"file": NAME, "ok": True, "plain_matches": True, "total": 2573, "pct": {"PER": 61.2},
            "coverage": {"fin_series": 97.0}, "etag": '"same"', "content_verified_at": stamp, **changes}


@pytest.fixture
def full(monkeypatch):
    check = Mock(return_value={"file": NAME, "ok": True, "total": 1})
    monkeypatch.setattr(pv, "verify_one", check)
    monkeypatch.setattr(pv, "_head", Mock(return_value=('"same"', "77")))
    return check


def test_unchanged_content_is_not_downloaded_again(full):
    result = pv.verify_or_reuse(NAME, CFG, previous())
    full.assert_not_called()
    assert (result["ok"], result["total"], result["cdn_age_s"], result["reused"]) == (True, 2573, 77, True)


@pytest.mark.parametrize("prior", [
    None, {}, "bad", previous(etag='"old"'), previous(ok=False), previous(hours=25), previous(hours=-1),
    previous(content_verified_at="bad"), previous(content_verified_at=None),
    previous(content_verified_at="2026-12-28T00:00:00"),
])
def test_changed_failed_or_expired_result_is_fully_verified(full, prior):
    result = pv.verify_or_reuse(NAME, CFG, prior)
    full.assert_called_once()
    assert result["etag"] == '"same"' and "reused" not in result


@pytest.mark.parametrize("head", [Mock(side_effect=OSError("down")), Mock(return_value=(None, None))])
def test_unknown_etag_is_fully_verified_and_never_recorded(full, monkeypatch, head):
    monkeypatch.setattr(pv, "_head", head)
    result = pv.verify_or_reuse(NAME, CFG, previous())
    full.assert_called_once()
    assert "etag" not in result


def test_failed_verification_is_never_reusable(full):
    full.return_value = {"file": NAME, "ok": False, "error": "붕괴"}
    assert "etag" not in pv.verify_or_reuse(NAME, CFG, None)


def test_second_hourly_run_reads_state_written_by_the_first(full, tmp_path, monkeypatch):
    for key, name in (("OUT", "v.json"), ("HIST", "v.jsonl"), ("_META", "")):
        monkeypatch.setattr(pv, key, str(tmp_path / name))
    monkeypatch.setattr(pv, "verify_publish_recency", lambda: {"file": "recency", "ok": True})
    full.side_effect = lambda name, cfg: {"file": name, "ok": True, "total": 5}
    pv.main()
    assert full.call_count == len(pv.GUARD)
    pv.main()
    assert full.call_count == len(pv.GUARD)
    assert len((tmp_path / "v.jsonl").read_text().splitlines()) == 2


@pytest.mark.parametrize("compressed", [True, False])
@pytest.mark.parametrize("reader,base", [("verify", pv.BLOB_HOST), ("facts", ticker_facts.PUBLIC_BASE),
                                         ("facts", ticker_facts.CHART_BASE)])
def test_public_reads_request_and_decode_gzip(monkeypatch, compressed, reader, base):
    body, seen = json.dumps({"이름": "삼성전자"}).encode(), []

    def urlopen(request, timeout):
        seen.append(request)
        response = io.BytesIO(gzip.compress(body) if compressed else body)
        response.headers = {}
        return response

    if reader == "verify":
        monkeypatch.setattr(pv.urllib.request, "urlopen", urlopen)
        actual = json.loads(pv._fetch(base + "/x.json")[0])
    else:
        monkeypatch.setattr(ticker_facts.urllib.request, "urlopen", urlopen)
        actual = ticker_facts._fetch_json(base + "/x.json")
    assert actual == {"이름": "삼성전자"}
    assert seen[0].get_header("Accept-encoding") == "gzip"
