# -*- coding: utf-8 -*-
"""display_verdict — 배지(recommendation) 단일 소유 = Brain + 강등 전용 게이트.

2026-08-03 PM 승인 ("사이트를 뜯어 고쳐야 하는거 아닌가") — 승인 순서
(① 측정 정화 → ② 재채점 → ③ 표시 게이트)의 ③.

배경 (실측):
  rec 배지 소유자가 LLM 합의(claude_analyst → pro override → light override 3중)라
  run 간 배지 멤버가 전원 교체 수준으로 흔들림 — 2026-08-03 하루에
  16:28 산출 BUY={기아, RRC} → 20:03 산출 BUY={네이버, NEM}. 브레인 상위 12에
  없는 종목이 배지 BUY 로 노출 (판정 소유 3중화).

설계:
  base = verity_brain.grade  (red flag·macro cap 이 이미 반영된 자체 산식 최종 등급)
  게이트 = **내리기만** (올리기 불가 — 보수 단방향이라 곡선맞추기 위험 구조적 차단):
    ① base 가 BUY 이상 && grade_confidence == "soft"(임계 경계 5점 이내)
       → 한 단계 강등. 62점 턱걸이 BUY 가 74점 firm BUY 와 같은 배지를 달던 문제.
    ② base 가 BUY 이상 && timing.action == "SELL"
       → WATCH 강등. "동시 confirm 시 강한 신호" 설계 의도의 역방향(정면 충돌) 처리.
  정렬: 최종 BUY 이상 && timing.action == "BUY" → aligned=True (설계 의도의 실현 표기).
  LLM 합의는 analyst_view 로 보존 — 참고 관측으로 강등, 배지 소유권 상실 (RULE 6:
  LLM 이 최종 판단 간판을 소유하면 자체 산식 trail 이 아니라 "ChatGPT 도 하는 판단"이 간판).

불변 조건:
  · 산식 점수·가중치·임계 = 무변경 (RULE 7 — 표시 집계 레이어만 신설)
  · 강등 전용이므로 배지 등급 ≤ position_guide 적용 등급 — 배지 BUY 인데 가이드가
    "WATCH 상한 3%" 인 모순(2026-08-02 GOOGL 실측)이 구조적으로 소멸
  · 브레인 미채점 종목은 이번 회차의 매수 근거로 사용할 수 없다.

공개 노출: display_verdict 키는 publish sanitize 의 STRIP_PAT(r"verdict") 에 자동
포착되어 공개 blob 에서 제거된다. analyst_view 는 STRIP_KEYS 명시 추가 (동 커밋).
recommendation 문자열만 종전대로 공개 — 값이 정직해질 뿐 스키마 불변.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict

from api.utils.source_alignment import finite

GRADE_ORDER = ["STRONG_BUY", "BUY", "WATCH", "CAUTION", "AVOID"]
BUY_GRADES = ("STRONG_BUY", "BUY")


def buy_signal_key(stock):
    if not isinstance(stock, dict):
        return None
    ticker, currency = stock.get("ticker"), stock.get("currency")
    if isinstance(ticker, str) and ticker.strip() and currency in ("KRW", "USD"):
        return ticker, currency
    return None


def auto_buy_risk_cleared(risk):
    if not isinstance(risk, dict) or risk.get("has_critical") is not False or risk.get("auto_avoid") != []:
        return False
    # Expired observations remain in the producer's audit trail.
    details = risk.get("auto_avoid_detail", [])
    return isinstance(details, list) and all(
        isinstance(flag, dict) and flag.get("freshness") == "EXPIRED" for flag in details
    )


def _score_signature(brain):
    if not isinstance(brain, dict):
        return None
    grade, score, confidence = brain.get("grade"), brain.get("brain_score"), brain.get("grade_confidence")
    if grade not in GRADE_ORDER or not finite(score) or not 0 <= score <= 100 or confidence not in ("firm", "soft"):
        return None
    guide = brain.get("position_guide")
    if isinstance(guide, dict) and guide.get("rationale") == "분석 오류":
        return None
    return grade, score, confidence, auto_buy_risk_cleared(brain.get("red_flags"))


def capture_scored_brains(candidates, results):
    """Match this invocation's raw results before projection defaults or analyst overrides."""
    # Brain emits ticker only. Even two different currencies may not share that ticker here.
    raw = {}
    for result in results:
        if isinstance(result, dict) and isinstance(result.get("ticker"), str):
            ticker = result["ticker"]
            raw[ticker] = result if ticker not in raw else None
    counts = Counter(row.get("ticker") for row in candidates if isinstance(row, dict)
                     and isinstance(row.get("ticker"), str))
    scored = {}
    for row in candidates:
        key = buy_signal_key(row)
        if key is None or counts[key[0]] != 1:
            continue
        result = raw.get(key[0])
        signature = _score_signature(result)
        if signature is not None and result.get("currency", key[1]) == key[1]:
            scored[key] = (signature, "_carried" not in row)
    return scored


