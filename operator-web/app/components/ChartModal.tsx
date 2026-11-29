"use client"
// ChartModal — 시세 카드 클릭 상세 차트. v2 (PM 2026-08-03 "토스와 차이 보여?"):
// 라인 확대본 → 진짜 캔들차트(OHLC 캔들 + 거래량 서브차트 + SMA 5/20 + 가격 눈금 + 날짜축 +
// 현재가 점선 라벨). 전부 실데이터 — KR 지수 = Railway /index_daily(KIS 일봉 90일),
// 크립토 = Binance klines OHLCV(1분/15분/일봉, 5초 폴). 환율·미장 = 수집 시계열 라인(정직 라벨).
// 외곽선 0 · Esc/배경 닫기.
import { useEffect, useState } from "react"
import { useDark, palette, FONT, NUM, type Palette } from "@/lib/theme"
import { fetchRailway } from "@/lib/api"
import type { MarketExplain } from "@/lib/types"
import ProChart from "./ProChart"
import { priceCandles, type Candle, type QuoteBar } from "../../lib/chartCandles"

export type ChartTarget = {
    kind: "macro" | "crypto" | "krindex" | "usindex"
    name: string
    symbol?: string          // crypto: BTCUSDT
    indexCd?: string         // krindex: 0001 코스피 / 1001 코스닥
    usKey?: string           // usindex: nasdaq / sp500 / sox / dow
    unit?: string
    series?: number[]        // macro: 수집 시계열
    value?: number | null
    changePct?: number | null
    explain?: MarketExplain  // krindex: daily_report 발췌 (요인·전략·리스크·내일 관점)
}

const INTERVALS: Array<{ k: string; label: string; limit: number }> = [
    { k: "1m", label: "1분", limit: 120 },
    { k: "15m", label: "15분", limit: 120 },
    { k: "1d", label: "일봉", limit: 120 },
]

