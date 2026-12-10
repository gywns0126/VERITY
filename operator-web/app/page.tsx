"use client"
// 알파콘솔 — 오퍼레이터 터미널 v3.2 · 개인 AI 분석 종합.
//   이름 이력: 알파파운더 폐지(PM 2026-08-04) → 알파네스트 통칭 → **알파콘솔 확정(PM 2026-08-20)**.
//   🚨 알파네스트 = 공개 터미널. 여기(오퍼레이터)는 비공개 본인 전용이라 이름을 가른다.
// v3.2 (PM 2026-08-03): 토스식 섹션 고정 — 넓은 화면 = 뷰포트 고정 + 각 컬럼 내부 스크롤
//   (af-viewport/af-frame, 좁은 화면 = 문서 스크롤 폴백). 데이터 많은 패널(중용·제어판·검증) =
//   /system 페이지 분할. 크립토 카드(TIDE 트랙, Binance 24/7) 추가.
// v3.1: 7결함 반영 — 토스 로고·종목 사실 번들(#226)·sticky 제거·tick 실시간·주문 티켓·/login 분리·
//   포트폴리오 최상단. 링크그룹 = 행 클릭 → 전 패널 동기(verity-ticker).
import { useEffect, useState } from "react"
import { useDark, palette, FONT } from "@/lib/theme"
import { fetchPortfolioSlim, fetchPublic } from "@/lib/api"
import { getStoredOperatorOwner } from "@/lib/auth"
import { useOperatorSession } from "@/lib/useOperatorSession"
import { useDataRefreshEpoch } from "@/lib/useDataRefreshEpoch"
import type { AlertItem, MarketExplain, PortfolioFull } from "@/lib/types"
import TopBar from "./components/TopBar"
import MarketStrip from "./components/MarketStrip"
import AccountHud from "./components/AccountHud"
import HoldingsTable from "./components/HoldingsTable"
import WatchTable from "./components/WatchTable"
import MacroPanel from "./components/MacroPanel"
import Workspace from "./components/Workspace"
import AnalysisInputs from "./components/AnalysisInputs"
import Blotter from "./components/Blotter"
import PicksTable from "./components/PicksTable"
import FeedPanel, { P0Line } from "./components/FeedPanel"
import NewsTicker, { type NewsItem } from "./components/NewsTicker"
import PanelBoundary from "./components/PanelBoundary"
import BalanceCard from "./components/BalanceCard"
import CandidatesDiff from "./components/CandidatesDiff"
import MultibaggerPanel from "./components/MultibaggerPanel"
import PersonalPortfolio from "./components/PersonalPortfolio"
import ReviewQueue from "./components/ReviewQueue"
import SavedCompanies from "./components/SavedCompanies"

export default function Home() {
    const dark = useDark()
    const owner = useOperatorSession("private")
    if (!owner) return <main style={{ minHeight: "100vh", background: palette(dark).bg }} />
    return <HomeContent key={owner} owner={owner} dark={dark} />
}

