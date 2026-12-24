#!/usr/bin/env python3
"""publish-data: recommendations.json 공개 발행본 held-2027 자체 점수·산식·LLM 서술 strip.

원본 data/recommendations.json(내부 파이프라인·비공개 소비)은 건드리지 않고, _public_dist 발행
복사본에서만 crown-jewel 키를 제거한다. 공개 Blob = 팩트 + 뉴스 만 노출 (2026-12-12 판정 글자 제거 후).

배경(2026-07-10): recommendations.json 이 raw 로 공개 Blob 발행되며 brain_score·score_breakdown
(가중치 실값)·ai_verdict 등 자체 산식이 직접 fetch 로 노출 → RULE 7(점수 2027 held) + 유리박스
화이트리스트 위반. 공개 소비자(PublicNewsTab=뉴스, StockDetailPanel/USDetailHub=recommendation+
consensus+팩트)가 strip 대상 키를 전혀 쓰지 않음을 사전 검증(파손 0) 후 도입.

🚨 2026-08-18 — consensus / analyst_consensus / analyst_report_summary **strip 추가** (PM 결정
"애널리스트는 공개용으로 안올리는걸로. 백엔드에만 냅둬서 오퍼레이터 산식에만 넣는 걸로").

종전 이 자리에는 "consensus 는 별도 PUBLIC_CONSENSUS 게이트로 미룬다" 고 적혀 있었다.
**그 게이트는 만들어지지 않았다** — 저장소 전체에서 `PUBLIC_CONSENSUS` 의 유일한 출현이
이 주석 자신이었다(2026-08-18 grep). 그 사이 결정이 갈렸다:
  · 2026-07-10 PM — `us_analyst_consensus.json` 재배포 금지 (파일 봉인 8/02)
  · 2026-07-21 PM — `consensus_data.json` = "KR 브로커 목표가·투자의견, 동일 법적 class" (봉인 8/16)
  · 그런데 **같은 숫자가 이 경로로는 계속 나갔다** — 라이브 blob 실측(8/18):
    target_price 63 · kis_target_price 18 · investment_opinion 56 · single_consensus_target_price 56.
    파일만 막고 통로를 안 막은 형태다.

소비 파손 0 확인 — public-probe 전수 grep 에서 `consensus.<필드>` 접근 **0건**.
`PublicStockReport.tsx:4935` 는 destructure 후 useMemo 의존성 배열에만 있고 렌더 경로가 없다.
`:402/548/564` 는 SAMPLE 상수(하드코딩 문자열)라 발행본과 무관하다.

원본 `data/` 는 그대로 둔다 — 오퍼레이터·백엔드 산식은 계속 쓴다. 막는 것은 **발행**뿐이다.

🚨 2026-12-12 — recommendation / timing **strip 추가** (PM 승인 "공개 발행본의 추천 글자부터 지운다").

종전 이 자리에는 "recommendation = 페이지 소비 중, RULE 7 별도 검토 큐" 라고 적혀 있었다. 실측(12/12):
  · 라이브 blob 2파일(recommendations.json · portfolio.json) 각 78건 전부가 두 키를 들고 나갔다.
    recommendation = CAUTION 16 · WATCH 56 · AVOID 6
    timing.action  = BUY 39 · STRONG_BUY 9 · HOLD 20 · SELL 9 · STRONG_SELL 1 (label "매수 고려" 등,
    timing_score · reasons 에 "AI 상승확률" 문구 포함) — 자체 산식의 매수·매도 표시가 무인증 공개였다.
  · 소비 파손 0 확인 — public-probe 81파일에서 두 값 읽기 0건, www.alphanest.kr 17페이지가 내려 주는
    스크립트 묶음 72개(8.7MB)에서 단수형 recommendation · timing_score · .timing 출현 0건.
  · 값 전체 깊이 검색에서 매수·매도 성격 문자열이 든 자리는 이 두 키뿐이었다(다른 경로 0).
  · 알려진 부수 효과: vercel-api 챗 문맥(chat.py · chat_hybrid/brain_client.py)이 공개 portfolio.json 을
    기본 주소로 읽는다. 발행 뒤 그 문맥의 판정·타이밍 칸은 비거나 "?" 가 된다(등급·Brain 칸은 7/23 부터 이미 "?").

원본 `data/` 는 그대로 둔다 — VAMS · 페이퍼 트랙 · 오퍼레이터는 계속 쓴다. 막는 것은 **발행**뿐이다.

🚨 2026-12-12 (2차) — 내부 값 5종 strip 추가 (PM 승인). safety_pct · factor_z · promoted_by ·
data_quality_fixes · dart_business_analysis.business_health_score. 소비 파손 0 확인 — 라이브 스크립트 묶음과
public-probe 에서 출현 0건. 부수 효과: chat_hybrid/brain_client.py 의 "DART 건전성" 한 줄이 공개본 기준으로는
더 이상 나오지 않는다(None 가드가 있어 오류는 없다).

🚨 2026-12-12 (3차) — 자체 점수 5종 strip 추가 (PM 승인 "확인 후 지우기"). technical.technical_score ·
flow.flow_score · sentiment.score · dart_related_party.related_party_risk_score ·
dart_litigation.litigation_risk_score. 소비 0 확인 — 라이브 스크립트 묶음·public-probe 에서 키 이름 출현 0건,
vercel-api 에서 공개본의 이 값을 읽는 곳 0건(stock.py 는 같은 이름을 자체 계산하고, brain_breakdown.py 는
7/23 부터 비어 있는 verity_brain 쪽을 읽는다).
🚫 pbr_normalized_neutral 은 **지우지 않는다** — 점수가 아니라 정직성 표시다. 이 표시가 붙은 36/78 건은
pbr 이 전부 1.0 인데 실제 값이 아니라 결측을 메운 자리값이다(verity_brain.py 가 None·0 이하를 1.0 으로 바꾼다).
표시를 지우면 자리값이 사실처럼 보인다. 고칠 방향은 표시 삭제가 아니라 공개본 pbr 을 비우는 것(PM 판단 대기).

신규 held 점수 필드 추가 시 STRIP_KEYS 갱신 또는 STRIP_PAT 로 자동 포착.
"""
from __future__ import annotations