function fmtT(ms: number, interval: string): string {
    const d = new Date(ms)
    if (interval === "1d") return `${String(d.getMonth() + 1).padStart(2, "0")}.${String(d.getDate()).padStart(2, "0")}`
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`
}

export default function ChartModal({ target, onClose }: { target: ChartTarget; onClose: () => void }) {
    const dark = useDark()
    const c = palette(dark)
    const [interval_, setInterval_] = useState("1m")
    const [result, setResult] = useState<{ target: ChartTarget; interval: string; bars: Candle[] } | null>(null)
    const loadedBars = result?.target === target && result.interval === interval_ ? result.bars : null
    const candles = loadedBars ?? []

    useEffect(() => {
        function onKey(e: KeyboardEvent) {
            if (e.key === "Escape") onClose()
        }
        window.addEventListener("keydown", onKey)
        const prev = document.body.style.overflow
        document.body.style.overflow = "hidden"
        return () => {
            window.removeEventListener("keydown", onKey)
            document.body.style.overflow = prev
        }
    }, [onClose])

    // 데이터 — 크립토(klines OHLCV 5초 폴) / KR지수(KIS 일봉 30초 폴) / macro(시계열 → 의사 캔들 없음, 라인)
    useEffect(() => {
        let stop = false
        let pending = false
        async function pull() {
            if (pending) return
            pending = true
            try {
                let bars: QuoteBar[] = []
                if (target.kind === "crypto" && target.symbol) {
                    const iv = INTERVALS.find((x) => x.k === interval_) || INTERVALS[0]
                    const r = await fetch(
                        `https://data-api.binance.vision/api/v3/klines?symbol=${target.symbol}&interval=${iv.k}&limit=${iv.limit}`,
                        { cache: "no-store" }
                    )
                    const data = r.ok ? await r.json() : []
                    if (Array.isArray(data)) {
                        bars = data.flatMap((row) => {
                            if (!Array.isArray(row) || typeof row[0] !== "number" || !Number.isFinite(new Date(row[0]).getTime())) return []
                            return [{ time: fmtT(row[0], iv.k), open: row[1], high: row[2], low: row[3], close: row[4], volume: row[5] }]
                        })
                    }
                } else {
                    const path = target.kind === "krindex" && target.indexCd ? `index_daily/${target.indexCd}`
                        : target.kind === "usindex" && target.usKey ? `us_index_daily/${target.usKey}` : null
                    if (path) {
                        const r = await fetchRailway<{ candles?: QuoteBar[] }>(path)
                        if (r.ok && Array.isArray(r.data.candles)) bars = r.data.candles
                    }
                }
                if (!stop) setResult({ target, interval: interval_, bars: priceCandles(bars) })
            } catch {
                if (!stop) setResult({ target, interval: interval_, bars: [] })
            } finally {
                pending = false
            }
        }
        if (target.kind !== "macro") {
            pull()
            const delay = target.kind === "crypto" ? 5000 : target.kind === "krindex" ? 30000 : 120000
            const timer = setInterval(pull, delay)
            return () => { stop = true; clearInterval(timer) }
        }
        return () => {
            stop = true
        }
    }, [target, interval_])

    const isCrypto = target.kind === "crypto"
    const isIndex = target.kind === "krindex" || target.kind === "usindex"
    const last = candles.length ? candles[candles.length - 1] : null
    const first = candles.length ? candles[0] : null
    const rangeCp = last && first && first.o > 0 ? ((last.c - first.o) / first.o) * 100 : null
    const cardPx = typeof target.value === "number" && Number.isFinite(target.value)
        && (target.kind === "macro" || target.value > 0) ? target.value : null
    const useCandlePrice = !!last && (isCrypto || cardPx === null)
    const headPx = useCandlePrice ? last.c : cardPx
    const headCp = useCandlePrice ? (isCrypto ? rangeCp : null) : (cardPx !== null ? target.changePct ?? null : null)
    const col = headCp == null ? c.faint : headCp > 0 ? c.up : headCp < 0 ? c.down : c.faint
    const dec = isCrypto && (headPx || 0) < 1000 ? 2 : isIndex ? 2 : 0
    const fmt = (v: number) => (isCrypto ? "$" : "") + v.toLocaleString(undefined, { maximumFractionDigits: dec }) + (target.unit || "")
    const macroSeries = (target.series || []).filter((v) => typeof v === "number" && isFinite(v))

    return (
        <div
            onClick={onClose}
            style={{ position: "fixed", inset: 0, zIndex: 90, background: "rgba(10,12,16,0.55)", display: "flex", alignItems: "center", justifyContent: "center", padding: 20, fontFamily: FONT }}
        >
            <div
                onClick={(e) => e.stopPropagation()}
                style={{ background: c.card, borderRadius: 18, boxShadow: "0 18px 60px rgba(0,0,0,0.35)", width: "min(920px, 96vw)", padding: "18px 20px 14px", display: "flex", flexDirection: "column", gap: 10 }}
            >
                {/* 헤더 — 이름·현재가·등락 + OHLC 요약 + 신선도 */}
                <div style={{ display: "flex", alignItems: "baseline", gap: 10, flexWrap: "wrap" }}>
                    <span style={{ fontSize: 16, fontWeight: 800, color: c.ink, letterSpacing: "-0.02em" }}>{target.name}</span>
                    <span style={{ fontSize: 21, fontWeight: 800, color: c.ink, ...NUM }}>{headPx != null ? fmt(headPx) : "—"}</span>
                    <span style={{ fontSize: 13, fontWeight: 700, color: col, ...NUM }}>
                        {headCp != null ? `${headCp > 0 ? "+" : ""}${headCp.toFixed(2)}%` : ""}
                        {isCrypto && useCandlePrice && rangeCp !== null ? <span style={{ color: c.faint, fontWeight: 500 }}> 구간</span> : null}
                    </span>
                    {last ? (
                        <span style={{ fontSize: 10.5, color: c.sub, ...NUM }}>
                            최근 봉 {last.t} · 시 {fmt(last.o)} · 고 <span style={{ color: c.up }}>{fmt(last.h)}</span> · 저 <span style={{ color: c.down }}>{fmt(last.l)}</span> · 종 {fmt(last.c)}
                        </span>
                    ) : null}
                    <span style={{ marginLeft: "auto", fontSize: 10, color: c.faint }}>
                        {isCrypto ? "Binance · 5초 조회" : isIndex ? (target.kind === "usindex" ? "KIS 해외지수 일봉 · 100봉" : "KIS 일봉 · 100봉 · 30초 갱신") : "수집 시계열 · 약 30분 주기"}
                    </span>
                    <button onClick={onClose} style={{ border: "none", background: c.hi, color: c.sub, borderRadius: 999, padding: "5px 12px", fontSize: 11, fontWeight: 800, cursor: "pointer", fontFamily: FONT }}>
                        닫기 (Esc)
                    </button>
                </div>

                {isCrypto ? (
                    <div style={{ display: "flex", gap: 6 }}>
                        {INTERVALS.map((iv) => (
                            <button
                                key={iv.k}
                                onClick={() => setInterval_(iv.k)}
                                style={{ border: "none", borderRadius: 999, padding: "5px 12px", fontSize: 11, fontWeight: 800, cursor: "pointer", fontFamily: FONT, background: interval_ === iv.k ? c.vtS : c.hi, color: interval_ === iv.k ? c.vt : c.faint }}
                            >
                                {iv.label}
                            </button>
                        ))}
                    </div>
                ) : null}

                {candles.length >= 2 ? (
                    <ProChart candles={candles} dec={dec} height={360} />
                ) : macroSeries.length > 1 ? (
                    <LineChart c={c} data={macroSeries} color={col} />
                ) : (
                    <div style={{ height: 320, display: "flex", alignItems: "center", justifyContent: "center", fontSize: 12.5, color: c.faint }}>
                        {loadedBars === null && target.kind !== "macro" ? "차트 불러오는 중…" : "표시할 차트 데이터가 충분하지 않습니다."}
                    </div>
                )}

                {/* 왜 움직였나 · 향후 관점 — 자기 리포트(daily_report) 발췌 */}
                {isIndex && target.explain && (target.explain.analysis || target.explain.outlook) ? (
                    <div style={{ background: c.hi, borderRadius: 12, padding: "11px 14px", display: "flex", flexDirection: "column", gap: 6 }}>
                        <div style={{ display: "flex", alignItems: "baseline", gap: 7 }}>
                            <span style={{ fontSize: 11, fontWeight: 800, color: c.vt }}>오늘 시장 설명</span>
                            <span style={{ fontSize: 9.5, color: c.faint }}>자기 리포트 · 매일 생성</span>
                        </div>
                        {([
                            ["분석", target.explain.analysis],
                            ["전략", target.explain.strategy],
                            ["리스크", target.explain.risk],
                            ["내일 관점", target.explain.outlook],
                        ] as Array<[string, string | undefined]>).map(([k, v]) =>
                            v ? (
                                <div key={k} style={{ fontSize: 12, color: c.sub, lineHeight: 1.5 }}>
                                    <span style={{ fontWeight: 800, color: c.ink }}>{k}</span> {v}
                                </div>
                            ) : null
                        )}
                    </div>
                ) : null}

                <div style={{ display: "flex", justifyContent: "space-between", fontSize: 9.5, color: c.faint }}>
                    <span>{candles.length ? `SMA5 · SMA20 · ${candles.length}봉` : ""}</span>
                    <span>사실 시세</span>
                </div>
            </div>
        </div>
    )
}

