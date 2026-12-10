"""Self-contained synthetic operating fixtures; no credentials, provider, or deploy."""
from copy import deepcopy
import importlib.util
import io
import json
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest

from api.intelligence import portfolio_business_judgment as business
from api.intelligence.portfolio_ai_budget_ledger import SupabaseBudgetLedger
from api.intelligence.portfolio_ai_fallback import openai_transport, serialize_openai_payload


ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "scripts/member-map/run-company-judgments.py"
WORKFLOW = ROOT / ".github/workflows/member_map_judgments.yml"
AS_OF = "2026-10-11"
SOURCE_ID = "source:dart:20260312000001"
SOURCE_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260312000001"
QUOTE = ("당사는 2025년 Synthetic A에 반도체 부품을 공급하며, "
         "Synthetic A는 당사의 주요 매출처입니다.")


def _doc(text=QUOTE):
    return {"source_id": SOURCE_ID, "issuer_id": "KR:111111", "issuer_name": "Synthetic Issuer",
            "as_of": "2026-03-12", "url": SOURCE_URL, "text": text,
            "counterparties": [{"id": "KR:222222", "name": "Synthetic A"}]}


@pytest.fixture
def worker(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("operating_judgments_test", WORKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("operating regression must not access a provider or network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(SupabaseBudgetLedger, "_rpc", forbidden)
    monkeypatch.setattr(module.ai, "openai_transport", forbidden)
    monkeypatch.setattr(module.ai, "google_transport", forbidden)
    return module


def _public_bundle():
    text = "Synthetic A는 당사의 주요 고객입니다."
    return {
        "universe_search.json": {"stocks": [
            {"ticker": "111111", "market": "KOSPI", "name": "Synthetic Issuer", "owner_id": "PRIVATE_OWNER_CANARY"},
            {"ticker": "222222", "market": "KOSDAQ", "name": "Synthetic A"},
        ]},
        "kr_business_overview_public.json": {
            "_meta": {"count": 1, "generated_at": "2026-10-01T00:00:00Z"},
            "rows": {"111111": {"name": "Synthetic Issuer", "text": text, "chars": len(text),
                                 "truncated": False, "fiscal_year": "2025", "filed_at": "20260312",
                                 "report": "사업보고서 (2025.12)", "url": SOURCE_URL,
                                 "member_notes": "PRIVATE_NOTE_CANARY"}},
        },
    }


def _cached_answer(doc):
    packet = business.prepare_judgment_packet([doc], as_of="2026-10-10")
    return {"judgments": [{
        "company_id": doc["issuer_id"], "counterparty_id": doc["counterparties"][0]["id"],
        "source_id": doc["source_id"], "source_version": packet["sources"][0]["source_version"],
        "quote": doc["text"], "scope_quote": "Synthetic A는 당사의 주요 매출처", "period_quote": "2025년",
        "degree": {"value": "medium", "basis": "reported_qualitative", "quote": "주요 매출처"},
        "impact": {"direction": "unknown", "channel": "revenue", "condition": None,
                   "quote": "Synthetic A는 당사의 주요 매출처"},
        "economic_v2": {"materiality": {"value": "unrated", "scope": "unknown",
                                        "scope_quote": None, "period_quote": None,
                                        "quote": None, "mechanism_quote": None}},
        "counter_evidence_quotes": [], "missing_evidence": [],
        "reason": "원문이 해당 회사를 주요 매출처로 명시합니다.", "review_trigger": "semantic-review-required",
    }], "remaining_count": 0}


def _wire_payload(worker, doc):
    packet = worker.prepare_judgment_prompt_packet([doc], as_of=AS_OF)
    payload = worker.ai._openai_payload(doc)
    payload.update(instructions=worker.SYSTEM,
                   input=worker.ai.serialize_judgment_packet(packet))
    payload["text"]["format"].update(name="company_judgment", schema=worker.SCHEMA)
    return payload


def _wire_input_bytes(worker, payload):
    empty = {**payload, "input": ""}
    return len(worker.ai.serialize_openai_payload(payload)) - len(worker.ai.serialize_openai_payload(empty))


def _payload_size(worker, doc):
    return len(worker.ai.serialize_openai_payload(_wire_payload(worker, doc)))


def test_fixed_public_reader_delegates_only_to_existing_public_worker(worker, monkeypatch):
    bundle, seen = _public_bundle(), []
    reader = SimpleNamespace(read_sources=lambda: bundle)
    loader = SimpleNamespace(exec_module=lambda module: seen.append(module))

    def spec(name, filename):
        assert Path(filename) == WORKER.with_name("enrich-public-relations.py")
        assert name == "member_map_public_worker"
        return SimpleNamespace(loader=loader)

    monkeypatch.setattr(worker.importlib.util, "spec_from_file_location", spec)
    monkeypatch.setattr(worker.importlib.util, "module_from_spec", lambda _: reader)
    assert worker.read_sources() is bundle
    assert seen == [reader]


def test_dry_run_plans_only_closed_public_fields_without_credentials_network_or_state(worker, monkeypatch, capsys):
    class NoCredentials(dict):
        def get(self, key, *default):
            if key in {"OPENAI_API_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_URL"}:
                pytest.fail("dry-run must not inspect credentials")
            return super().get(key, *default)

        def __getitem__(self, key):
            self.get(key)
            return super().__getitem__(key)

    bundle = _public_bundle()
    hostile = deepcopy(bundle)
    hostile["member-holdings.json"] = {"private_note": "PRIVATE_SOURCE_CANARY"}
    with pytest.raises(ValueError, match="public source set rejected"):
        worker.plan(hostile, as_of=AS_OF)
    before = deepcopy(bundle)
    monkeypatch.setattr(worker, "read_sources", lambda: bundle)
    monkeypatch.setattr(worker.os, "environ", NoCredentials())
    monkeypatch.setattr(worker, "check_operating_environment", lambda _: pytest.fail("dry-run cannot authorize spending"))
    monkeypatch.setattr(worker, "run_batch", lambda *a, **k: pytest.fail("dry-run cannot execute a batch"))
    monkeypatch.setattr(sys, "argv", [str(WORKER), "--limit", "10"])
    docs, coverage = worker.plan(bundle, as_of=AS_OF)
    assert docs and coverage["judgment_eligible"] == 1
    assert set(docs[0]) <= {"source_id", "issuer_id", "issuer_name", "as_of", "url", "text", "counterparties", "resolved_relations"}
    assert "PRIVATE_" not in json.dumps(docs)
    worker.main()
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "dry-run" and result["paid_attempts"] == 0
    assert result["maximum_reserved_micro_usd"] == 10 * worker.ai.RESERVE_MICRO_USD
    assert not (worker.ROOT / ".cache").exists()
    assert bundle == before


def test_plan_checks_the_complete_utf8_payload_cap(worker, monkeypatch):
    normal = _doc()
    oversized = _doc(normal["text"] + " " + "추가원문사업문맥" * 61 + ".")
    oversized["issuer_name"] = "합성발행기업" * 24
    assert len(oversized["text"]) <= 600
    assert worker.ai.MAX_PROMPT_BYTES == 8000
    normal_payload, oversized_payload = _wire_payload(worker, normal), _wire_payload(worker, oversized)
    normal_input_bytes = _wire_input_bytes(worker, normal_payload)
    oversized_input_bytes = _wire_input_bytes(worker, oversized_payload)
    assert _payload_size(worker, normal) > 8000
    assert normal_input_bytes < oversized_input_bytes <= worker.ai.MAX_JUDGMENT_INPUT_WIRE_BYTES
    monkeypatch.setattr(worker.ai, "select_documents", lambda _, **kw: ([normal, oversized], {"input": 2, "eligible": 2}))
    monkeypatch.setattr(worker.ai, "MAX_JUDGMENT_INPUT_WIRE_BYTES", normal_input_bytes)
    docs, coverage = worker.plan({}, as_of=AS_OF)
    assert docs == [normal] and coverage["input_too_large"] == 1
    monkeypatch.setattr(worker.ai, "MAX_JUDGMENT_INPUT_WIRE_BYTES", normal_input_bytes + 1)
    assert worker.plan({}, as_of=AS_OF)[0] == [normal]
    monkeypatch.setattr(worker.ai, "MAX_JUDGMENT_INPUT_WIRE_BYTES", normal_input_bytes - 1)
    assert worker.plan({}, as_of=AS_OF)[0] == []


def test_judgment_wire_limit_tracks_schema_but_never_exceeds_reserved_token_cost(worker):
    payload = _wire_payload(worker, _doc())
    empty_size = len(worker.ai.serialize_openai_payload({**payload, "input": ""}))
    limit = worker.ai.prompt_payload_byte_limit(payload, judgment_mode=True)
    assert limit == min(empty_size + worker.ai.MAX_JUDGMENT_INPUT_WIRE_BYTES,
                       worker.ai.MAX_PROVIDER_BUDGET_WIRE_BYTES, 24_000)

    enlarged = deepcopy(payload)
    enlarged["instructions"] += " synthetic schema overhead"
    enlarged_empty_size = len(worker.ai.serialize_openai_payload({**enlarged, "input": ""}))
    enlarged_limit = worker.ai.prompt_payload_byte_limit(enlarged, judgment_mode=True)
    assert enlarged_limit - limit == enlarged_empty_size - empty_size

    # The explicit body cap keeps the conservative byte/token estimate under
    # the reservation, with room for overhead/rate drift. This is not an invoice
    # maximum-cost guarantee.
    assert worker.ai.MAX_PROVIDER_BUDGET_WIRE_BYTES == 79_520
    assert worker.ai.MAX_PROVIDER_WIRE_BYTES == min(worker.ai.MAX_PROVIDER_BUDGET_WIRE_BYTES, 24_000)
    worst_case_tenths_micro_usd = (worker.ai.MAX_PROVIDER_WIRE_BYTES *
                                   worker.ai.INPUT_PRICE_TENTHS_MICRO_USD_PER_TOKEN +
                                   worker.ai.OPENAI_MAX_OUTPUT_TOKENS *
                                   worker.ai.OUTPUT_PRICE_TENTHS_MICRO_USD_PER_TOKEN)
    assert worst_case_tenths_micro_usd < worker.ai.RESERVE_MICRO_USD * 10
    assert limit <= worker.ai.MAX_PROVIDER_WIRE_BYTES <= 24_000


def test_probe_window_is_bounded_deterministic_and_excludes_future_sources(worker, monkeypatch):
    docs = []
    for index in range(65):
        doc = _doc()
        receipt = f"20260312{index:06d}"
        doc.update(source_id="source:dart:" + receipt,
                   url="https://dart.fss.or.kr/dsaf001/main.do?rcpNo=" + receipt)
        docs.append(doc)
    future = _doc()
    future["as_of"] = "2099-01-01"

    def select(_, *, include_claims):
        assert include_claims is True
        return [future, *docs], {"input": 66, "eligible": 66}

    monkeypatch.setattr(worker.ai, "select_documents", select)
    first, coverage = worker.plan({}, as_of=AS_OF)
    assert first == worker.plan({}, as_of=AS_OF)[0]
    assert worker.MAX_PROBES == len(first) == len({d["source_id"] for d in first}) == 40
    assert coverage["judgment_eligible"] == 65 and coverage["future_source"] == 1
    assert coverage["selected_probe_window"] == 40
    assert future not in first


@pytest.mark.parametrize("limit", [0, 11, True, 1.0])
def test_invalid_paid_limit_rejects_before_runner(worker, limit, tmp_path):
    with pytest.raises(ValueError, match="operating-limit"):
        worker.run_batch([_doc()], tmp_path / "ledger", "synthetic-key", object(),
                         as_of=AS_OF, limit=limit, runner=lambda *a, **k: pytest.fail("invalid limit cannot run"))


def test_cached_probes_do_not_consume_limit_and_one_shared_budget_is_forwarded(worker, tmp_path):
    budget, calls = object(), []

    def runner(doc, ledger, key, **kwargs):
        assert ledger == tmp_path / "ledger" and key == "synthetic-key"
        assert kwargs == {"enabled": True, "judgment_as_of": AS_OF, "budget_ledger": budget}
        calls.append(doc)
        return {"status": "cached" if len(calls) <= 29 else "ok", "judgments": []}

    result = worker.run_batch([_doc() for _ in range(40)], tmp_path / "ledger", "synthetic-key", budget,
                              as_of=AS_OF, limit=10, runner=runner)
    assert result["paid_attempts"] == 10 and result["processed_documents"] == len(calls) == 39
    assert result["results"] == {"cached": 29, "ok": 10}
    assert result["accepted_judgments"] == result["confirmed_relationships"] == 0
    assert result["published"] is False


def test_actual_cached_answer_preserves_old_assessment_and_spends_nothing(worker, tmp_path):
    doc, ledger = _doc(), tmp_path / "ledger.sqlite3"
    answer = _cached_answer(doc)
    saved = {"status": "ok", "assessed_as_of": "2026-10-10", "raw_answer": answer}
    key = worker.ai._digest([worker.ai.PROVIDER, worker.ai.MODEL, worker.ai.REASONING_EFFORT, business.CACHE_VERSION, doc])
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE calls (key TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL, result TEXT)")
        db.execute("INSERT INTO calls VALUES (?,?,?,?)", (key, "2026-10-10", 123, json.dumps(saved)))
    before, seen = ledger.read_bytes(), []

    def runner(*args, **kwargs):
        result = worker.ai.run_document(*args, **kwargs)
        seen.append(result)
        return result

    summary = worker.run_batch([doc], ledger, "synthetic-key", object(), as_of=AS_OF, limit=1, runner=runner)
    assert summary["results"] == {"cached": 1} and summary["paid_attempts"] == 0
    assert seen[0]["assessed_as_of"] == "2026-10-10" and seen[0]["fresh_assessment"] is False
    assert seen[0]["raw_answer"] == answer
    assert seen[0]["judgments"][0]["display"] == {"degree": "unrated", "impact": "unknown", "importance": "unrated"}
    assert ledger.read_bytes() == before


def test_run_batch_reports_closed_impact_and_materiality_counts_as_separate_axes(worker, tmp_path):
    def row(direction, materiality):
        proposal = {"degree": {"value": "medium"}, "impact": {"direction": direction}}
        if materiality is not None:
            proposal["economic_v2"] = {"materiality": {"value": materiality}}
        return {"proposal": proposal}

    result = {"status": "ok", "judgments": [
        row("positive", "material"), row("negative", "limited"),
        row("mixed", "unrated"), row("unknown", None),
    ], "legacy_answers_missing_economic_v2": 1,
        "raw_answer": {"private": QUOTE}}
    summary = worker.run_batch([_doc()], tmp_path / "summary.sqlite3", "synthetic-key", object(),
                               as_of=AS_OF, limit=1, runner=lambda *args, **kwargs: result)
    assert summary["pending_judgments"] == 4
    assert summary["proposed_impact_direction_counts"] == {
        "positive": 1, "negative": 1, "mixed": 1, "unknown": 1}
    assert summary["proposed_economic_materiality_counts"] == {
        "material": 1, "limited": 1, "unrated": 1}
    assert summary["legacy_answers_missing_economic_v2"] == 1
    rendered = json.dumps(summary, ensure_ascii=False)
    assert QUOTE not in rendered and "raw_answer" not in summary


def test_legacy_v2_answer_is_counted_but_does_not_mask_fresh_v3_interpretation(worker, tmp_path):
    doc, ledger = _doc(), tmp_path / "legacy-v2.sqlite3"
    old_answer = _cached_answer(doc)
    old_answer["judgments"][0].pop("economic_v2")
    legacy_result = {"status": "ok", "assessed_as_of": AS_OF, "raw_answer": old_answer}
    legacy_key = worker.ai._digest([
        worker.ai.PROVIDER, worker.ai.MODEL, worker.ai.REASONING_EFFORT,
        business.LEGACY_CACHE_VERSIONS[0], doc])
    current_key = worker.ai._digest([
        worker.ai.PROVIDER, worker.ai.MODEL, worker.ai.REASONING_EFFORT,
        business.CACHE_VERSION, doc])
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE calls (key TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL, result TEXT)")
        db.execute("INSERT INTO calls VALUES (?,?,?,?)",
                   (legacy_key, AS_OF, 123, json.dumps(legacy_result)))

    provider_payloads = []
    def synthetic_provider(payload, key):
        assert key == "synthetic-key"
        provider_payloads.append(payload)
        assert payload["text"]["format"]["schema"] == business.SCHEMA
        assert "economic_v2" in payload["text"]["format"]["schema"]["properties"]["judgments"]["items"]["properties"]
        return _cached_answer(doc), {"input_tokens": 10, "output_tokens": 5}

    result = worker.ai.run_document(doc, ledger, "synthetic-key", enabled=True,
                                    judgment_as_of=AS_OF, transport=synthetic_provider)
    assert len(provider_payloads) == 1
    assert result["status"] == "ok"
    assert result["legacy_answers_missing_economic_v2"] == 1
    assert result["judgments"][0]["proposal"]["economic_v2"]["materiality"]["value"] == "unrated"
    with sqlite3.connect(ledger) as db:
        rows = dict(db.execute("SELECT key,result FROM calls"))
    assert set(rows) == {legacy_key, current_key}
    assert json.loads(rows[legacy_key]) == legacy_result  # immutable v2 archive remains readable
    assert json.loads(rows[current_key])["raw_answer"]["judgments"][0]["economic_v2"]


def test_cached_failed_diagnostic_answer_is_free_and_not_a_successful_grade(worker, tmp_path):
    doc, ledger = _doc(), tmp_path / "failed-ledger.sqlite3"
    saved = {"status": "error", "error_type": "ValueError", "assessed_as_of": "2026-10-10",
             "raw_answer": _cached_answer(doc)}
    key = worker.ai._digest([worker.ai.PROVIDER, worker.ai.MODEL, worker.ai.REASONING_EFFORT, business.CACHE_VERSION, doc])
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE calls (key TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL, result TEXT)")
        db.execute("INSERT INTO calls VALUES (?,?,?,?)", (key, "2026-10-10", 10000, json.dumps(saved)))
    before, seen = ledger.read_bytes(), []

    def runner(*args, **kwargs):
        result = worker.ai.run_document(*args, **kwargs)
        seen.append(result)
        return result

    summary = worker.run_batch([doc], ledger, "synthetic-key", object(), as_of=AS_OF, limit=1, runner=runner)
    assert seen[0]["original_status"] == "error" and seen[0]["raw_answer"] == saved["raw_answer"]
    assert seen[0]["assessed_as_of"] == "2026-10-10" and seen[0]["fresh_assessment"] is False
    assert summary["results"] == {"cached": 1} and summary["archived_failed_documents"] == 1
    assert summary["paid_attempts"] == summary["pending_judgments"] == summary["quality_findings"] == 0
    assert summary["proposed_degree_counts"] == summary["error_counts"] == {}
    assert summary["accepted_judgments"] == summary["confirmed_relationships"] == 0
    assert summary["published"] is False and ledger.read_bytes() == before


@pytest.mark.parametrize("diagnostic,label", [
    ({"provider_error_code": "invalid_api_key", "http_status": 401,
      "reason": "response-incomplete", "error_type": "HTTPError"}, "invalid_api_key"),
    ({"provider_error_code": "SYNTHETIC_PRIVATE_DIAGNOSTIC", "http_status": 401,
      "reason": "response-incomplete", "error_type": "HTTPError"}, "HTTP_401"),
    ({"provider_error_code": ["insufficient_quota"], "http_status": "429",
      "reason": "response-incomplete", "error_type": "ValueError"}, "response-incomplete"),
    ({"reason": "judgment-incomplete-sentence", "error_type": "ValueError"},
     "judgment-incomplete-sentence"),
    ({"provider_error_code": {}, "http_status": True,
      "reason": ["response-incomplete"], "error_type": "ValueError"}, "ValueError"),
    ({"provider_error_code": [], "http_status": {"code": 429},
      "reason": {}, "error_type": ["HTTPError"]}, "unclassified"),
])
def test_error_summary_uses_only_closed_labels_and_stops_without_leaking(worker, tmp_path, diagnostic, label):
    calls = []
    private = "SYNTHETIC_PRIVATE_DIAGNOSTIC"

    def runner(*args, **kwargs):
        calls.append(args[0])
        return {"status": "error", **diagnostic, "message": private, "body": private,
                "raw_answer": {"text": QUOTE}, "url": SOURCE_URL, "api_key": "synthetic-key"}

    summary = worker.run_batch([_doc(), _doc()], tmp_path / "ledger", "synthetic-key", object(),
                              as_of=AS_OF, limit=10, runner=runner)
    assert summary["error_counts"] == {label: 1}
    assert summary["status"] == "stopped" and summary["stop_reason"] == "error"
    assert summary["processed_documents"] == len(calls) == summary["paid_attempts"] == 1
    assert summary["archived_failed_documents"] == summary["pending_judgments"] == 0
    rendered = json.dumps(summary, ensure_ascii=False)
    assert all(value not in rendered for value in (private, QUOTE, SOURCE_URL, "synthetic-key"))


def test_mid_sentence_quote_is_rejected_with_closed_reason_and_no_acceptance(worker, tmp_path):
    doc = _doc("당사는 2025년 Synthetic A에 부품을 공급하며, Synthetic A는 당사의 주요 매출처입니다.")
    answer = _cached_answer(doc)
    answer["judgments"][0]["quote"] = "Synthetic A는 당사의 주요 매출처입니다."
    answer["judgments"][0]["scope_quote"] = "Synthetic A는 당사의 주요 매출처"
    answer["judgments"][0]["period_quote"] = None
    # A full source sentence remains eligible; only a unique literal fragment
    # beginning after a comma inside the sentence must fail the strict validator.
    full_sentence = _cached_answer(doc)
    full_sentence["judgments"][0]["quote"] = doc["text"]
    full_sentence["judgments"][0]["scope_quote"] = "Synthetic A는 당사의 주요 매출처"
    full_sentence["judgments"][0]["period_quote"] = None
    assert business.validate_company_judgments(full_sentence, [doc], as_of=AS_OF)["judgments"]
    validation = business.validate_company_judgments(answer, [doc], as_of=AS_OF)
    assert validation["judgments"] == []
    assert validation["rejected"] == [{"index": 0, "reason": "judgment-incomplete-sentence",
                                        "sentence_check": "partial-sentence"}]

    calls = []
    def transport(payload, key):
        calls.append(payload)
        return answer, {"input_tokens": 10, "output_tokens": 5}

    ledger = tmp_path / "ledger.sqlite3"
    legacy_answer = _cached_answer(doc)
    legacy_answer["judgments"][0]["quote"] = answer["judgments"][0]["quote"]
    legacy = {"status": "error", "error_type": "ValueError", "assessed_as_of": AS_OF,
              "raw_answer": legacy_answer}
    legacy_key = worker.ai._digest([worker.ai.PROVIDER, worker.ai.MODEL,
                                    worker.ai.REASONING_EFFORT,
                                    "company-business-judgment-v1", doc])
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE calls (key TEXT PRIMARY KEY, day TEXT NOT NULL, reserved INTEGER NOT NULL, result TEXT)")
        db.execute("INSERT INTO calls VALUES (?,?,?,?)", (legacy_key, AS_OF, 100, json.dumps(legacy)))
    result = worker.ai.run_document(doc, ledger, "synthetic-key",
                                    enabled=True, judgment_as_of=AS_OF, transport=transport)
    assert len(calls) == 1  # v2 prompt/cache key forces a fresh assessment for this source.
    assert calls[0]["instructions"] == business.SYSTEM
    assert "Do not start at a later\nclause after a comma or semicolon" in calls[0]["instructions"]
    assert result["status"] == "error"
    assert result.get("reason") == "judgment-incomplete-sentence", result
    assert result["rejected"] == [{"index": 0, "reason": "judgment-incomplete-sentence",
                                        "sentence_check": "partial-sentence"}]
    assert result["raw_answer"] == answer and result.get("judgments", []) == []

    summary = worker.run_batch([doc], tmp_path / "batch.sqlite3", "synthetic-key", object(),
                               as_of=AS_OF, limit=1, runner=lambda *args, **kwargs: result)
    assert summary["error_counts"] == {"judgment-incomplete-sentence": 1}
    assert summary["sentence_rejection_counts"] == {"partial-sentence": 1}
    assert summary["paid_attempts"] == 1 and summary["accepted_judgments"] == 0
    assert summary["published"] is False
    rendered = json.dumps(summary, ensure_ascii=False)
    assert all(value not in rendered for value in (QUOTE, SOURCE_URL, "synthetic-key"))


def test_run_document_preserves_only_numeric_http_status_not_exception_text(worker, tmp_path, capsys):
    private, calls = "SYNTHETIC_HTTP_PRIVATE_MESSAGE", []
    ledger = tmp_path / "http-error.sqlite3"

    def transport(payload, key):
        calls.append(payload)
        raise urllib.error.HTTPError("https://synthetic.invalid/" + private, 401,
                                     private + QUOTE, {"X-Synthetic-Private": private},
                                     io.BytesIO(private.encode()))

    result = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                    judgment_as_of=AS_OF, transport=transport)
    assert result["status"] == "error" and result["error_type"] == "HTTPError"
    assert result["http_status"] == 401 and "provider_error_code" not in result
    assert "usage" not in result and result.get("raw_answer") is None
    with sqlite3.connect(ledger) as db:
        reserved, saved = db.execute("SELECT reserved,result FROM calls").fetchone()
    assert reserved == worker.ai.RESERVE_MICRO_USD and json.loads(saved) == result
    rendered = json.dumps(result, ensure_ascii=False) + saved
    assert all(value not in rendered for value in (private, QUOTE, "synthetic-key"))
    captured = capsys.readouterr()
    assert len(calls) == 1 and captured.out == captured.err == ""


@pytest.mark.parametrize("provider_code,expected", [
    ("insufficient_quota", "insufficient_quota"),
    ("rate_limit_exceeded", "rate_limit_exceeded"),
    ("SYNTHETIC_UNTRUSTED_PROVIDER_CODE", None),
    (["insufficient_quota"], None),
])
def test_openai_http429_closed_code_survives_archive_and_free_cache_without_body_leaks(
        worker, monkeypatch, tmp_path, capsys, provider_code, expected):
    private, calls = "SYNTHETIC_PROVIDER_PRIVATE_MESSAGE", []
    ledger = tmp_path / "provider-error.sqlite3"
    body = json.dumps({"error": {"code": provider_code, "message": private + QUOTE,
                                 "param": "synthetic-key", "extra": private}}).encode()

    def open_request(request, *, timeout):
        assert request.full_url == "https://api.openai.com/v1/responses"
        assert request.get_method() == "POST" and timeout == 90
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 429, private,
                                     {"X-Synthetic-Private": private}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=open_request))
    result = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                    judgment_as_of=AS_OF, transport=openai_transport)
    assert result["status"] == "error" and result["error_type"] == "HTTPError"
    assert result["http_status"] == 429 and "usage" not in result and result.get("raw_answer") is None
    if expected is None:
        assert "provider_error_code" not in result
    else:
        assert result["provider_error_code"] == expected
    with sqlite3.connect(ledger) as db:
        reserved, saved = db.execute("SELECT reserved,result FROM calls").fetchone()
    assert reserved == worker.ai.RESERVE_MICRO_USD and json.loads(saved) == result
    summary = worker.run_batch([_doc(), _doc()], ledger, "synthetic-key", object(), as_of=AS_OF,
                              limit=10, runner=lambda *a, **k: result)
    assert summary["error_counts"] == {expected or "HTTP_429": 1}
    assert summary["stop_reason"] == "error" and summary["paid_attempts"] == summary["processed_documents"] == 1
    before = ledger.read_bytes()
    cached = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                    judgment_as_of=AS_OF, transport=openai_transport)
    assert cached["status"] == "cached" and cached["original_status"] == "error"
    assert cached.get("provider_error_code") == expected and cached["http_status"] == 429
    cached_summary = worker.run_batch([_doc()], ledger, "synthetic-key", object(), as_of=AS_OF,
                                     limit=1, runner=lambda *a, **k: cached)
    assert cached_summary["archived_failed_documents"] == 1 and cached_summary["paid_attempts"] == 0
    assert cached_summary["error_counts"] == {} and len(calls) == 1 and ledger.read_bytes() == before
    rendered = json.dumps([result, cached, summary, cached_summary], ensure_ascii=False) + saved
    assert all(value not in rendered for value in (private, QUOTE, "synthetic-key", "SYNTHETIC_UNTRUSTED_PROVIDER_CODE"))
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("case,reason", [
    ("max-output", "response-max-output-tokens"),
    ("content-filter", "response-content-filter"),
    ("other-incomplete", "response-incomplete"),
    ("status-absent", "response-status-absent"),
    ("status-failed", "response-status-failed"),
    ("status-pending", "response-status-pending"),
    ("message", "response-message-incomplete"),
    ("refusal", "response-refused"),
    ("content-shape", "response-content-shape"),
])
def test_response_failures_keep_only_safe_reason_through_transport_archive_and_summary(
        worker, monkeypatch, tmp_path, capsys, case, reason):
    private = "SYNTHETIC_RESPONSE_PRIVATE_BODY"
    message = {"type": "message", "status": "completed",
               "content": [{"type": "output_text", "text": private + QUOTE}]}
    body = {"status": "completed", "output": [message], "extra": private,
            "usage": {"input_tokens": 1525, "output_tokens": 347}}
    variants = [body]
    if case in {"max-output", "content-filter", "other-incomplete"}:
        body.update(status="incomplete", incomplete_details={"reason": {
            "max-output": "max_output_tokens", "content-filter": "content_filter",
            "other-incomplete": private}[case]})
        if case == "other-incomplete":
            variants.append({**body, "status": private})
    elif case == "status-absent":
        body.pop("status")
    elif case == "status-failed":
        body["status"] = "failed"
    elif case == "status-pending":
        variants = [{**body, "status": status} for status in ("queued", "in_progress")]
    elif case == "message":
        incomplete = {**message, "status": "incomplete"}
        variants = [{**body, "output": output} for output in ([], [incomplete], [message, message])]
    elif case == "refusal":
        message["content"] = [{"type": "refusal", "refusal": private + QUOTE}]
    else:
        variants = [{**body, "output": [{**message, "content": content}]} for content in (
            [], message["content"] * 2, [{"type": "other", "text": private + QUOTE}])]

    for index, variant in enumerate(variants):
        raw, calls = json.dumps(variant, ensure_ascii=False).encode(), []

        def open_request(request, *, timeout):
            expected_timeout = 90 if json.loads(request.data).get("text", {}).get("format", {}).get("name") == "company_judgment" else 25
            assert request.full_url == "https://api.openai.com/v1/responses" and timeout == expected_timeout
            calls.append(request.full_url)
            return io.BytesIO(raw)

        monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=open_request))
        with pytest.raises(ValueError) as caught:
            openai_transport({}, "synthetic-key")
        assert str(caught.value) == reason
        ledger = tmp_path / f"response-{index}.sqlite3"
        result = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                        judgment_as_of=AS_OF, transport=openai_transport)
        assert result["status"] == "error" and result["error_type"] == "ValueError"
        assert result["reason"] == reason and result.get("raw_answer") is None
        assert "usage" not in result and "http_status" not in result and "provider_error_code" not in result
        assert not {"incomplete_details", "output", "body", "message", "raw_body", "metadata"}.intersection(result)
        with sqlite3.connect(ledger) as db:
            reserved, saved = db.execute("SELECT reserved,result FROM calls").fetchone()
        assert reserved == worker.ai.RESERVE_MICRO_USD and json.loads(saved) == result
        summary = worker.run_batch([_doc(), _doc()], ledger, "synthetic-key", object(), as_of=AS_OF,
                                  limit=10, runner=lambda *a, **k: result)
        assert summary["error_counts"] == {reason: 1} and summary["stop_reason"] == "error"
        assert summary["paid_attempts"] == summary["processed_documents"] == 1
        assert summary["pending_judgments"] == summary["accepted_judgments"] == summary["confirmed_relationships"] == 0
        assert summary["published"] is False and len(calls) == 2
        rendered = json.dumps([result, summary], ensure_ascii=False) + saved
        assert all(value not in rendered for value in (private, QUOTE, "synthetic-key", "incomplete_details"))
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("status,settlement,stop,paid", [
    ("result-store-unavailable", None, "result-store-unavailable", 0),
    ("budget-ledger-unavailable", None, "budget-ledger-unavailable", 0),
    ("missing-key", None, "missing-key", 0),
    ("disabled", None, "disabled", 0),
    ("budget-exhausted", None, "budget-exhausted", 0),
    ("error", None, "error", 1),
    ("ok", "pending-reservation-retained", "budget-settlement-pending", 1),
    ("cached", "pending-reservation-retained", "budget-settlement-pending", 0),
])
def test_failures_stop_before_the_next_document(worker, tmp_path, status, settlement, stop, paid):
    calls = []

    def runner(*args, **kwargs):
        calls.append(args[0])
        return {"status": status, "budget_settlement": settlement, "judgments": []}

    result = worker.run_batch([_doc(), _doc()], tmp_path / "ledger", "synthetic-key", object(),
                              as_of=AS_OF, limit=10, runner=runner)
    assert len(calls) == result["processed_documents"] == 1
    assert result["status"] == "stopped" and result["stop_reason"] == stop
    assert result["paid_attempts"] == paid and result["published"] is False


