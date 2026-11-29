export type WorkspaceTrade = { time?: string; price: number; volume?: number; side?: string }

export type WorkspaceQuote = {
    price: number
    receivedAt: number
    trade?: WorkspaceTrade
    quoteObservedAt?: string
}

const STREAM_IDLE_MS = 30_000
const CLOCK_TIME = /^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$/
const ZONED_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/

function parsePriceEvent(event: MessageEvent, ticker: string): WorkspaceQuote | null {
    if (typeof event.data !== "string") return null
    try {
        const body = JSON.parse(event.data)
        if (!body || typeof body !== "object" || Array.isArray(body)) return null
        const wrapped = event.type === "message" || "data" in body
        const kind = wrapped ? body.type : event.type
        if (kind !== "trade" && kind !== "quote") return null
        if (event.type !== "message" && kind !== event.type) return null
        if (body.ticker !== undefined && body.ticker !== ticker) return null
        const row = wrapped ? body.data : body
        if (!row || (row.ticker !== undefined && row.ticker !== ticker)) return null
        if (typeof row.price !== "number" || !Number.isFinite(row.price) || row.price <= 0) return null
        const receivedAt = Date.now()
        if (kind === "trade") {
            const time = typeof row.time === "string" && CLOCK_TIME.test(row.time) ? row.time : undefined
            return { price: row.price, receivedAt, trade: {
                price: row.price, time,
                volume: typeof row.volume === "number" && Number.isFinite(row.volume) && row.volume >= 0
                    ? row.volume : undefined,
                side: typeof row.side === "string" ? row.side : undefined,
            } }
        }
        const observed = row.observed_at
        const quoteObservedAt = typeof observed === "string" && ZONED_TIME.test(observed)
            && Number.isFinite(Date.parse(observed)) ? observed : undefined
        return { price: row.price, receivedAt, quoteObservedAt }
    } catch {
        return null
    }
}

/** Availability is measured only from valid browser receipts, never a provider clock. */
export function subscribeWorkspaceQuotes(source: EventSource, ticker: string,
    onQuote: (quote: WorkspaceQuote) => void, onUnavailable: () => void): () => void {
    let active = true
    let idle: ReturnType<typeof setTimeout> | undefined
    function unavailable() {
        clearTimeout(idle)
        if (active) onUnavailable()
    }
    function receive(event: Event) {
        if (!active) return
        const quote = parsePriceEvent(event as MessageEvent, ticker)
        if (!quote) return
        clearTimeout(idle)
        onQuote(quote)
        idle = setTimeout(unavailable, STREAM_IDLE_MS)
    }
    const events = ["trade", "quote", "message"] as const
    events.forEach(event => source.addEventListener(event, receive))
    source.addEventListener("error", unavailable)
    return () => {
        active = false
        clearTimeout(idle)
        events.forEach(event => source.removeEventListener(event, receive))
        source.removeEventListener("error", unavailable)
        source.close()
    }
}
