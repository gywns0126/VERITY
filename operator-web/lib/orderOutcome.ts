export type OrderStatus = "접수" | "거부" | "결과 미확인"
export type OrderEntry = {
    id?: string; ts: string; ticker: string; name?: string; side: "BUY" | "SELL"
    order_type?: string; qty: number; price: number
    status: OrderStatus; msg?: string; broker?: string; brokerOrderId?: string; reviewed?: boolean; pendingUntil?: number
}

export function classifyOrderOutcome(httpOk: boolean, payload: unknown): { status: OrderStatus; message: string; brokerOrderId?: string } {
    const unknown = { status: "결과 미확인" as const, message: "증권사 주문 내역을 확인해 주세요. 확인 전 다시 제출하지 마세요." }
    if (!httpOk || !payload || typeof payload !== "object" || Array.isArray(payload)) return unknown
    const d = payload as Record<string, unknown>
    const message = typeof d.message === "string" ? d.message.slice(0, 200) : ""
    if (d.raw !== undefined && (!d.raw || typeof d.raw !== "object" || Array.isArray(d.raw))) return unknown
    const raw = d.raw as Record<string, unknown> | undefined
    if (d.success === true && !d.error && typeof d.order_id === "string" && d.order_id.trim() && !/^0+$/.test(d.order_id.trim()) && (!raw || raw.rt_cd === "0")) {
        const odno = (raw?.output as Record<string, unknown> | undefined)?.ODNO
        if (raw && (typeof odno !== "string" || !/^\d+$/.test(odno.trim()) || odno.trim() !== d.order_id.trim())) return unknown
        return { status: "접수", message: message || "주문 접수", brokerOrderId: d.order_id.trim() }
    }
    // 프록시의 파싱/통신 실패도 success:false를 쓰므로 명시적인 브로커 거절만 확정한다.
    if (d.success === false && raw?.rt_cd === "1") {
        return { status: "거부", message: message || "증권사 주문 거절" }
    }
    return unknown
}

// 표시/브라우저 기록의 구분용 식별자다. 서버 권한 판정은 기존 인증 경로가 수행한다.
export function getOrderOwner(): string | null {
    try {
        const session = JSON.parse(localStorage.getItem("verity_supabase_session") || "null")
        const encoded = session?.access_token?.split(".")[1]
        if (!encoded) return null
        const payload = JSON.parse(atob(encoded.replace(/-/g, "+").replace(/_/g, "/")))
        return typeof payload.sub === "string" && payload.sub ? payload.sub : null
    } catch { return null }
}

function key(owner: string): string { return "af_blotter_v2:" + encodeURIComponent(owner) }

export function loadOrderEntries(owner: string): OrderEntry[] {
    const stored = localStorage.getItem(key(owner))
    if (stored === null) return []
    const rows: unknown = JSON.parse(stored)
    if (!Array.isArray(rows) || !rows.every(r =>
        r && typeof r === "object" && typeof r.ts === "string" && typeof r.ticker === "string" &&
        (r.side === "BUY" || r.side === "SELL") && Number.isFinite(r.qty) && Number.isFinite(r.price) &&
        ["접수", "거부", "결과 미확인"].includes(r.status) &&
        (r.name === undefined || typeof r.name === "string") &&
        (r.msg === undefined || typeof r.msg === "string") &&
        (r.order_type === undefined || typeof r.order_type === "string") &&
        (r.reviewed === undefined || typeof r.reviewed === "boolean") &&
        (r.pendingUntil === undefined || (typeof r.pendingUntil === "number" && Number.isFinite(r.pendingUntil))) &&
        (r.broker === undefined || typeof r.broker === "string") &&
        (r.brokerOrderId === undefined || typeof r.brokerOrderId === "string") &&
        (r.id === undefined || (typeof r.id === "string" && !!r.id)))) {
        throw new Error("주문 기록을 읽을 수 없습니다. 기존 기록을 확인해 주세요.")
    }
    return rows as OrderEntry[]
}

export function appendOrderEntry(owner: string, entry: OrderEntry): void {
    const rows = [entry, ...loadOrderEntries(owner).filter(row => (row.id || row.ts) !== (entry.id || entry.ts))]
    const pending = rows.filter(row => row.status === "결과 미확인" && !row.reviewed)
    const completed = rows.filter(row => row.status !== "결과 미확인" || row.reviewed).slice(0, 50)
    localStorage.setItem(key(owner), JSON.stringify([...pending, ...completed]))
    window.dispatchEvent(new Event("af-blotter"))
}

export function clearOrderEntries(owner: string): void {
    // 미확인 요청은 재제출 방지에 필요하므로 증권사 대조 전에는 보존한다.
    localStorage.setItem(key(owner), JSON.stringify(loadOrderEntries(owner).filter(r => r.status === "결과 미확인")))
    window.dispatchEvent(new Event("af-blotter"))
}

export function acknowledgeOrderEntry(owner: string, id: string): void {
    const current = loadOrderEntries(owner)
    if (current.some(r => (r.id || r.ts) === id && (r.pendingUntil || 0) > Date.now())) {
        throw new Error("아직 주문 응답을 기다리고 있습니다.")
    }
    const rows = current.map(r => (r.id || r.ts) === id ? { ...r, reviewed: true } : r)
    localStorage.setItem(key(owner), JSON.stringify(rows))
    window.dispatchEvent(new Event("af-blotter"))
}