@pytest.mark.parametrize("status,settlement,exit_code", [
    ("result-store-unavailable", None, 2),
    ("budget-exhausted", None, 3),
    ("ok", "pending-reservation-retained", 2),
])
def test_execute_cli_reports_nonzero_stop_and_forwards_one_budget(worker, monkeypatch, capsys, status, settlement, exit_code):
    budget, calls = object(), []
    monkeypatch.setattr(worker, "read_sources", lambda: {})
    monkeypatch.setattr(worker, "plan", lambda *a, **k: ([_doc(), _doc()], {"selected_probe_window": 2}))
    monkeypatch.setattr(worker, "check_operating_environment", lambda _: budget)
    monkeypatch.setattr(worker.os, "environ", {"OPENAI_API_KEY": "synthetic-key"})
    monkeypatch.setattr(sys, "argv", [str(WORKER), "--execute", "--limit", "10"])

    def runner(doc, ledger, key, **kwargs):
        assert kwargs["budget_ledger"] is budget and key == "synthetic-key"
        assert ledger == worker.ROOT / ".cache/portfolio-ai/operating-ledger.sqlite3"
        calls.append(doc)
        return {"status": status, "budget_settlement": settlement, "judgments": []}

    monkeypatch.setattr(worker.ai, "run_document", runner)
    with pytest.raises(SystemExit) as stopped:
        worker.main()
    assert stopped.value.code == exit_code and len(calls) == 1
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "stopped" and summary["published"] is False
    assert summary["accepted_judgments"] == summary["confirmed_relationships"] == 0
    assert "synthetic-key" not in json.dumps(summary)