def brain_grade(stock: Dict[str, Any]) -> str | None:
    """원시 Brain 등급. 과거 포맷은 최상위 grade에 저장했다."""
    brain = stock.get("verity_brain")
    return brain.get("grade") if isinstance(brain, dict) else stock.get("grade")


def brain_score(stock: Dict[str, Any]) -> float | None:
    brain = stock.get("verity_brain")
    value = brain.get("brain_score") if isinstance(brain, dict) else None
    if not finite(value):
        value = stock.get("brain_score")
    return float(value) if finite(value) else None


def recommendation_grade(stock: Dict[str, Any]) -> str | None:
    """저장된 최종 판정을 읽고, 판정 필드가 없는 구형 자료만 Brain 등급을 쓴다."""
    if not isinstance(stock, dict):
        return None
    if "recommendation" in stock:
        return stock["recommendation"]
    if "display_verdict" in stock:
        verdict = stock["display_verdict"]
        return verdict.get("final") if isinstance(verdict, dict) else None
    return brain_grade(stock)


def recommendation_quality(stock: Dict[str, Any]) -> str:
    """Short operator note from the row's recorded provenance."""
    notes = []
    verdict = stock.get("display_verdict")
    owner = verdict.get("owner") if isinstance(verdict, dict) else None
    if owner == "unavailable":
        notes.append("최종 판정 보류 · 입력 오류")
    elif owner == "analyst_fallback":
        notes.append("Brain 미채점 · 기존 분석 의견 사용")
    prediction = stock.get("prediction")
    if isinstance(prediction, dict) and prediction.get("method") == "rule_based":
        notes.append("상승 추정치 · 규칙 기반 대체")
    mf = stock.get("multi_factor")
    if isinstance(mf, dict) and mf.get("grade") == "N/A" and mf.get("multi_score") == 50:
        notes.append("멀티팩터 계산 대체값")
    consensus = stock.get("consensus")
    if isinstance(consensus, dict) and consensus.get("score_source") == "flow_fallback":
        notes.append("컨센서스 미확인 · 수급 점수 대체")
    elif "consensus" in stock and (
            not isinstance(consensus, dict) or consensus.get("consensus_available") is False
            or not consensus.get("score_source")):
        notes.append("컨센서스 출처 미확인")
    return " / ".join(notes)

# 🚨 2026-08-18 정정 — 종전 문구는 "가설 — 자체 산식 미검증(2027-05) 미검증" 이었다.
#    그 게이트는 **폐기됐다** (`docs/VALIDATION_METHODOLOGY.md` §7-1, PM 결정 2026-08-15:
#    "실제 출력이 언제나 '더 모아라' 였다. 기다림은 결론이 아니다").
#    그런데 발행 산출물 56건 전부가 여전히 폐기된 게이트를 인용하고 있었다 —
#    죽은 전제가 코드에 남아 매 발행마다 복제되는 형태(RULE 12 가 경고한 그것).
#
#    대체 문구는 **"검증됐다" 가 아니다.** 폐기된 것은 게이트이지 미검증 사실이 아니며,
#    대체 게이트(§7-3)는 아직 PM 승인 대기다. 그래서 죽은 날짜를 빼고 현 상태만 적는다.
_VALIDATION_NOTE = "가설 — 자체 산식, 사전등록 검정 미통과 (검증 틀 v2 §7-3 승인 대기)"
_RATE_SHIELD_THRESHOLD = 4.5  # 미 10Y 금리 방패 임계 (B1+B2 2026-05-18 등록 상수 — 재정의 아님)


