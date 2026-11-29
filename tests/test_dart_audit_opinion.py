"""구조화된 감사의견으로 수집을 중단하고, 원문 표의 다른 열은 분리해 보존한다."""
import pytest

from api.collectors import DartScout as dart


@pytest.mark.parametrize("opinion,critical", [
    ("적정", False), ("적정의견", False), ("적정 의견", False),
    ("부적정", True), ("부적정의견", True), ("한정의견", True), ("의견거절", True),
    ("연결 부적정 / 별도 적정", True), ("의견거절 (적정성 판단 불가)", True),
    ("미확인", True), ("", False),
])
def test_scout_uses_the_opinion_field(monkeypatch, opinion, critical):
    calls = []

    def response(endpoint, _params):
        calls.append(endpoint)
        if endpoint == "accnutAdtorNmNdAdtOpinion.json":
            return {"list": [{"adt_opinion": opinion, "emphs_matter": "전기 부적정의견 관련 설명"}]}
        return {"list": []}

    monkeypatch.setattr(dart, "_call", response)
    monkeypatch.setattr(dart, "DART_API_KEY", "offline-fixture")
    monkeypatch.setattr(dart, "get_corp_code", lambda _: "fixture")
    result = dart.scout("DEMO", "2025")
    assert bool(result.get("critical_error")) == critical
    if critical:
        assert calls == ["accnutAdtorNmNdAdtOpinion.json"]
        assert opinion in result["audit_opinion"]
    else:
        assert result["audit_opinion"] == (opinion or "데이터 없음")
        assert "financials" in result


def test_xml_table_keeps_opinions_distinct_from_other_columns_and_years():
    cells = [
        "사업연도", "구분", "감사인", "감사의견", "강조사항", "핵심감사사항",
        "제25기(당기)", "감사보고서", "감사인 A", "부적정", "적정성에 관한 설명", "수익 인식",
        "제24기(전기)", "감사보고서", "감사인 B", "적정", "부적정의견 관련 과거 설명", "재고",
    ]
    xml = "<TABLE>" + "".join("<TD>" + cell + "</TD>" for cell in cells) + "</TABLE>"
    rows = dart.parse_audit_opinion_table(dart._fast_doc_text(xml))["rows"]
    assert [(r["사업연도"], r["감사의견"]) for r in rows] == [("제25기(당기)", "부적정"), ("제24기(전기)", "적정")]
    assert rows[1]["강조사항"] == "부적정의견 관련 과거 설명"