def _trusted_env():
    return {"PORTFOLIO_AI_OPERATING_ENABLED": "1", "PORTFOLIO_AI_LEDGER": "supabase",
            "OPENAI_API_KEY": "synthetic-key", "SUPABASE_URL": "https://synthetic.invalid",
            "SUPABASE_SERVICE_ROLE_KEY": "synthetic-service-key", "CI": "true",
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "gywns0126/VERITY",
            "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch"}


@pytest.mark.parametrize("patch", [
    {"PORTFOLIO_AI_OPERATING_ENABLED": "0"}, {"PORTFOLIO_AI_LEDGER": "sqlite"},
    {"GITHUB_ACTIONS": "false"}, {"GITHUB_REPOSITORY": "fork/VERITY"},
    {"GITHUB_REF": "refs/heads/feature"}, {"GITHUB_REF": "refs/pull/1/merge"},
    {"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_EVENT_NAME": "push"},
    {"VERCEL": "false"}, {"VERCEL_ENV": "preview"}, {"OPENAI_API_KEY": ""},
])
def test_untrusted_or_serverless_hosts_reject_before_budget_construction(worker, monkeypatch, patch):
    env = {**_trusted_env(), **patch}
    monkeypatch.setattr(worker, "SupabaseBudgetLedger", lambda *a: pytest.fail("rejected host cannot construct budget client"))
    with pytest.raises(ValueError, match="^operating-(consent-or-host|trusted-workflow-required|key-missing)$"):
        worker.check_operating_environment(env)


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
def test_trusted_main_host_constructs_the_shared_budget_without_rpc(worker, monkeypatch, event):
    budget, seen = object(), []
    monkeypatch.setattr(worker, "SupabaseBudgetLedger", lambda *args: (seen.append(args), budget)[1])
    env = _trusted_env()
    env["GITHUB_EVENT_NAME"] = event
    assert worker.check_operating_environment(env) is budget
    assert seen == [("https://synthetic.invalid", "synthetic-service-key")]