import json
import re
import sys

# 명시 strip — 자체 점수 / 산식 분해 / ML 예측 / LLM 서술 / 내부 라우팅
STRIP_KEYS = {
    "verity_brain", "raw_brain_score", "brain_score_pre_macro", "score_breakdown",
    "ai_verdict", "safety_score", "us_fscore", "fscore_deltas", "lynch_kr",
    "timing_signal", "multi_factor", "prediction", "confidence", "backtest",
    "trade_plan", "gold_insight", "silver_insight", "macro_multiplier",
    "quant_factors", "overrides_applied", "quadrant_info", "value_chain",
    "external_risk", "commodity_margin", "niche_data", "insider_sentiment",
    "social_sentiment", "equity_research_brief", "_gemini_model", "rec_price",
    "account_route",
    # Source-alignment diagnostics stay in the authenticated operator payload.
    "source_alignment", "fundamental_source_evidence", "_source_evidence", "_source_identity",
    "analysis_change", "evidence_snapshot", "rec_price_evidence", "analysis_changes",
    # 2026-08-03 display_verdict 게이트 — LLM 합의 원본(참고 관측)은 비공개.
    # display_verdict 자체는 STRIP_PAT(r"verdict") 자동 포착. recommendation 도 2026-12-12 부터 strip(아래).
    "analyst_view",
    # 🚨 2026-08-21 — 이월 자기신고 스탬프(api/main.py MERGE). 오퍼레이터 진단용이다.
    #   `frozen_fields` 가 verity_brain·overrides_applied·multi_factor 를 **이름으로**
    #   담는데 셋 다 이미 STRIP_KEYS 대상 = 값은 막고 구조 이름은 새는 형태가 된다.
    #   공개 Blob 계약은 "팩트+뉴스" 이고 이월 여부는 그 밖이다.
    "_carried",
    # Internal fundamental-filter/scoring diagnostic; retain only in operator inputs.
    "_turnaround",
    # 2026-08-04 신호 필터 F2·F3 진단 flag (PREREG_SIGNAL_FILTERS) — 자체 산식 파생, 오퍼레이터 전용.
    "value_guards",
    # 🚨 2026-08-18 애널리스트 컨센서스 3키 (PM 결정 — 공개 발행 금지, 백엔드 유지).
    #   consensus = 목표가·투자의견·실적추정 (KR 브로커 + KIS). 7/21 판정의 동일 법적 class.
    #   analyst_consensus = rec 최상위 사본(20건). equity_research_brief 안의 것은 그 키가
    #     이미 STRIP_KEYS 에 있어 함께 빠진다.
    #   analyst_report_summary = recent_reports[].target_price (7건) 보유.
    "consensus", "analyst_consensus", "analyst_report_summary",
    # 2026-08-20 — yfinance 컨센서스 오퍼레이터 주입분(api/main.py). 원본 파일이 manifest
    #   `banned` 이므로 파생 필드도 같은 class 다. 이름이 달라 위 키에 안 걸린다.
    "analyst_consensus_yf",
    # 🚨 2026-12-12 판정 글자 2키 (PM 승인 — 공개 발행 금지, 백엔드 유지).
    #   recommendation = Brain 등급에서 온 최종 배지 문자열.
    #   timing = action(BUY·SELL 등) · label("매수 고려" 등) · timing_score · reasons.
    #   timing_signal 은 위에 이미 있으나 이름이 달라 timing 은 걸리지 않았다.
    "recommendation", "timing",
    # 🚨 2026-12-12 내부 값 4키 (PM 승인 "5종도 지우기" — 공개 발행 금지, 백엔드 유지).
    #   실측(12/12 발행본 2파일 각 78건): safety_pct 40 · factor_z 40 · promoted_by 20 · data_quality_fixes 36.
    #   safety_pct = 안심점수 분위(하위 20% 배제 게이트의 입력) · factor_z = 요소별 표준점수 ·
    #   promoted_by = 멀티배거 선별 표시(사전등록 문서 이름 포함) · data_quality_fixes = 내부 보정 기록.
    #   다섯 번째 = dart_business_analysis.business_health_score 는 중첩 키라 _sanitize_rec 에서 뺀다.
    "safety_pct", "factor_z", "promoted_by", "data_quality_fixes",
}
# 패턴 백스톱 — 미래 추가 점수/등급/판정 필드 누출 방지 (팩트 미포착)
STRIP_PAT = re.compile(r"brain|score_break|verdict|fscore|lynch", re.IGNORECASE)


