// 공유 타입 — portfolio_full(/api/admin authed) 1차 자료 검증 shape (data/portfolio.json 실측 2026-08-03).
// page.tsx 가 한 번 fetch 해 HUD/보유/추천/피드에 내려줌 (중복 fetch 금지).

// ── 구 프레이머 admin 카드 이관 shape (2026-08-12) ──────────────────
// 🚨 서버 화이트리스트 `_TERMINAL_KEYS`(vercel-api/api/admin.py) 와 짝이다. 한쪽만 바꾸면
//    타입은 통과하는데 값이 조용히 undefined 로 빈다 — 함께 고칠 것.
export type CostMonitor = {
    month_key?: string
    updated_at?: string
    monthly_usage?: {
        gemini_stock_calls?: number
        gemini_report_calls?: number
        gemini_pro_calls?: number
        perplexity_calls?: number
    }
}

export type BrainQuality = { status?: string; metrics?: { total_samples?: number } }

export type PostmortemFailure = {
    ticker?: string
    name?: string
    original_rec?: string
    actual_return?: number
    lesson?: string
    misleading_factor?: string
    brain_score?: number
    brain_grade?: string
}

export type Postmortem = {
    status?: string
    failures?: PostmortemFailure[]
    analyzed_count?: number
    period?: string
    summary?: string
    lesson?: string
    system_suggestion?: string
    quality_label?: string
    trail_sufficient?: boolean
    coverage_ratio?: number
    misleading_factors?: Record<string, number>
    generated_at?: string
}

export type Holding = {
    ticker: string
    name?: string
    currency?: string
    buy_price?: number
    buy_price_original?: number
    current_price?: number
    entry_fx_rate?: number
    quantity?: number
    total_cost?: number
    return_pct?: number
}

export type GateMetric = {
    pass?: boolean | null
    [k: string]: unknown
}

export type GateSegment = {
    trades?: number
    wins?: number
    losses?: number
    win_rate?: number
    pl_ratio?: number
    expectancy_r?: number
    realized_pnl?: number
}

export type Vams = {
    total_asset?: number
    cash?: number
    holdings?: Holding[]
    total_return_pct?: number
    adjusted_performance?: {
        computed_at?: string
        raw_return_pct?: number
        adjusted_return_pct?: number
        adjusted_total_asset?: number
        deductions?: { total?: number }
    }
    validation_report?: {
        _meta?: {
            evidence_status?: string
            min_detectable?: { method?: string; unit?: string; n?: number; sigma_r?: number | null; effect_r?: number | null }
            score_system?: { name?: string; is_operational?: boolean; rule_version?: string }
            gate_metrics?: { required?: string[]; required_count?: number; measured?: string[]; measured_count?: number; missing?: string[] }
        }
        overall?: string
        window?: { start?: string; end?: string; days?: number; rule_version?: string; used_by_gate?: boolean }
        sample_checks?: { days_ok?: boolean; trades_ok?: boolean; days_required?: number; trades_required?: number; diagnostic_only?: boolean; gate_binding?: boolean }
        legacy_diagnostic?: { window_start?: string; used_by_gate?: boolean; note?: string }
        metrics?: Record<string, GateMetric>
        computed_at?: string
    }
    simulation_stats?: {
        total_trades?: number
        // 2026-08-25 신설 (api/main.py _rule_change_segments) — 다음 run 부터 존재.
        segments?: {
            boundary?: string | null
            what_changed?: string
            before?: GateSegment
            after?: GateSegment
            used_by_gate?: boolean
            note?: string
        }
    }
}

export type SourceAlignment = {
    status?: string
    aligned_fields?: number
    field_count?: number
    fields?: Record<string, {
        status?: string
        reasons?: string[]
        source?: string | null
        unit?: string
        contexts?: Array<{ document_id?: string | null; start?: string | null; end?: string | null; unit?: string | null }>
    }>
}

export type Brain = {
    brain_score?: number
    grade_label?: string
    grade?: string
    fact_score?: { coverage_scope?: { source_alignment?: SourceAlignment } }
}