@pytest.mark.parametrize("change,ready", [
    (None, True),
    (("Backfill company facts", "failure"), False),
    (("Refresh public business overviews from local raw rows", "skipped"), False),
    (("Commit", "skipped"), False),
    (("Unexpected step", "cancelled"), False),
    (("Build path-free automatic evidence catalog", "skipped"), False),
])
def test_partial_upstream_requires_committed_sources_and_isolated_catalog_failure(change, ready):
    outcomes = {"Backfill company facts": "success",
                "Refresh public business overviews from local raw rows": "success",
                "Commit": "success", "Build path-free automatic evidence catalog": "failure"}
    if change:
        outcomes[change[0]] = change[1]
    job = {"name": "backfill", "status": "completed", "conclusion": "failure",
           "steps": [{"name": key, "conclusion": value} for key, value in outcomes.items()]}
    completed = subprocess.run(
        ["jq", "-f", str(ROOT / "scripts/member-map/judgment-input-ready.jq")],
        input=json.dumps({"jobs": [job], "total_count": 1}), text=True, capture_output=True, check=True)
    assert json.loads(completed.stdout) is ready


def test_workflow_is_read_only_and_checks_the_trusted_upstream_attempt_before_spending():
    source = WORKFLOW.read_text()
    assert re.search(r"(?m)^permissions:\n  contents: read\n", source)
    assert "actions: read" in source and not re.search(r"(?m)^\s+[\w-]+: write\s*$", source)
    assert "workflows: ['kr-company-facts-backfill']" in source
    assert "types: [completed]" in source and "branches: [main]" in source
    assert "(github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' && inputs.mode == 'judge')" in source
    assert "github.event.workflow_run.conclusion == 'success'" in source
    assert "github.event.workflow_run.head_branch == 'main'" in source
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in source
    assert "ref: ${{ github.sha }}" in source and "persist-credentials: false" in source
    assert "/attempts/$ATTEMPT/jobs" in source
    guard = "if: github.event.workflow_run.conclusion != 'failure' || steps.source_gate.outputs.ready == 'true'"
    for step in ("Read-only source plan", "Run bounded private judgment proposals"):
        assert f"      - name: {step}\n        {guard}" in source
    assert "cancel-in-progress: false" in source
    assert "schedule:" not in source and "pull_request:" not in source
    assert "actions/upload-artifact" not in source and "git push" not in source
    plan, execute = source.split("      - name: Run bounded private judgment proposals", 1)
    assert "secrets." not in plan and "--execute" not in plan
    assert "PORTFOLIO_AI_OPERATING_ENABLED: '1'" in execute and "PORTFOLIO_AI_LEDGER: supabase" in execute
    assert "--execute --limit" in execute and "inputs.limit || '3'" in execute