def _demote(grade: str, steps: int = 1) -> str:
    try:
        i = GRADE_ORDER.index(grade)
    except ValueError:
        return "WATCH"
    return GRADE_ORDER[min(i + steps, len(GRADE_ORDER) - 1)]


# F1 pullback_hold 임계 — 직전 5거래일 +15% 이상 급등 (PREREG_SIGNAL_FILTERS §F1, LOCKED)
_PULLBACK_SURGE_PCT = 15.0


def _trigger_condition(stock: Dict[str, Any], final: str, base: str,
                       timing_action: Any) -> Dict[str, Any] | None:
    """F1 조건부 신호 (PREREG_SIGNAL_FILTERS_2026_08_04 §F1 — 표시 전용, 산식 불변).

    사례 = 기아: 시스템 "BUY" vs 오퍼레이터 "MA20 회복 후 분할" — 시스템이 발동 조건을
    말하지 못하던 갭. 대상 = 최종 배지 WATCH ∧ brain_score ≥ 60.
    유형 판정 = 등록 문서 나열 순 first-match (결정론): ma20_reclaim → timing_align →
    pullback_hold. 전 조건 일봉 산술만 — LLM 재량 0 (RULE 6). v0 = 표시 전용,
    집행 연결(E1 확장) = 별도 재등록.
    """
    vb = stock.get("verity_brain") or {}
    brain_score = vb.get("brain_score")
    if final != "WATCH" or not isinstance(brain_score, (int, float)) or brain_score < 60:
        return None
    tech = stock.get("technical") or {}
    price = tech.get("price") or stock.get("current_price")
    ma20 = tech.get("ma20")
    if isinstance(price, (int, float)) and isinstance(ma20, (int, float)) \
            and ma20 > 0 and price < ma20:
        return {"type": "ma20_reclaim", "ma20": round(float(ma20)), "price": round(float(price)),
                "message": f"MA20({round(float(ma20)):,}) 회복 시 관심 승격"}
    if base in ("STRONG_BUY", "BUY") and timing_action != "BUY":
        return {"type": "timing_align", "message": "타이밍 정렬 시 aligned 후보"}
    r5 = tech.get("return_5d_pct")
    if isinstance(r5, (int, float)) and r5 >= _PULLBACK_SURGE_PCT \
            and isinstance(price, (int, float)):
        return {"type": "pullback_hold", "prev_close": round(float(price)), "surge_5d_pct": r5,
                "message": f"되돌림에서 {round(float(price)):,} 유지 확인"}
    return None


