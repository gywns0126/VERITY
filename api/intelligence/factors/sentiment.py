"""Sentiment score — 13-source composite (Brain Signal Plan v0.2 Phase B).

원본: api/intelligence/verity_brain.py:1295-1514 (분해 전).
"""
from __future__ import annotations

import math
from typing import Any, Dict

from api.intelligence.factors._common import _clip, _load_constitution


def _compute_sentiment_score(
    stock: Dict[str, Any],
    portfolio: Dict[str, Any],
) -> Dict[str, Any]:
    """심리/감성 기반 종합 점수 (0~100)."""
    const = _load_constitution()
    w = (const.get("sentiment_score") or {}).get("weights") or {}

    sent = stock.get("sentiment", {})
    news_score = sent.get("score", 50)

    x_sent = portfolio.get("x_sentiment", {})
    x_score = x_sent.get("score", 50) if x_sent else 50

    macro = portfolio.get("macro", {})
    # 2026-06-23 US 스코어 타당성 보정 — sentiment.py 가 전부 KR-매크로 기준이라 US 종목 왜곡.
    # KR-전용 시그널(market_mood KR판/fx_sentiment/global_index_decoupling/geopolitical)을 US 는 중립화.
    # market_mood_us(macro_data 가 USD/JPY 기준으로 별도 빌드) 사용. RULE 7 = curve-fit 아닌 KR-편향 결함 제거.
    is_us = str(stock.get("currency") or "").upper() == "USD"
    mood_score = macro.get("market_mood_us" if is_us else "market_mood", {}).get("score", 50)

    cons = stock.get("consensus", {})
    opinion_num = cons.get("investment_opinion_numeric")
    opinion_source = "consensus.investment_opinion_numeric"
    if opinion_num is not None:
        try:
            cons_opinion_score = _clip(float(opinion_num) * 20)
        except (TypeError, ValueError):
            opinion_source = "neutral_invalid_opinion"
            cons_opinion_score = 50.0
    else:
        # 2026-05-19 S4 fix — US 종목 fallback (equity_research_brief.recommendation_mean).
        # 진단: stock.consensus.investment_opinion_numeric 가 US 15/15 None (KIS 미작동) →
        # cons_opinion_score 50 평면 → sentiment_score US 변별력 손실.
        # equity_research_brief.analyst_consensus.recommendation_mean (1=Strong Buy ~
        # 5=Strong Sell, Yahoo/SEC 표준) 활용. KIS scale (5=Strong Buy~1=Sell) 와
        # 역방향 → 변환: kr_equivalent = 6 - rec_mean → score = equivalent * 20.
        # M1/C2/E1 와 동일 path mismatch 패턴.
        ac = (stock.get("equity_research_brief") or {}).get("analyst_consensus") or {}
        rm = ac.get("recommendation_mean")
        if isinstance(rm, (int, float)) and 0 < rm <= 5:
            opinion_source = "equity_research_brief.analyst_consensus.recommendation_mean"
            cons_opinion_score = _clip((6.0 - float(rm)) * 20.0)
        else:
            opinion_source = "neutral_missing_opinion"
            cons_opinion_score = 50.0

    # 크립토 매크로 센서 반영 (보조 가중치)
    crypto = portfolio.get("crypto_macro", {})
    crypto_temp = 50.0
    if crypto.get("available"):
        comp = crypto.get("composite", {})
        crypto_temp = comp.get("score", 50)

    # CNN Fear & Greed (주식시장 심리)
    mfg = portfolio.get("market_fear_greed", {})
    mfg_score = 50.0
    if mfg.get("ok"):
        mfg_score = float(mfg.get("value", 50))

    social = stock.get("social_sentiment") or {}
    social_score = social.get("score", 50) if social else 50

    # ── 6 신규 sub-component (Brain Signal Plan v0.2 Phase B, 2026-05-16) ──
    # 32 미반영 시그널 통합. 각 sub 50 = 중립, > 50 = 위험회피·우호 / < 50 = 우려.

    # 1) fx_sentiment — USD/KRW change_pct (KR 외인 자금 신호). US 무관 → 중립(2026-06-23 US 보정).
    fx_chg = None if is_us else (macro.get("usd_krw") or {}).get("change_pct")
    if fx_chg is not None:
        try:
            fx_chg_f = float(fx_chg)
            # |chg| 0%→50, |1%|→35, |2%|→20 (역방향 penalty)
            fx_sentiment = max(0, 50 - abs(fx_chg_f) * 15)
        except (TypeError, ValueError):
            fx_sentiment = 50.0
    else:
        fx_sentiment = 50.0

    # 2) commodity_sentiment — WTI·gold·copper composite (역상관 가중)
    wti_chg = (macro.get("wti_oil") or {}).get("change_pct") or 0
    gold_chg = (macro.get("gold") or {}).get("change_pct") or 0
    copper_chg = (macro.get("copper") or {}).get("change_pct") or 0
    try:
        # 원유 상승 = 인플레 우려(낮음) / 금 상승 = 위험회피(낮음) / 구리 상승 = 경기 우호(높음)
        commodity_sentiment = _clip(
            50 - float(wti_chg) * 2 - float(gold_chg) * 3 + float(copper_chg) * 2
        )
    except (TypeError, ValueError):
        commodity_sentiment = 50.0

    # 3) global_index_decoupling — NASDAQ vs KOSPI gap (KR 단독 약세 신호). US 무관 → 중립(2026-06-23 US 보정).
    if is_us:
        global_index_decoupling = 50.0
    else:
        nq_chg = (macro.get("nasdaq") or {}).get("change_pct") or 0
        kospi_chg = ((portfolio.get("market_summary") or {}).get("kospi") or {}).get("change_pct") or 0
        try:
            gap = float(nq_chg) - float(kospi_chg)
            # gap 0 = 동조화 (50점) / gap +3 (KR 단독 약세) = 30 / gap -3 = 70
            global_index_decoupling = _clip(50 - gap * 5)
        except (TypeError, ValueError):
            global_index_decoupling = 50.0

    # 4) geopolitical_score — 한국 시장 지정학 민감도(코드 명시). US 무관 → 중립(2026-06-23 US 보정).
    if is_us:
        geopolitical_score = 50.0
    else:
        # 2026-07-20 감사 P1: 기존 geo.get("events")는 생산자(alert_engine.build_geopolitical_hotspots)
        # 스키마에 없는 키 → geo_severity 항상 0 → 전 종목 영구 50(최대 신규가중 0.060 무효·타 신호 희석).
        # 생산자의 실제 per-ticker 분류(sanctioned_exposure/china_high_exposure)를 조회해 교정.
        # 새 severity 산식이 아니라 생산자 기존 분류 flag 를 score 밴드로 매핑(band 값은 잠정, RULE7 큐).
        geo = portfolio.get("geopolitical_hotspots") or {}
        tk = str(stock.get("ticker") or "")
        sanctioned = {str(x.get("ticker")) for x in (geo.get("sanctioned_exposure") or []) if isinstance(x, dict)}
        china_high = {str(x.get("ticker")) for x in (geo.get("china_high_exposure") or []) if isinstance(x, dict)}
        if tk and tk in sanctioned:
            geopolitical_score = 30.0   # 제재국 노출 flagged
        elif tk and tk in china_high:
            geopolitical_score = 40.0   # 중국 고노출 flagged
        else:
            geopolitical_score = 50.0   # 중립

    # 5) macro_headlines — bloomberg/news headlines sentiment 평균
    macro_headlines = 50.0
    headlines = portfolio.get("bloomberg_google_headlines") or portfolio.get("headlines") or []
    if isinstance(headlines, list) and headlines:
        # 단순 카운트 기반 (negative keywords 감지)
        neg_words = ("recession", "crash", "panic", "war", "rate hike", "default", "bankrupt",
                     "위기", "폭락", "전쟁", "디폴트", "파산")
        pos_words = ("rally", "boom", "surge", "growth", "rate cut",
                     "상승", "호조", "낙관", "금리 인하")
        score = 50.0
        # 2026-06-17 fix: substring 매칭(war in Warner/Aware/Software) → spurious. ASCII 키워드는
        # 단어경계, 헤드라인당 neg/pos 각 1회만 카운트(중복 가산 제거).
        import re as _re

        def _kw_hit(words, text):
            for kw in words:
                if kw.isascii():
                    if _re.search(rf"(?<![a-z]){_re.escape(kw)}(?![a-z])", text):
                        return True
                elif kw in text:  # 한글은 \b 무효 — substring (복합어 오탐 위험 낮음)
                    return True
            return False

        # 주의: 함수 scope 의 w (weights dict) 와 변수명 충돌 회피 — kw 사용
        for h in headlines[:20]:
            title = (h.get("title") or "").lower()
            if _kw_hit(neg_words, title):
                score -= 2
            if _kw_hit(pos_words, title):
                score += 2
        macro_headlines = _clip(score)

    # 6) market_horizon_link — V2.1 cycle_stage 매핑 (역설적 — euphoria 낮음, panic 높음 = 역발상)
    mh = portfolio.get("market_horizon") or {}
    cycle = mh.get("cycle_stage")
    horizon_map = {
        "panic": 85, "capitulation": 90, "early_correction": 70,
        "recovery": 60, "normal": 50, "expansion": 45,
        "late_cycle": 35, "euphoria": 25,
    }
    market_horizon_link = horizon_map.get(cycle, 50.0)

    components = {
        # 기존 7
        "news_sentiment": news_score,
        "x_sentiment": x_score,
        "market_mood": mood_score,
        "consensus_opinion": cons_opinion_score,
        "crypto_macro": crypto_temp,
        "market_fear_greed": mfg_score,
        "social_sentiment": social_score,
        # 신규 6 (Brain Signal Plan v0.2 Phase B)
        "fx_sentiment": fx_sentiment,
        "commodity_sentiment": commodity_sentiment,
        "global_index_decoupling": global_index_decoupling,
        "geopolitical_score": geopolitical_score,
        "macro_headlines": macro_headlines,
        "market_horizon_link": market_horizon_link,
    }

    # 가중치 합 = 1.000 hard-wire (post-hoc normalize 폐기, audit 가능성).
    # 2026-05-16 Phase B 13 component 권장값 (Perplexity 자문 기반):
    #   - MSCI Multi-Factor / Bloomberg Intelligence prior normalization 모범.
    #   - 기존 7-source 합 0.93 (1.0 미만) 결함 정정 + 신규 6 source 편입.
    #   - retail (x + social) 21% → RETAIL_CAP_BASE 22% 미만 (정상 운영 dead),
    #     meme trigger 시만 RETAIL_CAP_MEME 18% 동적 강화 (Phase 2 TODO).
    #   - geopolitical 0.060 가장 큰 신규 비중 (한국 시장 지정학 민감도).
    # ── 2026-08-15 구조 재편 (PREREG_FORMULA_RESTRUCTURE_2026_08_15, RULE 7 1회·PM 승인) ──
    # 시장 레벨 9요소 가중 0 — 같은 날 전 종목 동일값은 횡단면 순위에 산술적으로 기여 0
    # (115일 실측 + Perplexity Q2: "market-level 신호는 timing/exposure 레이어로").
    # 컴포넌트 13종의 계산·기록은 전부 유지 — 관측과 시장 레이어 소비는 불변.
    # 선별 기여 = 종목 레벨 4요소만: news .175 / consensus_opinion .10 / social .085 /
    # geopolitical .06 (노출 flag 기반이라 종목 레벨 — Q2 의 상호작용 형태) → 아래 norm 이
    # 재정규화 (실효 .4167/.2381/.2024/.1429).
    # 🚨 constitution sentiment_score.weights 와 반드시 동기 — 여기 fallback 만 살아 있으면
    # constitution 편집을 이 dict 가 부활시킨다. 구 가중(시장 9): x .125 / market_mood .125 /
    # crypto .065 / fear_greed .065 / headlines .05 / fx .05 / commodity .04 / decoupling .04 /
    # horizon_link .02 — 복원은 prereg rollback 절차로만.
    _default_w = {
        # 종목 레벨 4 (선별 기여)
        "news_sentiment": 0.175, "consensus_opinion": 0.100,
        "social_sentiment": 0.085, "geopolitical_score": 0.060,
        # 시장 레벨 9 (가중 0 — 계산·기록만)
        "x_sentiment": 0.0, "market_mood": 0.0, "crypto_macro": 0.0,
        "market_fear_greed": 0.0, "fx_sentiment": 0.0, "commodity_sentiment": 0.0,
        "global_index_decoupling": 0.0, "macro_headlines": 0.0, "market_horizon_link": 0.0,
    }
    _MARKET_LEVEL_EXCLUDED = (
        "x_sentiment", "market_mood", "crypto_macro", "market_fear_greed", "fx_sentiment",
        "commodity_sentiment", "global_index_decoupling", "macro_headlines", "market_horizon_link",
    )
    active_w = {}
    w_sum = 0.0
    for key in components:
        weight = w.get(key, _default_w.get(key, 0))
        active_w[key] = weight
        w_sum += weight

    # ── Brain Audit §12 (production 오심 #1, 삼성전자 2026-04-13): ──
    # consensus_opinion ≥ 95 (만점 직전 과열) → 호재 소진 패턴 → 가중치 ×0.7 dampen.
    # 외국인 매도 반전 시점 자주 출현 — 컨센서스 100점 자체가 contrarian 신호.
    if components.get("consensus_opinion", 50) >= 95:
        original_w = active_w.get("consensus_opinion", 0)
        active_w["consensus_opinion"] = original_w * 0.7
        w_sum = w_sum - original_w + active_w["consensus_opinion"]

    total = 0.0
    if w_sum > 0:
        norm = 1.0 / w_sum
        for key, val in components.items():
            total += val * active_w.get(key, 0) * norm

    # ── Retail sentiment 그룹 cap (Brain Audit §1-C, 2026-05-16 Perplexity 자문 후 변경) ──
    # x_sentiment + social_sentiment 합산 기여가 RETAIL_CAP 초과 시 제한.
    # 13-source 권장 weight (x 0.125 + social 0.085 = 0.21) 에서 정상 운영 시 cap 22% 미발동.
    # meme trigger (x>0.7 AND social>0.7 AND volume_spike>2σ) 시 RETAIL_CAP_MEME 18% 동적 강화 — Phase 2 TODO.
    RETAIL_GROUP_KEYS = ("x_sentiment", "social_sentiment")
    RETAIL_CAP = 0.22  # 13-source 체제 base. 정상 운영 dead (x+social 합 21%). meme 강화 후속.
    retail_excess = 0.0
    if w_sum > 0:
        norm = 1.0 / w_sum
        retail_raw_score = sum(
            components.get(k, 50) * active_w.get(k, 0) * norm
            for k in RETAIL_GROUP_KEYS
        )
        retail_cap_score = RETAIL_CAP * 100  # = 20 점
        if retail_raw_score > retail_cap_score:
            retail_excess = retail_raw_score - retail_cap_score
            total -= retail_excess

    if not isinstance(total, (int, float)) or math.isnan(total) or math.isinf(total):
        total = 0.0

    # ── G6 결측 자기신고 (PREREG_BASELINE_V1_LITERATURE_2026_08_16 §G4 → G6, 2026-08-20) ──
    # 🚨 산식 변경 0. 신고만 추가한다.
    # 왜: 이 블록은 결측 신고 필드가 **아예 없었다**. `_safe_float(x, 50.0)` 계열이 조용히
    # 중립을 채우는데 산출물에는 값만 남아, 정확히 50 이 결측 대입인지 실제 값인지
    # 구분이 불가능했다. G4 실측(66종목) — 활성 4축 중 종목당 평균 **2.00개**가 정확히 50,
    # `geopolitical_score` 는 97.0%. 그 상태에서 중립 대입은 횡단면 σ 를 3.66 으로,
    # 결측 제외 재정규(10.52) 대비 **2.88배 압축**한다.
    # 한계 명시: "정확히 50" 은 결측의 **필요조건이지 충분조건이 아니다**(실제 값이 50 일 수
    # 있다). 그래서 필드명을 missing 이 아니라 `neutral_valued` 로 둔다 — 과잉 주장 금지.
    _active_keys = [k for k in components if active_w.get(k, 0) > 0]
    _neutral = sorted(k for k in _active_keys
                      if isinstance(components.get(k), (int, float))
                      and abs(float(components[k]) - 50.0) < 1e-9)
    _aw_total = sum(active_w.get(k, 0) for k in _active_keys)
    _aw_neutral = sum(active_w.get(k, 0) for k in _neutral)

    return {
        "score": round(_clip(total)),
        "components": {k: round(v, 2) if isinstance(v, (int, float)) else v
                       for k, v in components.items()},
        "retail_cap_applied": retail_excess > 0,
        "retail_excess_score": round(retail_excess, 2),
        # 산출물 자기신고 (RULE 12) — 이 점수는 종목 레벨 4요소만 반영한다.
        "market_level_excluded": list(_MARKET_LEVEL_EXCLUDED),
        "selection_basis": "stock_level_4 (2026-08-15 재편 — PREREG_FORMULA_RESTRUCTURE)",
        # ── G6 ──
        "consensus_opinion_source": opinion_source,
        "active_axes": sorted(_active_keys),          # 🚨 분모 먼저 (RULE 13)
        "neutral_valued": _neutral,                   # 값이 정확히 50 인 활성 축
        "neutral_weight_share": round(_aw_neutral / _aw_total, 4) if _aw_total else None,
        "neutral_fill_policy": "impute_50",           # vs volatility 내부의 exclude_renormalize
        "neutral_note": (
            "정확히 50 은 결측 대입일 수도 실제 값일 수도 있다 — 생산자가 구분을 주지 않는다. "
            "이 필드는 그 모호성 자체를 신고한다. 처분 = PREREG_BASELINE_V1_LITERATURE_2026_08_16 §G6."
        ),
    }