@pytest.mark.parametrize("phase,wrapped", [("headers", False), ("body", False), ("headers", True), ("complete", False)])
def test_timeout_preserves_reservation_archive_and_no_paid_retry(worker, monkeypatch, tmp_path, phase, wrapped):
    events = []
    private = "PRIVATE_TIMEOUT_MESSAGE"

    class Budget:
        def reserve(self, keys):
            events.append("reserve")
            return {"status": "reserved", "key": keys[0], "reservation_id": "00000000-0000-4000-8000-000000000001"}

        def settle(self, key, reservation_id, charge):
            assert charge == (6 if phase == "complete" else worker.ai.RESERVE_MICRO_USD)
            events.append("settle")

    class Store:
        def get(self, keys):
            events.append("get")
            return None

        def put(self, key, reservation_id, doc, result):
            assert result["status"] == ("ok" if phase == "complete" else "error")
            assert (result["usage"] is None) == (phase != "complete")
            events.append("put")

    def fail():
        error = TimeoutError(private)
        raise urllib.error.URLError(error) if wrapped else error

    class Response(io.BytesIO):
        def read(self, size):
            if phase == "complete":
                return json.dumps({"status": "completed", "output": [{"type": "message", "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(_cached_answer(_doc()))}]}],
                    "usage": {"input_tokens": 20, "output_tokens": 8}}).encode()
            fail()

    def open_request(request, *, timeout):
        assert timeout == 90
        events.append("POST")
        if phase == "headers":
            fail()
        return Response()

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=open_request))
    monkeypatch.setattr(worker.ai, "openai_transport", openai_transport)
    ledger = tmp_path / "timeout.sqlite3"
    result = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                   judgment_as_of=AS_OF, budget_ledger=Budget(), result_store=Store())
    assert result["status"] == ("ok" if phase == "complete" else "error")
    assert result["transport_diagnostic"]["stage"] == "provider-response-" + phase
    assert result["transport_diagnostic"]["socket_timeout_seconds"] == 90
    assert type(result["transport_diagnostic"]["elapsed_ms"]) is int
    assert events == ["get", "reserve", "POST", "put", "settle"]
    assert private not in json.dumps(result)
    with sqlite3.connect(ledger) as db:
        assert db.execute("SELECT reserved FROM calls").fetchone()[0] == (6 if phase == "complete" else 10000)
    before = ledger.read_bytes()
    cached = worker.ai.run_document(_doc(), ledger, "synthetic-key", enabled=True,
                                   judgment_as_of=AS_OF, budget_ledger=Budget(), result_store=Store())
    assert cached["status"] == "cached" and cached["original_status"] == ("ok" if phase == "complete" else "error")
    assert events.count("POST") == 1 and ledger.read_bytes() == before
    summary = worker.run_batch([_doc()], ledger, "synthetic-key", Budget(), as_of=AS_OF,
                               limit=1, runner=lambda *a, **k: result)
    assert summary["transport_diagnostics"] == [result["transport_diagnostic"]]