def apply_display_verdict(stock: Dict[str, Any]) -> Dict[str, Any]:
    """analyzed 레코드 1건의 배지를 Brain 소유로 교정 (in-place, 반환 동일 객체).

    파이프라인 최종 지점(모든 LLM override 이후, portfolio 저장 직전)에서 호출한다 —
    이보다 앞이면 pro/light override 가 다시 덮어써 게이트가 무효화된다.
    """
    vb = stock.get("verity_brain") or {}
    base = vb.get("grade")
    analyst_view = stock.get("recommendation")

    if base not in GRADE_ORDER:
        # Standalone readers can show a sourced analyst opinion; the analysis batch
        # separately requires a current Brain score before admitting a new entry.
        stock["display_verdict"] = {
            "final": analyst_view, "base_grade": None, "gates": ["brain_ungraded"],
            "analyst_view": analyst_view, "aligned": False,
            "owner": "analyst_fallback", "validation": _VALIDATION_NOTE,
        }
        return stock

    final = base
    gates = []

    if final in ("STRONG_BUY", "BUY") and vb.get("grade_confidence") == "soft":
        final = _demote(final)
        gates.append("soft_boundary")  # 임계 경계권 — 승격 차단

    timing_action = (stock.get("timing") or {}).get("action")
    if final in ("STRONG_BUY", "BUY") and timing_action == "SELL":
        final = "WATCH"
        gates.append("timing_conflict")  # 펀더멘털 우위 · 기술 역배열 충돌

    aligned = final in ("STRONG_BUY", "BUY") and timing_action == "BUY"

    stock["analyst_view"] = analyst_view
    stock["recommendation"] = final
    stock["display_verdict"] = {
        "final": final, "base_grade": base, "gates": gates,
        "analyst_view": analyst_view, "aligned": aligned,
        "owner": "brain", "validation": _VALIDATION_NOTE,
    }
    trig = _trigger_condition(stock, final, base, timing_action)
    if trig:
        stock["display_verdict"]["trigger_condition"] = trig
    return stock


def _withhold_verdict(stock, analyst_view, reason, prior_final=None, scored_grade=None):
    grades = (analyst_view, brain_grade(stock), prior_final, scored_grade)
    final = next((grade for grade in ("AVOID", "CAUTION") if grade in grades), "WATCH")
    stock["analyst_view"] = analyst_view
    stock["recommendation"] = final
    stock["display_verdict"] = {
        "final": final, "base_grade": None, "gates": [reason], "analyst_view": analyst_view,
        "owner": "unavailable", "aligned": False, "validation": _VALIDATION_NOTE,
    }


def apply_analysis_verdicts(analyzed, scored):
    """Correct each final badge independently. Receipts live for this invocation only."""
    counts = Counter(buy_signal_key(stock) for stock in analyzed)
    verified = {}
    for stock in analyzed:
        if not isinstance(stock, dict):
            continue  # No recommendation to display or admit.
        key = buy_signal_key(stock)
        analyst_view = stock.get("recommendation")
        prior_verdict = stock.get("display_verdict")
        prior_final = prior_verdict.get("final") if isinstance(prior_verdict, dict) else None
        evidence = scored.get(key)
        scored_grade = evidence[0][0] if evidence else None
        try:
            if not evidence or counts[key] != 1 or _score_signature(stock.get("verity_brain")) != evidence[0]:
                _withhold_verdict(stock, analyst_view, "brain_not_scored_this_run", prior_final, scored_grade)
                continue
            (base, _, _, clear), fresh = evidence
            apply_display_verdict(stock)
            final = stock["display_verdict"]["final"]
            if final in BUY_GRADES:
                if not clear:
                    _withhold_verdict(stock, analyst_view, "critical_risk_not_cleared", prior_final, scored_grade)
                elif fresh and "_carried" not in stock:
                    verified[key] = (base, final)
        except Exception as exc:
            # The display helper can already have mutated the badge before failing.
            _withhold_verdict(stock, analyst_view, "display_verdict_error", prior_final, scored_grade)
            print(f"  [display_verdict] {key!r}: {type(exc).__name__}")
    return verified


