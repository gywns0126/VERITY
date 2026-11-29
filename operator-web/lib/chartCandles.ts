export type Candle = { t: string; o: number; h: number; l: number; c: number; v: number }
export type QuoteBar = {
    date?: string; time?: string
    open?: number | string; high?: number | string; low?: number | string
    close?: number | string; volume?: number | string
}

function numeric(value: unknown): number {
    if (typeof value === "number") return value
    return typeof value === "string" && value.trim() ? Number(value) : NaN
}

export function priceCandles(rows: QuoteBar[]): Candle[] {
    const result: Candle[] = []
    for (const row of rows) {
        if (!row) continue
        const o = numeric(row.open), h = numeric(row.high), l = numeric(row.low), c = numeric(row.close)
        const v = numeric(row.volume ?? 0)
        if (!(Number.isFinite(h) && 0 < l && l <= o && o <= h && l <= c && c <= h)) continue
        if (!Number.isFinite(v) || v < 0) continue
        const date = String(row.date || "")
        const t = row.time || (/^\d{8}$/.test(date) ? date.slice(4, 6) + "." + date.slice(6) : date)
        if (t) result.push({ t, o, h, l, c, v })
    }
    return result
}