@pytest.mark.parametrize("payload,timeout", [({}, 25), ({"text": None}, 25),
    ({"text": {"format": {"name": "company_judgment"}}}, 90)])
def test_successful_transport_uses_scoped_wait_and_closed_timing(monkeypatch, payload, timeout):
    body = {"status": "completed", "output": [{"type": "message", "status": "completed",
            "content": [{"type": "output_text", "text": "{}"}]}],
            "usage": {"input_tokens": 20, "output_tokens": 8}}

    def open_request(request, **options):
        assert options["timeout"] == timeout
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=open_request))
    answer, usage = openai_transport(payload, "synthetic-key")
    assert answer == {} and usage["_transport_diagnostic"]["socket_timeout_seconds"] == timeout
    assert usage["_transport_diagnostic"]["stage"] == "provider-response-complete"


def test_openai_request_body_equals_canonical_serialization_helper(monkeypatch):
    payload = {"model": "synthetic-model", "instructions": "공개자료 only",
               "input": '{"text":"한글 source"}', "max_output_tokens": 32}
    body = {"status": "completed", "output": [{"type": "message", "status": "completed",
            "content": [{"type": "output_text", "text": "{}"}]}],
            "usage": {"input_tokens": 1, "output_tokens": 1}}
    seen = []

    def open_request(request, *, timeout):
        assert timeout == 25 and request.get_method() == "POST"
        seen.append(request.data)
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: SimpleNamespace(open=open_request))
    answer, _ = openai_transport(payload, "synthetic-key")
    assert answer == {} and seen == [serialize_openai_payload(payload)]