# sentiment 내부 슬림 (2026-08-04, PM "낭비는 확실히 아껴") — 공개 소비 실측:
# PublicNewsTab 등이 쓰는 하위 필드 = headline_count·top_headline_links 뿐.
# detail(13소스 세부, 항목당 ~2.7KB) = 공개 소비 0 + 내부 신호 구조 노출(봉인 정합) → strip.
# top_headlines(links 와 중복 텍스트) = 소비 0 → strip. 전송(br/gzip) 기준 파일 ~15-20% 절감.
# 2026-12-12 — score(자체 감성 점수, 78/78) 제외. 라이브 스크립트는 top_headline_links 만 읽는다.
_SENTIMENT_KEEP = {"positive", "negative", "neutral", "headline_count", "top_headline_links"}

# 중첩 자체 점수 (2026-12-12 PM 승인). 부모 dict 는 남기고 점수 키만 뺀다.
#   실측(발행본 78건): technical_score 78 · flow_score 78 · related_party_risk_score 27 ·
#   litigation_risk_score 27 · business_health_score 27(#693 에서 이미 제거, 여기로 합침).
_NESTED_STRIP = {
    "dart_business_analysis": frozenset(("business_health_score",)),
    "technical": frozenset(("technical_score",)),
    "flow": frozenset(("flow_score",)),
    # 2026-12-12 (4차, PM 승인 "의심 문장 지우기") — LLM 이 쓴 판단 문장과 위험 수준 표시.
    #   실측(발행본 63건 중 dart_related_party 27건): tunneling_flags 내용 있는 종목 22 · 문장 64 ·
    #   그중 의심·편취·가능성 류 낱말 23 / summary 27문장 중 26 이 같은 낱말 포함 / severity high 6.
    #   실명 회사에 붙은 미검증 의심 문장이 무인증 공개였다. major_transactions(사실 92문장, 판단 낱말 0)는 남긴다.
    #   dart_litigation 은 severity 표시만 뺀다(소송·우발부채·제재 목록과 summary 는 사실 서술).
    #   화면이 읽는 사실 목록은 별도 파일 kr_forensics_public.json 이며 이 필드들이 처음부터 없다.
    "dart_related_party": frozenset(("related_party_risk_score", "tunneling_flags",
                                     "severity", "summary")),
    "dart_litigation": frozenset(("litigation_risk_score", "severity")),
}