export type AnalysisRun = { run_id?: string; run_attempt?: string; mode?: string; scan_id?: string; scan_as_of?: string }
export type EvidenceSnapshot = {
    ticker?: string; currency?: string; captured_at?: string; analysis_as_of?: string
    input_hash?: string; hash_scope?: string; run?: AnalysisRun
    price?: { value?: number | null; as_of?: string | null; source?: string | null; adjustment?: string | boolean | null; status?: string; reasons?: string[] }
}
export type RecPriceEvidence = {
    value?: number | null; status?: string; captured_at?: string | null; quote_as_of?: string | null
    source?: string | null; adjustment?: string | boolean | null; reason?: string; quote_reasons?: string[]; run?: AnalysisRun
}
export type AnalysisMeasurement = {
    data_coverage?: number | null
    component_states?: Record<string, string>
    fundamental_missing_fields?: string[] | null
    source_alignment_status?: string
    source_alignment_counts?: Record<string, number>
}
export type AnalysisChanges = {
    current_count?: number; compared_count?: number; unresolved_count?: number
    price_compared_count?: number; input_compared_count?: number; input_snapshot_count?: number
    baseline_source?: string; baseline_reason?: string | null
}
export type AnalysisChange = {
    status?: string; previous_completed_at?: string; reasons?: string[]
    changes?: {
        grade?: { before?: string | null; after?: string | null }
        recommendation?: { before?: string | null; after?: string | null }
        price?: { before?: number | null; after?: number | null }
        scores?: { before?: Record<string, number | null>; after?: Record<string, number | null> }
        measurement?: { before?: AnalysisMeasurement; after?: AnalysisMeasurement }
        inputs?: { changed_fields?: string[]; context_changed?: boolean }
        disclosures?: { changed_fields?: string[] }
    }
}

export type Rec = {
    name?: string
    ticker?: string
    currency?: string
    recommendation?: string
    verity_brain?: Brain
    brain_score?: number
    per?: number
    pbr?: number
    roe?: number
    rec_price?: number
    ai_verdict?: string
    drop_from_high_pct?: number
    flow?: { foreign_net?: number }
    lynch_kr?: { label?: string }
    dart_disclosure_events?: { severity?: number }
    evidence_snapshot?: EvidenceSnapshot
    rec_price_evidence?: RecPriceEvidence
    analysis_change?: AnalysisChange
}

export type Headline = { title?: string; link?: string }

export type GlobalEvent = {
    name?: string
    severity?: string
    country?: string
    impact?: string
    impact_area?: string[]
    action?: string
}

export type Briefing = { headline?: string; tone?: string }

/** 지수 상세 모달 설명 — daily_report(자기 리포트, 매일 생성) 발췌 (PM 2026-08-03 "요인·향후 설명"). */
export type MarketExplain = {
    analysis?: string
    strategy?: string
    risk?: string
    outlook?: string
    tone?: string
    headline?: string
}

/** 🚨 recommended/avoid_sectors = 객체 배열 (실측 2026-08-03). 문자열로 렌더하면
 *  "Objects are not valid as a React child" 크래시 — 거시 패널 오류 실사고 근인. */
export type RotSector = { name?: string; change_pct?: number; reason?: string; theme?: string }

export type SectorRotation = {
    cycle?: string
    cycle_label?: string
    cycle_desc?: string
    recommended_sectors?: RotSector[]
    avoid_sectors?: RotSector[]
}

export type SectorTopStock = { name?: string; price?: number; change_pct?: number }

export type SectorRow = {
    name?: string
    market?: string
    change_pct?: number
    top_stocks?: SectorTopStock[]
}

export type MacroNode = {
    value?: number
    change?: number
    change_pct?: number
    week_high?: number
    week_low?: number
    sparkline?: number[]
}

export type Analog = {
    name?: string
    date?: string
    distance?: number
    cape?: number
    vix?: number
    unemployment?: number
}

export type HorizonBand = { median?: number; p25?: number; p75?: number; p5?: number; p95?: number }

export type MarketHorizon = {
    verdict?: string
    recession_prob_12m?: number
    cape_percentile?: number
    cape_value?: number
    cycle_stage_label_ko?: string
    horizons?: Record<string, HorizonBand>
    analogs?: Analog[]
}

export type DailyReport = {
    market_analysis?: string
    strategy?: string
    risk_watch?: string
    tomorrow_outlook?: string
}

export type FormulaRunTarget = {
    ticker?: string
    name?: string
    brain_score?: number
    grade?: string
    rank?: number
    signal_rank?: number
    price_as_of?: string | null
    market_clock_state?: string
}

