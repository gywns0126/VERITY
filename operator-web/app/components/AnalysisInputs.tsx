import type { AnalysisInputQuality, UsBriefCoverage } from "@/lib/types"

const routes: Record<string, string> = {
    us_flow: "미국 수급 관측", neutral_missing_us_flow_inputs: "수급 원자료 없음 · 중립값",
    neutral_flow_collection_error: "수급 수집 실패 · 중립값", flow_fallback_origin_unknown: "수급 대체값 · 원자료 미확인",
    neutral_invalid_opinion: "의견값 오류 · 중립값", neutral_missing_opinion: "의견 없음 · 중립값",
    "consensus.investment_opinion_numeric": "투자의견 수치",
    "equity_research_brief.analyst_consensus.recommendation_mean": "브리프 평균 투자의견",
    consensus: "애널리스트 컨센서스", us_perplexity_consensus: "미국 브리프 컨센서스", unobserved: "사용 근거 없음",
}
function admission(status?: string) {
    return status === "admitted" ? "점수 산식 입력 허용" : status === "excluded" ? "점수 산식에서 제외" : "반영 여부 미확인"
}

export default function AnalysisInputs({ quality, briefs }: { quality?: AnalysisInputQuality; briefs?: UsBriefCoverage }) {
    const listings = quality?.new_listings
    const macro = quality?.macro
    const fields = Object.entries(macro?.fields ?? {}).filter(([, field]) => field.reused || field.score_input === "excluded")
    return <details className="af-console-disclosure">
        <summary>분석 입력 근거{briefs?.eligible_count ? ` · 미국 브리프 ${briefs.attached_count ?? "미확인"}/${briefs.eligible_count}` : ""}</summary>
        <div className="af-console-stack" style={{ overflowWrap: "anywhere" }}>
            {quality ? <section>
                <strong>거시·신규상장</strong>
                <div>분석 확인 시각 {quality.checked_at ?? "미확인"}</div>
                <div>신규상장 집계 기준 {listings?.observed_at ?? "미확인"} · {admission(listings?.score_input)}
                    {listings?.horizon_signal_emitted === true && " · 시장 사이클 신호 반영"}</div>
                {macro?.status === "unavailable" && <div>거시 입력 전체 제외 · 마지막 수집 {macro.block_fetched_at ?? "미확인"}</div>}
                {fields.map(([name, field]) => <div key={name}>{name} · 원관측 {field.observed_at ?? "미확인"} · {admission(field.score_input)}</div>)}
            </section> : <div>이 분석에는 거시·신규상장 입력 기록이 없습니다.</div>}
            {briefs ? <section>
                <strong>미국 브리프</strong>
                <div>확인 시각 {briefs.checked_at ?? "미확인"} · 부착 {briefs.attached_count ?? "미확인"}/{briefs.eligible_count ?? "미확인"} · 이월 {briefs.carried_us_count ?? "미확인"}종목</div>
                {briefs.input_status === "unknown" && <div>이번 회차의 부착 범위를 확정할 수 없습니다.</div>}
                {Object.entries(briefs.carried_rejections ?? {}).map(([ticker, row]) => <div key={ticker}>
                    {ticker} · 이월 브리프 검증 실패 · 작성 {row.generated_at ?? "미확인"} · 기존 등급 유지, 이번 채점 제외
                </div>)}
                {briefs.affected_candidates?.map((row, i) => <p key={row.ticker || i}>
                    <b>{row.ticker || "종목 미확인"}</b> · {routes[row.consensus_source ?? "unobserved"] ?? row.consensus_source}
                    {row.flow_observed_fields?.length ? ` (${row.flow_observed_fields.join(", ")})` : ""}
                    {" · 컨센서스 점수 "}{row.consensus_score ?? "미확인"}
                    {row.fundamental_blend && ` · 재무 혼합 전 ${row.fundamental_blend.fundamental_input ?? "미확인"} → 후 ${row.fundamental_blend.merged_before_adjustments ?? "미확인"}`}
                    {" · 팩트 점수 직접 가중치 "}{row.direct_fact_consensus_weight == null ? "미확인" : `${Number((100 * row.direct_fact_consensus_weight).toFixed(2))}%`}
                    <br />감성 의견 · {routes[row.sentiment_opinion_source ?? "unobserved"] ?? row.sentiment_opinion_source}
                    {" · "}{row.sentiment_opinion_score ?? "점수 미확인"} · {row.sentiment_opinion_weighted == null ? "가중 여부 미확인" : row.sentiment_opinion_weighted ? "가중 반영" : "가중 제외"}
                </p>)}
            </section> : <div>이 분석에는 미국 브리프 부착 기록이 없습니다.</div>}
        </div>
    </details>
}