def _sanitize_rec(rec: dict) -> dict:
    out = {k: v for k, v in rec.items()
           if k not in STRIP_KEYS and not STRIP_PAT.search(k)}
    sec = out.get("sec_financials")
    if isinstance(sec, dict):
        out["sec_financials"] = {k: v for k, v in sec.items()
                                 if k not in ("_source_evidence", "_source_identity")}
    # 2026-12-12 — 중첩된 자체 점수만 뺀다. 같은 dict 의 사실·서술 필드는 남긴다(_NESTED_STRIP).
    for parent, drop in _NESTED_STRIP.items():
        child = out.get(parent)
        if isinstance(child, dict) and drop & child.keys():
            out[parent] = {k: v for k, v in child.items() if k not in drop}
    s = out.get("sentiment")
    if isinstance(s, dict):
        out["sentiment"] = {k: v for k, v in s.items() if k in _SENTIMENT_KEEP}
    return out


def main(path: str) -> int:
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"sanitize_recommendations: 로드 실패({e}) — 원본 유지, skip")
        return 0

    stripped_total = 0
    n_recs = 0
    if isinstance(doc, list):
        recs = doc
    elif isinstance(doc, dict) and isinstance(doc.get("recommendations"), list):
        recs = doc["recommendations"]
    elif isinstance(doc, dict):
        # ticker-keyed dict {TICKER:{...}} — 값이 rec dict 면 sanitize (fail-CLOSED, IP 누출 방지).
        # 🚨 형식 미인지로 skip = fail-open = held 점수 raw 발행 = 스크립트 존재 이유 위배.
        recs = None
        for k, v in list(doc.items()):
            if isinstance(v, dict):
                before = len(v)
                doc[k] = _sanitize_rec(v)
                stripped_total += before - len(doc[k])
                n_recs += 1
    else:
        print("sanitize_recommendations: list/dict 아님 — 원본 유지, skip")
        return 0

    if recs is not None:
        for i, r in enumerate(recs):
            if isinstance(r, dict):
                before = len(r)
                recs[i] = _sanitize_rec(r)
                stripped_total += before - len(recs[i])
        n_recs = len(recs)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))

    print(f"sanitize_recommendations: {n_recs} recs · held/IP 키 {stripped_total}개 strip 완료")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: sanitize_recommendations.py <path/to/recommendations.json>")
        sys.exit(1)
    sys.exit(main(sys.argv[1]))
