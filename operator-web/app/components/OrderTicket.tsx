"use client"
// OrderTicket — 실주문 티켓 (PM 2026-08-05 "디자인 그게 최선인지" → 오퍼레이터급 재작성).
// 경로: POST /api/order (Supabase JWT → profiles.order_enabled 게이트 → Railway → KIS 실주문).
// 계약(1차 검증): {ticker, side:BUY/SELL, order_type:"00"지정가|"01"시장가, qty:int, price, market}.
//
// 오퍼레이터 차별점 — 증권사 폼에 없는 것을 붙인다:
//   · 중용 목표비중 갭 → "목표 8.5% · 현재 0% · 필요 34주" (moderation_portfolio, 우리 산식)
//   · 실계좌 예수금 기반 주문가능 수량 + 10/25/50/최대
//   · KRX 호가단위 ± 스테퍼(가격대별 자동)
//   · 체결 시 평단 시뮬 · 수수료·세금 추정
// 오발주 가드 = 2단 확정(4초). 블로터 기록 유지.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react"
import { useDark, palette, FONT, NUM, type Palette } from "@/lib/theme"
import { API_BASE, fetchOperator } from "@/lib/api"
import { authHeaders, refreshAuth } from "@/lib/auth"
import { fetchMyProfile } from "@/lib/supabase"

import { appendOrderEntry, classifyOrderOutcome, getOrderOwner, loadOrderEntries, type OrderEntry } from "@/lib/orderOutcome"

const activeOrders = new Set<string>()
const verifyOrder = "증권사 주문 내역을 확인해 주세요. 확인 전 다시 제출하지 마세요."
const lockUnsupported = "이 브라우저는 탭 간 주문 잠금을 지원하지 않아 주문할 수 없습니다. Web Locks를 지원하는 브라우저에서 이용해 주세요."

function supportsOrderLock() {
    return typeof navigator !== "undefined" && typeof navigator.locks?.request === "function"
}

function subscribeAccount(notify: () => void) {
    window.addEventListener("storage", notify)
    window.addEventListener("focus", notify)
    window.addEventListener("pageshow", notify)
    window.addEventListener("af-blotter", notify)
    return () => {
        window.removeEventListener("storage", notify)
        window.removeEventListener("focus", notify)
        window.removeEventListener("pageshow", notify)
        window.removeEventListener("af-blotter", notify)
    }
}

function hasUnreviewedOrder(owner: string, broker: string) {
    return loadOrderEntries(owner).some(row => (!row.broker || row.broker === broker) && row.status === "결과 미확인" && !row.reviewed)
}

type Props = {
    ticker: string
    name?: string
    presetPrice?: number | null
    livePrice?: number | null
}

/** KRX 호가단위 (2023-01-25 개편) — 가격대별. */
function tickSize(px: number): number {
    if (px < 2000) return 1
    if (px < 5000) return 5
    if (px < 20000) return 10
    if (px < 50000) return 50
    if (px < 200000) return 100
    if (px < 500000) return 500
    return 1000
}

/** 매수 수수료(추정) + 매도 시 거래세 — 실집행 금액 감각용(정산은 증권사 기준). */
const FEE_RATE = 0.00015   // 0.015% 가정
const TAX_RATE = 0.0015    // 매도 거래세 — 2025.1.1 인하율 0.15% (추정 표시용, 정산은 증권사 기준)

function balanceNumber(value: unknown): number | null {
    if (typeof value !== "number" && typeof value !== "string") return null
    const text = String(value).replace(/,/g, "").trim()
    return text && Number.isFinite(Number(text)) ? Number(text) : null
}

type ModTarget = { ticker?: string; weight?: number; target_weight?: number; name?: string }

export default function OrderTicket(props: Props) {
    const owner = useSyncExternalStore(subscribeAccount, getOrderOwner, () => null)
    return <OwnerTicket key={owner} {...props} owner={owner} />
}