@pytest.mark.parametrize("diagnostic", [
    {"stage": "PRIVATE", "elapsed_ms": 5, "socket_timeout_seconds": 90},
    {"stage": ["PRIVATE"], "elapsed_ms": 5, "socket_timeout_seconds": 90},
    {"stage": "provider-response-body", "elapsed_ms": True, "socket_timeout_seconds": 90},
    {"stage": "provider-response-body", "elapsed_ms": -1, "socket_timeout_seconds": 90},
    {"stage": "provider-response-body", "elapsed_ms": float("nan"), "socket_timeout_seconds": 90},
    {"stage": "provider-response-body", "elapsed_ms": 1, "socket_timeout_seconds": "PRIVATE"},
    {"stage": "provider-response-body", "elapsed_ms": 1, "socket_timeout_seconds": 90, "body": "PRIVATE"},
])
def test_worker_drops_untrusted_transport_diagnostics(worker, tmp_path, diagnostic):
    result = {"status": "error", "error_type": "TimeoutError", "transport_diagnostic": diagnostic}
    summary = worker.run_batch([_doc()], tmp_path / "unused", "synthetic-key", object(),
                               as_of=AS_OF, limit=1, runner=lambda *a, **k: result)
    assert summary["transport_diagnostics"] == [] and "PRIVATE" not in json.dumps(summary)