def build_system_action(portfolio: Dict[str, Any], analyzed) -> Dict[str, Any]:
    """시스템 작용 요약 — 매크로·게이트가 지금 파이프라인에 미치는 실작용의 집계 (표시 전용).

    2026-08-03 PM ("/macro 1번 패널"): 매크로 페이지가 지표 나열에 그침 — "그래서 시스템이
    지금 뭘 하고 있나"를 한 패널로. 산식 불변 — 이미 산출된 값의 집계만.
    소비처 = 오퍼레이터 사이트(알파파운더) SystemActionPanel. 공개 blob 에서는
    sanitize STRIP_KEYS("system_action") 로 제거 (오퍼레이터 전용).
    """
    from datetime import datetime, timedelta, timezone
    _kst = timezone(timedelta(hours=9))

    macro = portfolio.get("macro") or {}
    us10 = (macro.get("us_10y") or {}).get("value")
    vb_top = portfolio.get("verity_brain") or {}
    mo = vb_top.get("macro_override") or []
    if isinstance(mo, dict):
        mo = [mo]
    # 2026-08-06 — 미 10Y 규칙은 yield_defense(등급 차단) → yield_observation(사이징)으로 교체.
    # 구 mode 도 계속 인식한다: 과거 발행 portfolio.json 을 다시 읽을 때 패널이 비지 않게.
    shield = next((o for o in mo if isinstance(o, dict)
                   and o.get("mode") in ("yield_observation", "yield_defense", "kr_rate_defense")), None)
    shield_on = shield is not None or (isinstance(us10, (int, float)) and us10 >= _RATE_SHIELD_THRESHOLD)

    quadrant: Dict[str, Any] = {}
    try:
        from api.intelligence.verity_brain import detect_economic_quadrant
        q = detect_economic_quadrant(portfolio) or {}
        quadrant = {k: q.get(k) for k in ("quadrant", "label", "favored", "unfavored")
                    if q.get(k) is not None}
    except Exception:  # 표시 데이터가 파이프라인을 못 죽인다
        pass

    mults = sorted(m for m in ((s.get("macro_multiplier") or {}).get("multiplier")
                               for s in analyzed) if isinstance(m, (int, float)))
    buys = [s for s in analyzed if s.get("recommendation") in ("STRONG_BUY", "BUY")]

    # 금리 축이 지금 실제로 하는 일 = 사이징 페널티. 등급 상한은 kr_rate_defense 만 남았다.
    _cap = (shield or {}).get("max_grade")
    _ypens = sorted(p for p in ((s.get("macro_multiplier") or {}).get("yield_penalty")
                                for s in analyzed) if isinstance(p, (int, float)))
    _ypen = _ypens[len(_ypens) // 2] if _ypens else None
    _ypct = next((v for v in ((((s.get("macro_multiplier") or {}).get("inputs") or {})
                               .get("us_10y_percentile")) for s in analyzed)
                  if isinstance(v, (int, float))), None)
    if not shield_on:
        _effect = "미발동"
    elif _cap:
        _effect = f"발동 중 — 등급 상한 {_cap} · 현금 비중 확대 권고"
    elif _ypen:
        _effect = f"발동 중 — 등급 무영향, 포지션 사이징 −{_ypen * 100:.1f}%p"
    else:
        _effect = "발동 중 — 등급 무영향(관측). 사이징 반영분 없음"

    return {
        "as_of": datetime.now(_kst).isoformat(timespec="seconds"),
        "rate_shield": {
            "on": bool(shield_on),
            "us_10y": us10,
            "threshold": _RATE_SHIELD_THRESHOLD,
            "grade_cap": _cap,                 # 2026-08-06 이후 미 10Y 단독이면 None(관측)
            "sizing_penalty": _ypen,           # 사이징 배율에서 깎인 폭 (중앙값)
            "us_10y_percentile": _ypct,        # 실측 252일 분포 내 위치
            "label": (shield or {}).get("label") or ("금리 관측" if shield_on else None),
            "effect": _effect,
        },
        "quadrant": quadrant,
        "macro_multiplier_median": (mults[len(mults) // 2] if mults else None),
        "verdict_gate": {
            "buy_count": len(buys),
            "aligned": [s.get("ticker") for s in buys
                        if (s.get("display_verdict") or {}).get("aligned")],
            "gated_count": sum(1 for s in analyzed
                               if (s.get("display_verdict") or {}).get("gates")),
            "owner": "brain",
        },
        "validation": _VALIDATION_NOTE,
        "_note": "표시 전용 · 산식 불변 — 이미 산출된 작용값의 집계 (오퍼레이터)",
    }