function OwnerTicket({ owner, ...props }: Props & { owner: string | null }) {
    const [profile, setProfile] = useState<Awaited<ReturnType<typeof fetchMyProfile>>>(null)
    const [profileLoaded, setProfileLoaded] = useState(false)
    const revision = useRef(0)
    // 내 시드 배정액 — 배분 분모. 실패 시 null 로 두고 실계좌 총액으로 폴백한다.
    const checkProfile = useCallback(async () => {
        const attempt = ++revision.current
        let next = null
        try {
            if (owner && getOrderOwner() === owner && await refreshAuth() && getOrderOwner() === owner) {
                next = await fetchMyProfile()
            }
        } catch { /* 인증 또는 프로필을 확인하지 못하면 제출할 수 없다. */ }
        if (attempt !== revision.current || owner !== getOrderOwner()) return null
        setProfile(next)
        setProfileLoaded(true)
        return next?.broker_slug || null
    }, [owner])
    useEffect(() => {
        const refresh = () => { void checkProfile() }
        const storage = (event: StorageEvent) => {
            if (!event.key || event.key === "verity_supabase_session") refresh()
        }
        refresh()
        window.addEventListener("focus", refresh)
        window.addEventListener("storage", storage)
        return () => {
            ++revision.current
            window.removeEventListener("focus", refresh)
            window.removeEventListener("storage", storage)
        }
    }, [checkProfile])
    const broker = profile?.broker_slug || null
    return <TicketForm key={broker} {...props} owner={owner} broker={broker}
        profileLoaded={profileLoaded} seedKrw={profile?.seed_krw ?? null} checkProfile={checkProfile} />
}

type TicketProps = Props & {
    owner: string | null; broker: string | null; profileLoaded: boolean
    seedKrw: number | null; checkProfile: () => Promise<string | null>
}