// 수집 시계열 라인 (환율·미장 등 — 캔들 소스 없는 자산, 정직 라벨과 세트)
function LineChart({ c, data, color }: { c: Palette; data: number[]; color: string }) {
    const W = 100, H = 34, PAD = 1.5
    const mn = Math.min(...data), mx = Math.max(...data), rng = mx - mn || 1
    const pts = data.map((v, i) => `${((i / (data.length - 1)) * W).toFixed(2)},${(H - PAD - ((v - mn) / rng) * (H - PAD * 2)).toFixed(2)}`)
    return (
        <div style={{ background: c.hi, borderRadius: 12, padding: "10px 8px 6px" }}>
            <svg width="100%" height={300} viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" style={{ display: "block" }}>
                <polyline points={`${PAD},${H - PAD} ${pts.join(" ")} ${W},${H - PAD}`} fill={color} opacity={0.08} stroke="none" />
                <polyline points={pts.join(" ")} fill="none" strokeWidth={1.4} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" style={{ stroke: color }} />
            </svg>
            <div style={{ display: "flex", justifyContent: "space-between", fontSize: 10, color: c.faint, padding: "4px 4px 2px" }}>
                <span style={{ fontVariantNumeric: "tabular-nums" }}>저 {mn.toLocaleString(undefined, { maximumFractionDigits: 2 })}</span>
                <span>{data.length}pt</span>
                <span style={{ fontVariantNumeric: "tabular-nums" }}>고 {mx.toLocaleString(undefined, { maximumFractionDigits: 2 })}</span>
            </div>
        </div>
    )
}
