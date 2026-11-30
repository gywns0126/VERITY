"use client"
// 주문 요청 기록 — 이 브라우저에서 낸 요청의 접수/거부 응답(localStorage af_blotter).
// 체결·정정·취소 동기화(KIS 체결통보)는 후속.
import { useEffect, useState } from "react"
import { useDark, palette, cardStyle, FONT, NUM, CARD_TITLE, MAIN_PAD } from "@/lib/theme"
import StockLogo from "./StockLogo"

import { getOrderOwner, loadOrderEntries, clearOrderEntries, acknowledgeOrderEntry, type OrderEntry } from "@/lib/orderOutcome"

export default function Blotter() {
    const dark = useDark()
    const c = palette(dark)
    const [readError, setReadError] = useState(false)
    const [storageError, setStorageError] = useState(false)
    const [snapshot, setSnapshot] = useState<{ owner: string | null; rows: OrderEntry[] }>({ owner: null, rows: [] })
    const rows = snapshot.owner === getOrderOwner() ? snapshot.rows : []
    function reload() {
        const owner = getOrderOwner()
        try {
            setSnapshot({ owner, rows: owner ? loadOrderEntries(owner) : [] })
            setReadError(false)
        } catch {
            setSnapshot({ owner, rows: [] })
            setReadError(true)
        }
    }

    useEffect(() => {
        reload()
        function onChange() {
            reload()
        }
        window.addEventListener("af-blotter", onChange)
        window.addEventListener("storage", onChange)
        window.addEventListener("focus", onChange)
        const timer = setInterval(onChange, 1000)
        return () => {
            window.removeEventListener("af-blotter", onChange)
            window.removeEventListener("storage", onChange)
            window.removeEventListener("focus", onChange)
            clearInterval(timer)
        }
    }, [])

    function clear() {
        try {
            const owner = getOrderOwner()
            if (owner && owner === snapshot.owner) clearOrderEntries(owner)
        } catch {}
        reload()
    }

    if (rows.length === 0 && !storageError && !readError) return null

    return (
        <div style={{ ...cardStyle(c, MAIN_PAD), fontFamily: FONT, display: "flex", flexDirection: "column", gap: 6 }}>
            <div style={{ display: "flex", alignItems: "baseline", justifyContent: "space-between" }}>
                <span style={{ ...CARD_TITLE, color: c.ink }}>주문 요청 기록</span>
                <button onClick={clear} style={{ border: "none", background: "transparent", color: c.faint, fontSize: 10.5, cursor: "pointer", fontFamily: FONT, padding: 0 }}>
                    확인된 기록 비우기
                </button>
            </div>
            {storageError || readError ? <div role="alert">주문 기록을 읽거나 저장할 수 없습니다. 기존 기록과 저장 공간을 확인해 주세요.</div> : null}
            {[...rows.filter(r => r.status === "결과 미확인" && !r.reviewed), ...rows.filter(r => r.status !== "결과 미확인" || r.reviewed).slice(0, 8)].map((r, i) => {
                const sideCol = r.side === "BUY" ? c.up : c.down
                const ok = r.status === "접수"
                return (
                    <div key={(r.id || r.ts) + i} style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", padding: "6px 0", borderTop: i === 0 ? "none" : `1px solid ${c.line}` }}>
                        <span style={{ fontSize: 10, color: c.faint, ...NUM, width: 40, flexShrink: 0 }}>{r.ts.slice(11, 16)}</span>
                        <StockLogo ticker={r.ticker} name={r.name} size={18} />
                        <span style={{ fontSize: 12, fontWeight: 700, color: c.ink, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{r.name || r.ticker}</span>
                        <span style={{ fontSize: 10.5, fontWeight: 800, color: sideCol }}>{r.side === "BUY" ? "매수" : "매도"}</span>
                        <span style={{ fontSize: 11, color: c.sub, ...NUM }}>
                            요청 {r.qty.toLocaleString()}주{r.price ? ` @ ${r.price.toLocaleString()}` : " 시장가"}
                        </span>
                        <span style={{ marginLeft: "auto", fontSize: 10, fontWeight: 800, color: ok ? c.green : c.up, background: ok ? c.greenS : c.upS, borderRadius: 6, padding: "2px 7px", flexShrink: 0 }} title={r.msg || ""}>
                            {r.status}
                        </span>
                        {r.brokerOrderId ? <span style={{ fontSize: 10, color: c.sub }}>주문번호 {r.brokerOrderId}</span> : null}
                        {r.status === "결과 미확인" && !r.reviewed ? (
                            <button type="button" disabled={(r.pendingUntil || 0) > Date.now()} onClick={() => {
                                const owner = getOrderOwner()
                                if (owner && owner === snapshot.owner && window.confirm("증권사 주문 내역에서 이 요청의 접수 여부를 확인했나요? 확인 완료 후 새 주문을 제출할 수 있습니다.")) {
                                    try {
                                        acknowledgeOrderEntry(owner, r.id || r.ts)
                                        setStorageError(false)
                                    } catch { setStorageError(true) }
                                }
                            }} style={{ border: "none", background: c.hi, color: c.sub, borderRadius: 6, padding: "6px", cursor: "pointer" }}>
                                {(r.pendingUntil || 0) > Date.now() ? "응답 대기 중" : "증권사 확인 완료"}
                            </button>
                        ) : null}
                    </div>
                )
            })}
            <div style={{ fontSize: 9.5, color: c.faint }}>이 브라우저의 주문 응답 기록 · 체결 수량과 가격은 증권사 체결 내역에서 확인</div>
        </div>
    )
}