function TicketForm({ ticker, name, presetPrice, livePrice, owner, broker, profileLoaded, seedKrw, checkProfile }: TicketProps) {
    const dark = useDark()
    const c = palette(dark)
    const [side, setSide] = useState<"BUY" | "SELL">("BUY")
    const [otype, setOtype] = useState<"00" | "01">("00")
    const [qty, setQty] = useState("")
    const [amountInput, setAmountInput] = useState("")   // 토스 문법: 금액 입력 → 수량 역산
    const [price, setPrice] = useState("")
    const [confirmation, setConfirmation] = useState<{ fingerprint: string; until: number } | null>(null)
    const submitting = useRef(false)
    const latestDraft = useRef<{ fingerprint: string } | null>(null)
    const [historyBlock, setHistoryBlock] = useState<string | null>("주문 기록 확인 중입니다.")
    const scopeKey = owner && broker ? "af_order_submit:" + JSON.stringify([owner, broker]) : null
    const [busy, setBusy] = useState(false)
    const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
    const [cash, setCash] = useState<number | null>(null)
    const [targets, setTargets] = useState<ModTarget[]>([])
    const [totalAsset, setTotalAsset] = useState<number | null>(null)
    // 배분 분모 — 이 전략에 배정한 시드(profiles.seed_krw). null 이면 실계좌 총액 전액.
    // 계좌 일부만 이 전략에 쓰는 경우를 위한 것. 회원마다 시드가 다르므로 같은 목표비중이
    // 각자 규모에 비례한 금액으로 환산된다(PM 2026-08-07 "각자 시드 규모 비례 배분").
    // 연결된 계좌(profiles.broker_slug). null = 미연결 → 주문·잔고 모두 403.
    // 회원이 2명이라 "지금 이 주문이 누구 계좌로 나가는지"가 화면에 보여야 한다.
    // 실계좌 보유 (KIS inquire-balance output1) — 검수 fix: 매도 수량·평단은 반드시
    // 실보유 기준. 이전엔 VAMS 가상 보유(pf.vams.holdings)로 계산 = 실주문 오발주 위험.
    const [balanceStatus, setBalanceStatus] = useState<"loading" | "ok" | "error">("loading")
    const [acctHoldings, setAcctHoldings] = useState<Array<{ ticker: string; qty: number; avgPrice: number | null }>>([])

    const isKR = /^\d{6}$/.test(ticker)

    // 예수금(실계좌) — 주문가능 수량 계산용. 1회만.
    useEffect(() => {
        let stop = false
        if (!owner || !broker || owner !== getOrderOwner()) return
        fetch(`${API_BASE}/api/order?market=kr`, { headers: authHeaders(), cache: "no-store" })
            .then((r) => {
                if (!r.ok) throw new Error("balance HTTP")
                return r.json()
            })
            .then((d) => {
                if (stop || owner !== getOrderOwner()) return
                if (String(d?.rt_cd) !== "0" || !Array.isArray(d.output1)) throw new Error("balance response")
                const rows = d.output1.map((row: { pdno?: string; hldg_qty?: unknown; pchs_avg_pric?: unknown } | null) => {
                    const qty = balanceNumber(row?.hldg_qty)
                    const holdingTicker = typeof row?.pdno === "string" ? row.pdno.trim() : ""
                    if (!/^\d{6}$/.test(holdingTicker) || qty === null || !Number.isSafeInteger(qty) || qty < 0) throw new Error("balance holding")
                    return { ticker: holdingTicker, qty, avgPrice: balanceNumber(row?.pchs_avg_pric) }
                })
                const summary = Array.isArray(d.output2) ? d.output2[0] : null
                setCash(balanceNumber(summary?.dnca_tot_amt))
                setTotalAsset(balanceNumber(summary?.tot_evlu_amt))
                setAcctHoldings(rows)
                setBalanceStatus("ok")
            })
            .catch(() => {
                if (!stop && owner === getOrderOwner()) setBalanceStatus("error")
            })
        return () => {
            stop = true
        }
    }, [owner, broker])

    const syncHistory = useCallback(() => {
        if (!owner || !broker || !scopeKey || owner !== getOrderOwner()) return false
        let reason: string | null = null
        try {
            if (!supportsOrderLock()) reason = lockUnsupported
            else if (hasUnreviewedOrder(owner, broker) || activeOrders.has(scopeKey)) reason = verifyOrder
        } catch {
            reason = "기존 주문 기록을 읽을 수 없어 주문을 차단했습니다. 블로터와 브라우저 저장소를 확인해 주세요."
        }
        setHistoryBlock(reason)
        if (reason) setConfirmation(null)
        return reason === null
    }, [owner, broker, scopeKey])
    useEffect(() => {
        syncHistory()
        return subscribeAccount(syncHistory)
    }, [syncHistory])

    // 중용 목표비중 — 우리 산식 결과(오퍼레이터 차별점)
    useEffect(() => {
        let stop = false
        fetchOperator<Record<string, unknown>>("moderation_portfolio").then((r) => {
            if (stop || !r.ok || !r.data) return
            // 검수 fix: 실파일의 weights 는 배열이 아니라 dict {ticker: 비중(0~1)} —
            // (moderation_portfolio.py:289 실측). 원안의 Array.isArray 검사는 영구 false
            // → 간판 기능(목표비중 갭)이 조용히 죽어 있었다.
            const w = (r.data as { weights?: Record<string, number> }).weights
            if (w && typeof w === "object" && !Array.isArray(w)) {
                setTargets(Object.entries(w).map(([tk, wt]) => ({ ticker: tk, weight: Number(wt) })))
            }
        })
        return () => {
            stop = true
        }
    }, [])

    // 호가 클릭 → 가격 채움 / 종목 전환 → 리셋
    useEffect(() => {
        if (typeof presetPrice === "number" && presetPrice > 0) setPrice(String(Math.round(presetPrice)))
    }, [presetPrice])
    useEffect(() => {
        setQty("")
        setPrice("")
        setAmountInput("")
        setConfirmation(null)
        setMsg(null)
    }, [ticker])
    const qn = Number(qty)
    const pn = otype === "01" ? 0 : Number(price)
    const refPx = otype === "01" ? (typeof livePrice === "number" ? livePrice : 0) : pn
    const est = qn * refPx
    const fee = Math.floor(est * FEE_RATE)
    const tax = side === "SELL" ? Math.floor(est * TAX_RATE) : 0
    const netCost = side === "BUY" ? est + fee : est - fee - tax
    const valid = isKR && Number.isSafeInteger(qn) && qn > 0 && Number.isSafeInteger(pn) && (otype === "01" || pn > 0)

    const fingerprint = JSON.stringify([owner, broker, ticker, side, otype, qty, price, amountInput])
    const arming = confirmation?.fingerprint === fingerprint
    useLayoutEffect(() => {
        latestDraft.current = { fingerprint }
        setConfirmation(null)
        return () => { latestDraft.current = null }
    }, [fingerprint])
    useEffect(() => {
        if (!confirmation) return
        const timer = setTimeout(() => setConfirmation(null), Math.max(0, confirmation.until - Date.now()))
        return () => clearTimeout(timer)
    }, [confirmation])
    const canSubmit = valid && profileLoaded && !!owner && !!broker && !historyBlock && !busy

    // 실보유 (실계좌 output1 기준 — VAMS 가상 보유 아님)
    const acct = balanceStatus === "ok"
        ? acctHoldings.find((h) => h.ticker === ticker) ?? { qty: 0, avgPrice: null }
        : null

    // 주문가능 수량 — 매수=예수금/가격, 매도=실보유수량
    const maxQty = side === "SELL" ? acct?.qty ?? null
        : cash !== null && refPx > 0 ? Math.floor(cash / (refPx * (1 + FEE_RATE))) : null
    const canSize = maxQty !== null && maxQty > 0
    const balanceHint = balanceStatus === "error" || (profileLoaded && !broker)
        ? "잔고 조회 실패" : balanceStatus === "loading" ? "잔고 조회 중" : null

    // 중용 목표비중 갭 — 같은 목표비중을 **각자 시드 규모에 비례**해 금액으로 환산한다.
    // 분모 = seed_krw(배정액) 우선, 없으면 실계좌 총평가액. 두 사람이 같은 종목을 봐도
    // 각자 자기 규모의 필요 수량이 나온다. 잔고는 이미 계좌별로 라우팅되므로(X-Verity-Broker)
    // totalAsset 도 본인 것이다.
    const modGap = useMemo(() => {
        const t = targets.find((x) => String(x.ticker || "") === ticker)
        const tw = typeof t?.target_weight === "number" ? t.target_weight : typeof t?.weight === "number" ? t.weight : null
        const base = seedKrw ?? totalAsset
        if (!acct || tw == null || !base || base <= 0 || !refPx) return null
        const targetPct = tw <= 1 ? tw * 100 : tw            // 0.085 / 8.5 양쪽 수용
        const curVal = acct.qty * refPx
        const curPct = (curVal / base) * 100
        const needVal = (targetPct / 100) * base - curVal
        return { targetPct, curPct, needQty: Math.floor(needVal / refPx), base, seedScoped: seedKrw != null }
    }, [targets, ticker, totalAsset, seedKrw, refPx, acct])

    // 체결 시 평단 시뮬 (매수)
    const avgAfter = useMemo(() => {
        if (!acct || side !== "BUY" || !qn || !refPx) return null
        const hq = acct.qty
        const hp = acct.avgPrice
        if (!hq) return refPx
        if (!hp) return null
        return (hq * hp + qn * refPx) / (hq + qn)
    }, [side, qn, refPx, acct])

    const stepPrice = useCallback(
        (dir: 1 | -1) => {
            const base = pn || Math.round(livePrice || 0)
            if (!base) return
            const t = tickSize(base)
            const next = Math.max(t, Math.round((base + dir * t) / t) * t)
            setPrice(String(next))
        },
        [pn, livePrice]
    )

    async function submit() {
        if (!canSubmit || submitting.current || !owner || !broker || !scopeKey || getOrderOwner() !== owner) return
        if (!syncHistory()) return
        if (!arming || !confirmation || Date.now() >= confirmation.until) {
            setConfirmation({ fingerprint, until: Date.now() + 4000 })
            setMsg(null)
            return
        }
        submitting.current = true
        setConfirmation(null)
        setBusy(true)
        const draft = latestDraft.current
        async function send(orderOwner: string, orderBroker: string, key: string) {
            const verifiedBroker = await checkProfile()
            const headers = authHeaders()
            if (getOrderOwner() !== orderOwner || verifiedBroker !== orderBroker || !headers.Authorization ||
                !draft || latestDraft.current !== draft || draft.fingerprint !== fingerprint) return
            if (!syncHistory()) return
            const entry: OrderEntry = {
                id: crypto.randomUUID(), ts: new Date().toISOString(), ticker, name: name || ticker, side, order_type: otype,
                qty: qn, price: pn, broker: orderBroker, status: "결과 미확인", msg: verifyOrder, pendingUntil: Date.now() + 30_000,
            }
            activeOrders.add(key)
            try {
                // POST에 앞서 증권사별 미확인 기록을 남긴다. 새로고침도 같은 기록을 읽는다.
                try {
                    appendOrderEntry(orderOwner, entry)
                } catch {
                    if (getOrderOwner() === orderOwner) setMsg({ ok: false, text: "전송 전 주문 기록을 저장할 수 없어 전송하지 않았습니다. 브라우저 저장소를 확인해 주세요." })
                    return
                }
                let outcome = classifyOrderOutcome(false, null)
                const controller = new AbortController()
                let timeout: ReturnType<typeof setTimeout> | undefined
                try {
                    const read = async () => {
                        const r = await fetch(`${API_BASE}/api/order`, {
                            method: "POST", redirect: "error", signal: controller.signal,
                            headers: { ...headers, "Content-Type": "application/json" },
                            body: JSON.stringify({ ticker: entry.ticker, side: entry.side, order_type: entry.order_type,
                                qty: entry.qty, price: entry.price, market: "kr" }),
                        })
                        return classifyOrderOutcome(r.ok, await r.json())
                    }
                    outcome = await Promise.race([read(), new Promise<typeof outcome>(resolve => {
                        timeout = setTimeout(() => {
                            controller.abort()
                            resolve(classifyOrderOutcome(false, null))
                        }, 15_000)
                    })])
                } catch { /* 응답을 읽을 수 없으면 기존 미확인 기록을 보존한다. */ }
                finally { clearTimeout(timeout) }
                const summary = `${entry.ticker} ${entry.side === "BUY" ? "매수" : "매도"} ${entry.qty}주${entry.price ? ` @ ${entry.price.toLocaleString()}` : " (시장가)"}`
                try {
                    appendOrderEntry(orderOwner, { ...entry, pendingUntil: undefined, status: outcome.status, msg: outcome.message, brokerOrderId: outcome.brokerOrderId })
                } catch {
                    if (getOrderOwner() === orderOwner) setMsg({ ok: false, text: `${summary} · 주문 결과 저장 실패. ${verifyOrder}` })
                    return
                }
                if (getOrderOwner() === orderOwner) {
                    setMsg({ ok: outcome.status === "접수", text: `${outcome.status} — ${summary} · ${outcome.message}` })
                }
            } finally {
                activeOrders.delete(key)
                window.dispatchEvent(new Event("af-blotter"))
            }
        }
        try {
            if (supportsOrderLock()) {
                await navigator.locks.request(scopeKey, { ifAvailable: true }, async lock => {
                    if (lock) await send(owner, broker, scopeKey)
                    else if (getOrderOwner() === owner) setMsg({ ok: false, text: "다른 탭에서 이 계좌의 주문을 처리 중입니다." })
                })
            } else {
                if (getOrderOwner() === owner) setMsg({ ok: false, text: lockUnsupported })
            }
        } catch {
            if (getOrderOwner() === owner) setMsg({ ok: false, text: "계좌 또는 주문 기록을 확인할 수 없어 전송하지 않았습니다." })
        } finally {
            submitting.current = false
            setBusy(false)
            syncHistory()
        }
    }

    const seg = (active: boolean, col: string, colS: string) => ({
        flex: 1, border: "none", borderRadius: 9, padding: "8px 0",
        fontSize: 12.5, fontWeight: 800 as const, fontFamily: FONT, cursor: "pointer",
        background: active ? colS : c.hi, color: active ? col : c.faint,
    })
    const inputSt = {
        width: "100%", boxSizing: "border-box" as const,
        background: dark ? c.bg : c.track, color: c.ink, border: "none", borderRadius: 10,
        padding: "9px 12px", fontSize: 13, fontFamily: FONT, outline: "none",
        fontVariantNumeric: "tabular-nums" as const,
    }
    const miniBtn = {
        border: "none", borderRadius: 7, padding: "4px 8px", fontSize: 10.5,
        fontWeight: 700 as const, cursor: "pointer", fontFamily: FONT,
        background: c.hi, color: c.sub,
    }

    if (!isKR) {
        return (
            <div style={{ fontFamily: FONT, fontSize: 11.5, color: c.sub, lineHeight: 1.55, background: c.hi, borderRadius: 12, padding: "12px 14px" }}>
                주문 티켓은 KR 종목만 지원합니다 (US 백엔드 준비 완료, UI 개통은 대기).
            </div>
        )
    }

    return (
        <div style={{ fontFamily: FONT, display: "flex", flexDirection: "column", gap: 8 }}>
            {/* 계좌 연결 상태 — 미연결이면 주문이 403 으로 떨어진다. 눌러보고 알게 하지 않는다. */}
            {profileLoaded && !broker ? (
                <div style={{ background: c.amberS, borderRadius: 9, padding: "7px 10px", fontSize: 11, color: c.amber, fontWeight: 700 }}>
                    증권계좌 미연결 — 주문·잔고 조회 불가. 서버에서 계좌 연결 후 이용 가능합니다.
                </div>
            ) : null}
            {/* 중용 목표비중 갭 — 우리 시스템만 아는 정보 */}
            {modGap ? (
                <div style={{ display: "flex", alignItems: "center", gap: 8, background: c.vtS, borderRadius: 9, padding: "7px 10px", flexWrap: "wrap" }}>
                    <span style={{ fontSize: 10, fontWeight: 800, color: c.vt }}>중용 목표</span>
                    <span style={{ fontSize: 11, color: c.sub, ...NUM }}>
                        목표 <b style={{ color: c.ink }}>{modGap.targetPct.toFixed(1)}%</b> · 현재 <b style={{ color: c.ink }}>{modGap.curPct.toFixed(1)}%</b>
                    </span>
                    {/* 분모를 밝힌다 — 같은 비중이라도 사람마다 금액이 다르므로, 무엇에 대한
                        %인지 모르면 수량을 검산할 수 없다. */}
                    <span style={{ fontSize: 10, color: c.sub, ...NUM }}>
                        / {modGap.seedScoped ? "배정 시드" : "계좌 총액"} {(modGap.base / 1e4).toLocaleString(undefined, { maximumFractionDigits: 0 })}만
                        {broker ? ` · ${broker}` : ""}
                    </span>
                    {modGap.needQty !== 0 ? (
                        <button
                            onClick={() => { setSide(modGap.needQty > 0 ? "BUY" : "SELL"); setQty(String(Math.abs(modGap.needQty))) }}
                            style={{ ...miniBtn, marginLeft: "auto", background: c.vt, color: "#fff", fontWeight: 800 }}
                        >
                            {modGap.needQty > 0 ? "매수" : "매도"} {Math.abs(modGap.needQty).toLocaleString()}주 채우기
                        </button>
                    ) : (
                        <span style={{ marginLeft: "auto", fontSize: 10.5, color: c.green, fontWeight: 700 }}>목표 도달</span>
                    )}
                </div>
            ) : null}

            <div style={{ display: "flex", gap: 6 }}>
                <button onClick={() => setSide("BUY")} style={seg(side === "BUY", c.up, c.upS)}>매수</button>
                <button onClick={() => setSide("SELL")} style={seg(side === "SELL", c.down, c.downS)}>매도</button>
            </div>
            <div style={{ display: "flex", gap: 6 }}>
                <button onClick={() => setOtype("00")} style={seg(otype === "00", c.vt, c.vtS)}>지정가</button>
                <button onClick={() => setOtype("01")} style={seg(otype === "01", c.vt, c.vtS)}>시장가</button>
            </div>

            {/* 가격 — 호가단위 스테퍼 */}
            <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                <input
                    value={otype === "01" ? "" : price}
                    onChange={(e) => setPrice(e.target.value.replace(/[^\d]/g, ""))}
                    placeholder={otype === "01" ? "시장가" : "가격 (호가 클릭)"}
                    inputMode="numeric"
                    disabled={otype === "01"}
                    style={{ ...inputSt, opacity: otype === "01" ? 0.5 : 1 }}
                />
                {otype === "00" ? (
                    <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                        <button onClick={() => stepPrice(-1)} style={{ ...miniBtn, padding: "8px 11px", fontSize: 13 }}>−</button>
                        <button onClick={() => stepPrice(1)} style={{ ...miniBtn, padding: "8px 11px", fontSize: 13 }}>+</button>
                    </div>
                ) : null}
            </div>

            {/* 수량 — 입력 + ± 스테퍼 (토스 동등) */}
            <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                <input
                    value={qty}
                    onChange={(e) => { setQty(e.target.value.replace(/[^\d]/g, "")); setAmountInput("") }}
                    placeholder="수량"
                    inputMode="numeric"
                    style={inputSt}
                />
                <div style={{ display: "flex", gap: 4, flexShrink: 0 }}>
                    <button onClick={() => { setQty(String(Math.max(0, qn - 1))); setAmountInput("") }} style={{ ...miniBtn, padding: "8px 11px", fontSize: 13 }}>−</button>
                    <button onClick={() => { setQty(String(qn + 1)); setAmountInput("") }} style={{ ...miniBtn, padding: "8px 11px", fontSize: 13 }}>+</button>
                </div>
            </div>

            {/* 비율 버튼 — 항상 노출(토스 동등). 가능수량 미확보 시 안내로 대체하지 않고 비활성 표시. */}
            <div style={{ display: "flex", gap: 5, alignItems: "center" }}>
                {[10, 25, 50, 100].map((p) => (
                    <button
                        key={p}
                        disabled={!canSize}
                        onClick={() => { if (!canSize) return; setQty(String(Math.max(1, Math.floor((maxQty * p) / 100)))); setAmountInput("") }}
                        style={{ ...miniBtn, flex: 1, opacity: canSize ? 1 : 0.45, cursor: canSize ? "pointer" : "default" }}
                    >
                        {p === 100 ? "최대" : `${p}%`}
                    </button>
                ))}
                <span style={{ fontSize: 10, color: c.faint, whiteSpace: "nowrap", ...NUM }}>
                    {balanceHint ?? (canSize
                        ? `가능 ${maxQty.toLocaleString()}주`
                        : side === "SELL" ? "보유 0주" : !refPx ? "가격 입력" : cash === null ? "예수금 미확인" : "가능 0주")}
                </span>
            </div>

            {/* 총 주문 금액 — 입력하면 수량 역산 (토스 핵심 UX) */}
            <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                <input
                    value={amountInput}
                    onChange={(e) => {
                        const raw = e.target.value.replace(/[^\d]/g, "")
                        setAmountInput(raw)
                        const amt = parseInt(raw, 10) || 0
                        if (amt > 0 && refPx > 0) setQty(String(Math.max(0, Math.floor(amt / refPx))))
                    }}
                    placeholder="총 주문 금액 (입력 시 수량 자동)"
                    inputMode="numeric"
                    style={inputSt}
                />
                <span style={{ fontSize: 11, color: c.faint, flexShrink: 0 }}>원</span>
            </div>

            {/* 금액 요약 */}
            <div style={{ display: "flex", flexDirection: "column", gap: 3, background: c.hi, borderRadius: 9, padding: "8px 10px" }}>
                <Row c={c} k={side === "BUY" ? "주문 금액" : "매도 금액"} v={est > 0 ? Math.round(est).toLocaleString() + "원" : "—"} bold />
                <Row c={c} k={side === "BUY" ? `수수료(약 ${(FEE_RATE * 100).toFixed(3)}%)` : "수수료·세금"} v={est > 0 ? "-" + (fee + tax).toLocaleString() + "원" : "—"} />
                <Row c={c} k={side === "BUY" ? "총 필요" : "실수령(추정)"} v={est > 0 ? Math.round(netCost).toLocaleString() + "원" : "—"} bold />
                <Row c={c} k="예수금" v={cash !== null ? Math.round(cash).toLocaleString() + "원" : balanceHint ?? "미확인"} />
                {side === "BUY" && cash !== null && est > 0 ? (
                    <Row c={c} k="주문 후 잔여" v={Math.round(cash - netCost).toLocaleString() + "원"} />
                ) : null}
                {avgAfter !== null && acct && acct.qty > 0 && acct.avgPrice !== null && acct.avgPrice > 0 ? (
                    <Row c={c} k="전량 체결 시 예상 평단" v={`${Math.round(acct.avgPrice).toLocaleString()} → ${Math.round(avgAfter).toLocaleString()}`} />
                ) : null}
            </div>

            <button
                onClick={submit}
                disabled={!canSubmit}
                style={{
                    border: "none", borderRadius: 11, padding: "12px 0", fontSize: 13.5, fontWeight: 800,
                    fontFamily: FONT, cursor: canSubmit ? "pointer" : "default",
                    background: !canSubmit ? c.track : arming ? c.amber : side === "BUY" ? c.up : c.down,
                    color: !canSubmit ? c.faint : "#fff",
                }}
            >
                {busy ? "전송 중…" : arming ? "한 번 더 눌러 확정" : side === "BUY" ? "매수 주문" : "매도 주문"}
            </button>
            {owner && broker && historyBlock && !busy ? <div role="status" style={{ fontSize: 11.5, color: c.amber }}>{historyBlock}</div> : null}
            {msg && owner === getOrderOwner() ? <div style={{ fontSize: 11.5, fontWeight: 600, color: msg.ok ? c.green : c.up, lineHeight: 1.45 }}>{msg.text}</div> : null}
            <div style={{ fontSize: 9.5, color: c.faint, lineHeight: 1.5 }}>
                실주문 — KIS 계좌 집행. 서버가 주문 권한·건당 상한·일일 횟수를 재검증합니다.
            </div>
        </div>
    )
}

function Row({ c, k, v, bold }: { c: Palette; k: string; v: string; bold?: boolean }) {
    return (
        <div style={{ display: "flex", justifyContent: "space-between", fontSize: 11, color: c.sub }}>
            <span>{k}</span>
            <span style={{ fontWeight: bold ? 800 : 600, color: bold ? c.ink : c.sub, ...NUM }}>{v}</span>
        </div>
    )
}