@pytest.mark.parametrize("diagnostic", [
    {"index": 0, "reason": "judgment-incomplete-sentence", "sentence_check": ["partial-sentence"]},
    {"index": 0, "reason": "judgment-incomplete-sentence", "sentence_check": "PRIVATE_DIAGNOSTIC_CANARY"},
    {"index": True, "reason": "judgment-incomplete-sentence", "sentence_check": "partial-sentence"},
    {"index": 16, "reason": "judgment-incomplete-sentence", "sentence_check": "partial-sentence"},
])
def test_sentence_diagnostic_summary_rejects_untrusted_shapes_and_keeps_fatal_boundary(worker, tmp_path, diagnostic):
    result = {"status": "error", "error_type": "ValueError", "reason": "judgment-incomplete-sentence",
              "rejected": [diagnostic]}
    calls = []
    def runner(*args, **kwargs):
        calls.append(1)
        return result
    summary = worker.run_batch([_doc(), _doc()], tmp_path / "closed.sqlite3", "synthetic-key", object(),
                               as_of=AS_OF, limit=2, runner=runner)
    assert summary["sentence_rejection_counts"] == {}
    assert summary["status"] == "stopped" and summary["stop_reason"] == "error"
    assert summary["paid_attempts"] == len(calls) == 1 and summary["published"] is False
    assert "PRIVATE_DIAGNOSTIC_CANARY" not in json.dumps(summary)
