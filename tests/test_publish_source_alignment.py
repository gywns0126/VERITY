"""Operator source diagnostics are removed only from the publication copy."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path

import pytest


ACTION = Path(__file__).resolve().parents[1] / ".github/actions/publish-data"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ACTION / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def record():
    return {"ticker": "A", "price": 100, "recommendation": "WATCH",
            "timing": {"timing_score": 66, "action": "BUY", "label": "매수 고려", "reasons": ["fixture"]},
            "safety_pct": 0.49, "factor_z": {"per": 1.6}, "data_quality_fixes": ["fixture_fix"],
            "promoted_by": {"source": "multibagger", "basis": "fixture"},
            "dart_business_analysis": {"business_health_score": 60, "bsns_year": "2025"},
            "technical": {"rsi": 51.4, "technical_score": 66},
            "flow": {"foreign_net": -10, "flow_score": 50},
            "sentiment": {"score": 50, "headline_count": 0, "detail": {"private": 1}},
            "dart_related_party": {"related_party_risk_score": 85, "bsns_year": "2025", "severity": "high",
                                   "tunneling_flags": ["fixture 의심 문장"], "summary": "fixture 요약",
                                   "major_transactions": ["fixture 거래 사실"]},
            "dart_litigation": {"litigation_risk_score": 15, "bsns_year": "2025", "severity": "low",
                                "summary": "fixture 소송 요약"},
            "pbr": 1.0, "pbr_normalized_neutral": True,
            "source_alignment": {"status": "partial", "fields": {"private_definition": {}}},
            "analysis_change": {"changes": {"grade": {"before": "WATCH", "after": "BUY"}}},
            "evidence_snapshot": {"input_snapshot": {"private_input": 1}, "input_hash": "fixture"},
            "rec_price_evidence": {"value": 90, "source": "private_fixture"},
            "fundamental_source_evidence": {"roe": {"source": "DART"}},
            "sec_financials": {"revenue": 1000, "roe": 5,
                               "_source_evidence": {"roe": {"private_definition": "net_income/equity"}},
                               "_source_identity": {"cik": "0000000001", "ticker": "A"}}}


def assert_public_record(rec):
    # 2026-12-12 — 판정 글자(recommendation · timing)는 공개본에 남지 않는다.
    # 같은 날 2차 — 내부 값 5종도 남지 않는다. 중첩 점수는 그 키만 빠지고 같은 dict 의 사실 필드는 남는다.
    assert rec == {"ticker": "A", "price": 100,
                   "dart_business_analysis": {"bsns_year": "2025"},
                   # 3차 — 중첩 자체 점수는 그 키만 빠진다.
                   "technical": {"rsi": 51.4}, "flow": {"foreign_net": -10},
                   "sentiment": {"headline_count": 0},
                   # 4차 — LLM 의심 문장·요약·위험 수준 표시는 빠지고 거래 사실은 남는다.
                   "dart_related_party": {"bsns_year": "2025",
                                          "major_transactions": ["fixture 거래 사실"]},
                   "dart_litigation": {"bsns_year": "2025", "summary": "fixture 소송 요약"},
                   # pbr 자리값 표시는 남긴다 — 지우면 1.0 이 실제 값처럼 보인다.
                   "pbr": 1.0, "pbr_normalized_neutral": True,
                   "sec_financials": {"revenue": 1000, "roe": 5}}


@pytest.mark.parametrize("shape", ["list", "portfolio", "ticker_map"])
def test_public_recommendation_shapes_remove_only_diagnostic_fields(tmp_path, shape):
    rec = record()
    source = [rec] if shape == "list" else {"recommendations": [rec]} if shape == "portfolio" else {"A": rec}
    private = tmp_path / "private.json"
    private.write_text(json.dumps(source))
    original_bytes = private.read_bytes()
    publication = tmp_path / "public.json"
    publication.write_bytes(original_bytes)
    assert load("sanitize_recommendations").main(str(publication)) == 0
    public = json.loads(publication.read_text())
    result = public[0] if shape == "list" else public["recommendations"][0] if shape == "portfolio" else public["A"]
    assert_public_record(result)
    assert private.read_bytes() == original_bytes
    assert json.loads(private.read_text()) == source


def test_public_portfolio_pipeline_strips_diagnostics_and_preserves_news(tmp_path):
    source = {"recommendations": [record()], "headlines": [{"title": "news"}],
              "analysis_changes": {"current_count": 1, "changed_count": 1},
              "source_alignment": {"status": "partial"},
              "fundamental_source_evidence": {"private": True}}
    private_copy = deepcopy(source)
    path = tmp_path / "portfolio.json"
    path.write_text(json.dumps(source))
    assert load("sanitize_recommendations").main(str(path)) == 0
    assert load("sanitize_portfolio_public").main(str(path)) == 0
    public = json.loads(path.read_text())
    assert_public_record(public["recommendations"][0])
    assert public["headlines"] == [{"title": "news"}]
    assert "source_alignment" not in public
    assert "fundamental_source_evidence" not in public
    assert "analysis_changes" not in public
    assert source == private_copy


def test_in_memory_sanitizer_does_not_mutate_private_sec_evidence():
    source = record()
    private_copy = deepcopy(source)
    assert_public_record(load("sanitize_recommendations")._sanitize_rec(source))
    assert source == private_copy


_VERDICT_LABELS = {"STRONG_BUY", "BUY", "WATCH", "CAUTION", "AVOID", "HOLD", "SELL", "STRONG_SELL",
                   "매수 고려", "매도 고려", "강력 매수", "매수", "매도", "관망", "회피"}


def _verdict_label_paths(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _verdict_label_paths(child, path + (key,))
    elif isinstance(value, list):
        for child in value:
            yield from _verdict_label_paths(child, path + ("[]",))
    elif isinstance(value, str) and value.strip() in _VERDICT_LABELS:
        yield ".".join(path)


def test_real_publication_copy_carries_no_verdict_labels(tmp_path):
    """2026-12-12 — 키 이름이 아니라 **값**으로 지킨다.

    recommendation · timing 두 키만 막으면, 같은 문자열이 다른 이름의 키로 추가될 때 다시 샌다
    (timing_signal 은 막고 timing 은 놓친 것이 그 형태였다). 발행 복사본 어느 깊이에도
    매수·매도 판정 문자열이 값으로 남지 않아야 한다.
    """
    source = Path(__file__).resolve().parents[1] / "data" / "recommendations.json"
    if not source.exists():
        pytest.skip("recommendations.json 없음")
    try:
        records = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        pytest.skip("파싱 불가 (크론 쓰기 중)")
    if not isinstance(records, list) or not records:
        pytest.skip("비어 있음")
    original_bytes = source.read_bytes()
    publication = tmp_path / "recommendations.json"
    publication.write_bytes(original_bytes)
    assert load("sanitize_recommendations").main(str(publication)) == 0
    public = json.loads(publication.read_text(encoding="utf-8"))
    assert len(public) == len(records)
    assert not any("recommendation" in rec or "timing" in rec for rec in public)
    internal = ("safety_pct", "factor_z", "promoted_by", "data_quality_fixes")
    assert not any(key in rec for rec in public for key in internal)
    assert not any("business_health_score" in (rec.get("dart_business_analysis") or {}) for rec in public)
    nested = {"technical": "technical_score", "flow": "flow_score", "sentiment": "score",
              "dart_related_party": "related_party_risk_score",
              "dart_litigation": "litigation_risk_score"}
    for parent, key in nested.items():
        assert not any(key in (rec.get(parent) or {}) for rec in public), f"{parent}.{key}"
        before = [rec["ticker"] for rec in records if isinstance(rec.get(parent), dict)]
        after = [rec["ticker"] for rec in public if isinstance(rec.get(parent), dict)]
        assert before == after, f"{parent} 부모 dict 가 사라졌다"
    for parent, key in (("dart_related_party", "tunneling_flags"), ("dart_related_party", "severity"),
                        ("dart_related_party", "summary"), ("dart_litigation", "severity")):
        assert not any(key in (rec.get(parent) or {}) for rec in public), f"{parent}.{key}"
    # 거래 사실 목록은 그대로 남는다.
    assert ([(rec["ticker"], (rec.get("dart_related_party") or {}).get("major_transactions")) for rec in public]
            == [(rec["ticker"], (rec.get("dart_related_party") or {}).get("major_transactions")) for rec in records])
    # pbr 자리값 표시는 공개본에 남아야 한다.
    assert ([rec["ticker"] for rec in public if rec.get("pbr_normalized_neutral")]
            == [rec["ticker"] for rec in records if rec.get("pbr_normalized_neutral")])
    # 서술 필드는 이번 범위 밖 — 점수 하나만 빠져야 한다.
    kept = [rec["ticker"] for rec in public if isinstance(rec.get("dart_business_analysis"), dict)]
    had = [rec["ticker"] for rec in records if isinstance(rec.get("dart_business_analysis"), dict)]
    assert kept == had
    leaked = sorted({path for rec in public for path in _verdict_label_paths(rec)})
    assert leaked == [], f"판정 문자열이 공개본에 남는다: {leaked}"
    assert source.read_bytes() == original_bytes