export type FormulaRun = {
    as_of?: string
    status?: string
    version?: string
    formula_version?: string
    capital_mode?: string
    real_orders?: number
    initial_capital?: number
    equity?: number
    cash?: number
    return_pct?: number
    benchmark?: {
        name?: string
        start_date?: string
        as_of?: string
        return_pct?: number | null
        excess_pct?: number | null
        source?: string
        freshness?: string
    }
    positions?: Record<string, { qty?: number; buy_price?: number; buy_date?: string; name?: string }>
    targets?: FormulaRunTarget[]
    target_holdings?: number
    target_capacity?: number
    target_exposure_pct?: number
    actual_exposure_pct?: number | null
    pending?: number
    trades_total?: number
    realized_pnl?: number
    cost_paid?: number
    entered_today?: number
    market_sessions?: number
    rebalance?: {
        interval_sessions?: number
        sessions_since?: number
        sessions_remaining?: number
        last_date?: string | null
    }
    denominator?: {
        kr_candidate_n?: number
        eligible_n?: number
        signal_eligible_n?: number
        selected_n?: number
        target_capacity_n?: number
        slot_budget_krw?: number
        whole_share_only?: boolean
        not_selected_by_rank_n?: number
        rejected?: Record<string, number>
    }
    price_snapshot?: {
        source?: string
        as_of?: string | null
        market_clock_state?: string
        holiday_calendar?: string
    }
    flags?: string[]
    _meta?: {
        score_system?: { name?: string; is_operational?: boolean; capital_mode?: string; note?: string }
        min_detectable?: { status?: string; unit?: string; n?: number; sigma_pct?: number; effect_pct?: number; reason?: string }
        evidence_class?: string
        historical_alpha_claim?: boolean
        selection_note?: string
        whole_share_only?: boolean
    }
}

export type AnalysisInputQuality = {
    checked_at?: string
    new_listings?: { observed_at?: string | null; score_input?: string; horizon_signal_emitted?: boolean }
    macro?: { status?: string; reason?: string; block_fetched_at?: string | null; fields?: Record<string, {
        reused?: boolean; observed_at?: string | null; score_input?: string
    }> }
}

export type UsBriefCoverage = {
    checked_at?: string
    input_status?: string
    eligible_count?: number
    attached_count?: number
    carried_us_count?: number
    carried_rejections?: Record<string, { status?: string; generated_at?: string | null }>
    affected_candidates?: {
        ticker?: string | null
        consensus_source?: string
        consensus_score?: number | null
        flow_observed_fields?: string[] | null
        fundamental_blend?: { fundamental_input?: number; merged_before_adjustments?: number } | null
        sentiment_opinion_source?: string
        sentiment_opinion_weighted?: boolean | null
        sentiment_opinion_score?: number | null
        direct_fact_consensus_weight?: number | null
    }[]
}

export type PortfolioFull = {
    analysis_input_quality?: AnalysisInputQuality
    us_brief_coverage?: UsBriefCoverage
    updated_at?: string
    analysis_changes?: AnalysisChanges
    vams?: Vams
    recommendations?: Rec[]
    // 거시(숲) — portfolio.json 실측 shape (2026-08-03). 별도 fetch 불요.
    headlines?: Headline[]
    bloomberg_google_headlines?: Headline[]
    global_events?: GlobalEvent[]
    briefing?: Briefing
    sector_rotation?: SectorRotation
    market_horizon?: MarketHorizon
    daily_report?: DailyReport
    sectors?: SectorRow[]
    macro?: Record<string, MacroNode>
    system_action?: SystemAction
    // 2026-08-12 구 프레이머 admin 카드 이관 — /system 의 AI 사용량·Brain 표본·사후분석.
    // 서버 화이트리스트 _TERMINAL_KEYS(vercel-api/api/admin.py) 와 짝. 한쪽만 바꾸면 조용히 빈다.
    cost_monitor?: CostMonitor
    brain_quality?: BrainQuality
    postmortem?: Postmortem
    exec_paper?: FormulaRun
}

// 시스템 작용 — 매크로·게이트가 지금 파이프라인에 미치는 실작용 (VERITY #267, /macro 1번 패널)
export type SystemAction = {
    as_of?: string
    rate_shield?: { on?: boolean; us_10y?: number | null; threshold?: number; grade_cap?: string | null; effect?: string }
    quadrant?: { quadrant?: string; label?: string; favored?: string[]; unfavored?: string[] }
    macro_multiplier_median?: number | null
    verdict_gate?: { buy_count?: number; aligned?: string[]; gated_count?: number }
    validation?: string
}

export type AlertItem = {
    ticker: string
    name: string
    type: string
    headline: string
    date?: string
    krw?: number
    source_url?: string
}

/** verity-ticker 링크그룹 발신 — 행 클릭 = 전 패널 동기 전환 (Bloomberg Launchpad 그룹 문법). */
export function selectTicker(ticker: string, name?: string): void {
    try {
        localStorage.setItem("verity_last_ticker", ticker)
    } catch {}
    try {
        window.dispatchEvent(new CustomEvent("verity-ticker", { detail: { ticker, item: { ticker, name } } }))
    } catch {}
}