function HomeContent({ owner, dark }: { owner: string; dark: boolean }) {
    const c = palette(dark)
    const [pf, setPf] = useState<PortfolioFull | null>(null)
    const [pfStatus, setPfStatus] = useState<"loading" | "ok" | "error">("loading")
    const [alerts, setAlerts] = useState<AlertItem[]>([])
    const [alertsStatus, setAlertsStatus] = useState<"loading" | "ok" | "error">("loading")
    const [alertsReadAt, setAlertsReadAt] = useState<string | null>(null)
    const refreshEpoch = useDataRefreshEpoch()

    useEffect(() => {
        function onKey(e: KeyboardEvent) {
            const tag = (e.target as HTMLElement)?.tagName?.toLowerCase()
            if (e.key === "/" && tag !== "input" && tag !== "textarea") {
                e.preventDefault()
                document.getElementById("af-search")?.focus()
            }
        }
        window.addEventListener("keydown", onKey)
        return () => window.removeEventListener("keydown", onKey)
    }, [])

    // 데이터 1회 소유 fetch — 하위 컴포넌트 중복 fetch 금지
    useEffect(() => {
        const controller = new AbortController()
        const current = () => !controller.signal.aborted && getStoredOperatorOwner() === owner
        fetchPortfolioSlim<PortfolioFull>(controller.signal, owner).then((r) => {
            if (!current()) return
            if (r.ok) {
                setPf(r.data)
                setPfStatus("ok")
            } else {
                setPfStatus("error")
            }
        })
        fetchPublic<{ alerts?: AlertItem[] }>("urgent_alerts.json").then((r) => {
            if (!current()) return
            if (r.ok && Array.isArray(r.data?.alerts)) {
                setAlerts(r.data.alerts)
                setAlertsReadAt(new Date().toISOString())
                setAlertsStatus("ok")
            } else {
                setAlertsStatus("error")
            }
        })
        return () => controller.abort()
    }, [owner, refreshEpoch])

    const holdings = pf?.vams?.holdings || []
    const recs = pf?.recommendations || []
    const holdT = holdings.map((h) => h.ticker)
    const recT = recs.map((r) => String(r.ticker || "")).filter(Boolean)
    const names: Record<string, string> = {}
    holdings.forEach((h) => {
        if (h.name) names[h.ticker] = h.name
    })
    recs.forEach((r) => {
        if (r.ticker && r.name && !names[r.ticker]) names[String(r.ticker)] = r.name
    })

    // 뉴스 티커 — 금융 필터 수집분만(국내·월가), 교차 배치로 다양성
    const newsItems: NewsItem[] = []
    const kr = (pf?.headlines || []).filter((h) => h && h.title)
    const us = (pf?.bloomberg_google_headlines || []).filter((h) => h && h.title)
    const maxLen = Math.max(kr.length, us.length)
    for (let k = 0; k < maxLen && newsItems.length < 40; k++) {
        if (k < kr.length) newsItems.push({ tag: "국내", title: String(kr[k].title), link: kr[k].link })
        if (k < us.length) newsItems.push({ tag: "월가", title: String(us[k].title), link: us[k].link })
    }

    const explain: MarketExplain = {
        analysis: pf?.daily_report?.market_analysis,
        strategy: pf?.daily_report?.strategy,
        risk: pf?.daily_report?.risk_watch,
        outlook: pf?.daily_report?.tomorrow_outlook,
        tone: pf?.briefing?.tone,
        headline: pf?.briefing?.headline,
    }

    return (
        <main className="af-viewport" style={{ minHeight: "100vh", background: c.bg, color: c.ink, fontFamily: FONT, WebkitFontSmoothing: "antialiased" }}>
            <TopBar active="terminal" />

            <div className="af-frame" style={{ maxWidth: 1560, margin: "0 auto", padding: "12px 18px 10px", boxSizing: "border-box" }}>
                {/* 판단·실제 확인 보유 우선. VAMS는 별도 접힘 구역으로 보존한다. */}
                <div className="af-term af-console-home">
                    <section className="af-center">
                        <PanelBoundary name="개인 운용안">
                            <PersonalPortfolio />
                        </PanelBoundary>
                        <div id="console-analysis" style={{ scrollMarginTop: 16 }}>
                        <PanelBoundary name="워크스페이스">
                            {pf && <AnalysisInputs quality={pf.analysis_input_quality} briefs={pf.us_brief_coverage} />}
                            <Workspace defaultTicker={holdT.find((t) => /^\d{6}$/.test(t)) || "005930"} names={names} recs={recs} holdings={holdings} analysisChanges={pf?.analysis_changes} />
                        </PanelBoundary>
                        </div>
                        <details className="af-console-disclosure" style={{ background: c.card, borderRadius: 16, padding: 12 }}>
                            <summary>증권사 계좌·주문 기록</summary>
                            <div className="af-console-stack">
                                <PanelBoundary name="실계좌"><BalanceCard /></PanelBoundary>
                                <PanelBoundary name="증권사 주문 요청"><Blotter /></PanelBoundary>
                            </div>
                        </details>
                        <details className="af-console-disclosure" data-console-simulation="v1" style={{ background: c.card, borderRadius: 16, padding: 12 }}>
                            <summary>VAMS 모의 운용 · 실제 계좌와 별개</summary>
                            <div className="af-console-stack">
                                <AccountHud vams={pf?.vams} status={pfStatus} updatedAt={pf?.updated_at} />
                                <P0Line alerts={alertsStatus === "ok" ? alerts : []} holdTickers={holdT} />
                                <PanelBoundary name="모의 보유"><HoldingsTable holdings={holdings} status={pfStatus} /></PanelBoundary>
                                <PanelBoundary name="산식 후보"><PicksTable recs={recs} status={pfStatus} /></PanelBoundary>
                            </div>
                        </details>
                    </section>

                    <aside className="af-rail">
                        <PanelBoundary name="재검토 목록"><ReviewQueue /></PanelBoundary>
                        <PanelBoundary name="관심 기업"><SavedCompanies /></PanelBoundary>
                        <PanelBoundary name="최근 검색"><WatchTable /></PanelBoundary>
                        <details className="af-console-disclosure" style={{ background: c.card, borderRadius: 16, padding: 12 }}>
                            <summary>시장 지표 · 뉴스</summary>
                            <div className="af-console-stack"><MarketStrip explain={explain} /><NewsTicker items={newsItems} /></div>
                        </details>
                        <RailTitle t="거시 — 숲" n="레짐 · 지정학 · 속보" ink={c.ink} faint={c.faint} />
                        <PanelBoundary name="거시">
                            <MacroPanel data={pf} />
                        </PanelBoundary>
                        <PanelBoundary name="후보변경">
                            <CandidatesDiff />
                        </PanelBoundary>
                        <PanelBoundary name="멀티배거">
                            <MultibaggerPanel />
                        </PanelBoundary>
                        <RailTitle t="이벤트 피드" n="T1 보유 · T2 후보 · T3 참고" ink={c.ink} faint={c.faint} />
                        <PanelBoundary name="피드">
                            <FeedPanel alerts={alerts} holdTickers={holdT} recTickers={recT} status={alertsStatus} readAt={alertsReadAt} />
                        </PanelBoundary>
                    </aside>
                </div>
            </div>

        </main>
    )
}

function RailTitle({ t, n, ink, faint }: { t: string; n: string; ink: string; faint: string }) {
    return (
        <div style={{ display: "flex", alignItems: "baseline", gap: 7, padding: "0 2px", flexShrink: 0 }}>
            <span style={{ fontSize: 12.5, fontWeight: 800, color: ink, letterSpacing: "-0.02em" }}>{t}</span>
            <span style={{ fontSize: 10, color: faint }}>{n}</span>
        </div>
    )
}
