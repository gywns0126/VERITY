const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const { createRequire } = require("node:module")
const requireApp = createRequire(path.resolve(__dirname, "../operator-web/package.json"))
const ts = requireApp("typescript")
const tick = () => new Promise(setImmediate)

function load(file, imports, context) {
    const source = fs.readFileSync(path.resolve(__dirname, "../operator-web", file), "utf8")
    const { outputText } = ts.transpileModule(source, { compilerOptions: {
        module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022,
    } })
    const exports = {}
    vm.runInNewContext(outputText, { exports, require: name => imports[name] ?? requireApp(name),
        Date, setTimeout, clearTimeout, ...context })
    return exports
}

class FakeEventSource extends EventTarget {
    static opened = []
    constructor(url) { super(); this.url = url; this.closed = false; FakeEventSource.opened.push(this) }
    send(type, row) { this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(row) })) }
    close() { this.closed = true }
}

test("named trade and quote use separate observation/receipt clocks; legacy messages still work", () => {
    let now = Date.parse("2026-11-28T01:03:16Z"), expire, unavailable = 0
    const { subscribeWorkspaceQuotes } = load("lib/workspaceQuoteStream.ts", {}, {
        Date: class extends Date { static now() { return now } },
        setTimeout(fn, ms) { assert.equal(ms, 30_000); expire = fn; return 1 },
        clearTimeout() { expire = undefined },
    })
    const source = new FakeEventSource("/stream/123456")
    const accepted = []
    const cleanup = subscribeWorkspaceQuotes(source, "123456", q => accepted.push(q), () => { unavailable++ })
    source.send("trade", { ticker: "123456", time: "10:03:15", price: 101, volume: 2 })
    assert.equal(accepted[0].trade.time, "10:03:15")
    assert.equal(accepted[0].receivedAt, now)
    now += 1000
    source.send("quote", { ticker: "123456", observed_at: "2026-11-28T10:03:14+09:00", price: 102 })
    assert.equal(accepted[1].quoteObservedAt, "2026-11-28T10:03:14+09:00")
    assert.equal(accepted[1].receivedAt, now)
    assert.equal(accepted[1].trade, undefined)
    source.send("message", { type: "trade", ticker: "123456", data: {price: 103, time: "n/a"} })
    assert.equal(accepted[2].trade.price, 103)
    assert.equal(accepted[2].trade.time, undefined)
    source.send("quote", {ticker: "123456", price: 104, asof: "2026-11-28T10:03:16+09:00"})
    assert.equal(accepted[3].quoteObservedAt, undefined)
    expire()
    assert.equal(unavailable, 1)
    source.dispatchEvent(new Event("error"))
    assert.equal(unavailable, 2)
    cleanup()
    assert.equal(source.closed, true)
    source.send("trade", { ticker: "123456", price: 110 })
    assert.equal(accepted.length, 4)
})

test("malformed, wrong-ticker and nonquote events cannot keep the stream available", () => {
    let received = 0, timers = 0
    const { subscribeWorkspaceQuotes } = load("lib/workspaceQuoteStream.ts", {}, {
        setTimeout() { timers++; return 1 }, clearTimeout() {},
    })
    const source = new FakeEventSource("/stream/123456")
    const cleanup = subscribeWorkspaceQuotes(source, "123456", () => { received++ }, () => {})
    for (const [type, row] of [
        ["trade", { price: 0 }], ["quote", { price: "100" }], ["quote", { price: -100 }],
        ["trade", { ticker: "987654", price: 300 }], ["trade", { type:"quote", data:{price:100} }],
        ["message", { type: "trade", ticker: "987654", data: {ticker:"123456", price:100} }],
        ["message", { price: 100 }], ["snapshot", { price: 100 }], ["ping", {price:100}],
        ["orderbook", {price:100}], ["candle", {price:100}],
    ]) source.send(type, row)
    source.dispatchEvent(new MessageEvent("trade", { data: "{" }))
    assert.equal(received, 0)
    assert.equal(timers, 0)
    cleanup()
})

function find(element, type) {
    if (Array.isArray(element)) return element.flatMap(child => find(child, type))
    if (element === null || typeof element !== "object") return []
    return [ ...(element.type?.name === type ? [element] : []), ...find(element.props?.children, type) ]
}

test("Workspace routes a named tick to the current-price input while keeping the clicked limit price", async () => {
    const state = ["123456"]
    let i = 0, effects = []
    const listeners = new Map()
    const react = {
        useState(initial) {
            const idx = i++
            if (!(idx in state)) state[idx] = initial
            return [state[idx], update => { state[idx] = typeof update === "function" ? update(state[idx]) : update }]
        },
        useEffect(callback) { effects.push(callback) },
        useRef(initial) { return { current: initial } },
    }
    function OrderTicket() {}
    function Stub() {}
    const modules = {
        react,
        "@/lib/theme": { useDark: () => false, palette: () => ({}), cardStyle: () => ({}), MAIN_PAD: 0 },
        "@/lib/api": { RAILWAY: "https://fixture.invalid", fetchRailway: async route =>
            route.startsWith("snapshot/") ? {ok:true, data: {orderbook: {asks: [{price:97,volume:1}], bids: []}}} : {ok:false} },
        "@/lib/quotes": { useQuotes: () => ({q: {"123456":{price:99}, "654321":{price:77}}}) },
        "@/lib/workspaceQuoteStream": load("lib/workspaceQuoteStream.ts", {}, {}),
        "./StockLogo": { default: Stub }, "./ProChart": { default: Stub }, "./TVChart": { default: Stub },
        "./OrderTicket": { default: OrderTicket }, "./AnalysisReviewPanel": { default: Stub },
        "./AnalysisEvidencePanel": { default: Stub },
    }
    const { default: Workspace } = load("app/components/Workspace.tsx", modules, {
        window: { location: {href: "https://fixture.invalid/"}, addEventListener: (name, callback) => listeners.set(name, callback), removeEventListener() {} },
        fetch: async () => ({}), setInterval: () => 1, clearInterval() {},
        EventSource: FakeEventSource,
    })
    const draw = () => { i = 0; effects = []; return Workspace({ defaultTicker:"123456", names:{} }) }
    draw()
    effects[0]()
    const cleanSnapshot = effects[1]()
    const cleanStream = effects[3]()
    await tick()
    const source = FakeEventSource.opened.at(-1)
    const first = draw()
    assert.equal(find(first, "OrderTicket")[0].props.livePrice, 99)
    find(first, "LadderRow")[0].props.onPick(97)
    source.send("trade", { ticker:"123456", price:108, time:"10:01:02" })
    assert.equal(find(draw(), "OrderTicket")[0].props.livePrice, 108)
    assert.equal(find(draw(), "OrderTicket")[0].props.presetPrice, 97)
    source.dispatchEvent(new Event("error"))
    assert.equal(find(draw(), "OrderTicket")[0].props.livePrice, 99)
    assert.equal(find(draw(), "OrderTicket")[0].props.presetPrice, 97)
    source.send("quote", { ticker:"123456", price:110 })
    listeners.get("verity-ticker")({ detail: { ticker:"654321" } })
    assert.equal(find(draw(), "OrderTicket")[0].props.livePrice, 77)
    cleanSnapshot()
    cleanStream()
    assert.equal(source.closed, true)
})
