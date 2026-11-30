"use strict"
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const test = require("node:test")
const { createRequire } = require("node:module")

const app = path.resolve(__dirname, "../operator-web")
const appRequire = createRequire(path.join(app, "package.json"))
const ts = appRequire("typescript")
const { renderToStaticMarkup } = appRequire("react-dom/server")
function load(file, imports, globals = {}) {
    const bytes = fs.readFileSync(path.join(app, file))
    const js = ts.transpileModule(bytes.toString("utf8"), { compilerOptions: {
        module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022,
    } }).outputText
    const exports = {}
    vm.runInNewContext(js, { exports, AbortController, ...globals, require(name) {
        if (name === "react/jsx-runtime") return appRequire(name)
        assert.ok(Object.hasOwn(imports, name), name)
        return imports[name]
    } })
    return exports
}

function hooks() {
    const states = []
    let cursor = 0, effects = []
    return {
        react: {
            useState(initial) {
                const index = cursor++
                if (!(index in states)) states[index] = initial
                return [states[index], next => {
                    states[index] = typeof next === "function" ? next(states[index]) : next
                }]
            },
            useRef(initial) { const index = cursor++; return states[index] ??= { current: initial } },
            useCallback(fn) { return fn },
            useEffect(fn) { effects.push(fn) },
        },
        render(fn) { cursor = 0; effects = []; return fn() },
        start() { for (const fn of effects) fn() },
    }
}

const theme = { useDark: () => false, palette: () => ({}), cardStyle: () => ({}) }
const flush = () => new Promise(setImmediate)
const plain = element => renderToStaticMarkup(element).replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim()

function clickHoldingRow(element) {
    if (!element || typeof element !== "object") return
    if (element.type === "div" && element.props?.onClick) element.props.onClick()
    const children = Array.isArray(element) ? element : element.props?.children
    if (Array.isArray(children)) children.forEach(clickHoldingRow)
    else clickHoldingRow(children)
}

test("a partial KR quote batch drops a missing quote and snapshot failure retains context", async () => {
    const ticks = ["000001", "000002"]
    const batches = [{ "000001": { price: 120 }, "000002": { price: 100 } }, { "000002": { price: 100 } }]
    let poll, batch = 0
    const hudHooks = hooks()
    const quotes = load("lib/quotes.ts", { react: hudHooks.react, "./api": {
        fetchRailway: async () => ({ ok: true, data: {
            quotes: batches[batch], asof: "2099-01-01T09:00:0" + batch + "+09:00",
        } }),
    } }, { window: {}, setInterval: fn => { poll = fn; return 1 } })
    const Hud = load("app/components/AccountHud.tsx", { "@/lib/theme": theme, "@/lib/quotes": quotes }).default
    const vams = { holdings: ticks.map(ticker => ({ ticker, quantity: 1, buy_price: 100, current_price: 100 })),
        cash: 800, total_asset: 1000 }
    const hudText = status => plain(hudHooks.render(() => Hud({ vams, status, updatedAt: "2099-01-01T09:00:00" })))
    hudText("ok")
    hudHooks.start()
    await flush()
    const before = hudText("ok")
    assert.match(before, /1,020원/)
    batch++
    await poll()
    const after = hudText("ok")
    assert.match(after, /1,000원/)
    assert.match(after, /시세 09:00:01 \(1\/2종목\)/)
    assert.match(after, /\+0원/)
    assert.doesNotMatch(after, /갱신 실패/)
    const error = hudText("error")
    assert.match(error, /스냅샷 갱신 실패/)
    assert.match(error, /1,000원/)
})

async function balanceResult(holding) {
    const balanceHooks = hooks()
    const selected = []
    const data = { rt_cd: "0", output2: [{ dnca_tot_amt: "0", tot_evlu_amt: "100", evlu_pfls_smtl_amt: "0" }], output1: [holding] }
    const Balance = load("app/components/BalanceCard.tsx", {
        react: balanceHooks.react, "@/lib/theme": theme,
        "@/lib/api": { fetchBalance: async () => ({ ok: true, data }) },
        "./StockLogo": { default: () => null },
        "@/lib/types": { selectTicker: (...args) => selected.push(args) },
    }).default
    balanceHooks.render(Balance)
    balanceHooks.start()
    await flush()
    const row = balanceHooks.render(Balance)
    clickHoldingRow(row)
    return { text: plain(row), selected }
}

for (const [description, row] of [
    ["object ticker", { pdno: { code: "005930" }, hldg_qty: "1" }],
    ["fractional share", { pdno: "005930", hldg_qty: "1.5" }],
]) {
    test(`invalid domestic holding (${description}) cannot be selected`, async () => {
        const { text, selected } = await balanceResult(row)
        assert.match(text, /조회 불가/)
        assert.doesNotMatch(text, /\[object Object\]/)
        assert.deepEqual(selected, [])
    })
}

test("a six-digit KR ticker keeps its leading zero and an alphanumeric KR security stays visible", async () => {
    const numeric = await balanceResult({ pdno: "005930", prdt_name: {}, hldg_qty: "3" })
    assert.match(numeric.text, /005930 3주/)
    assert.deepEqual(numeric.selected, [["005930", "005930"]])
    const alphanumeric = await balanceResult({ pdno: "0068Y0", prdt_name: "국내 종목", hldg_qty: "2" })
    assert.match(alphanumeric.text, /국내 종목 2주/)
    assert.deepEqual(alphanumeric.selected, [])
})

for (const [description, reported, stage, expected] of [
    ["legacy zero placeholder", null, 0, "미집계"],
    ["unknown", null, null, "미집계"],
    ["observed zero", 0, 0, "0"],
    ["legacy measured count", undefined, 72, "72"],
]) {
    test(`system map renders ${description} and distinguishes missing counts from zero`, async () => {
        const state = hooks()
        const data = {
            funnel: { investable_real: reported, stages: [stage, 0], labels: ["투자가능", "다음 단계"] },
            subsystems: { brain: { count: 0 }, validation: { t_trading_days: 0, n_independent: null } },
        }
        const Map = load("app/components/SystemMapCard.tsx", { react: state.react, "@/lib/theme": theme,
            "@/lib/api": { fetchPublic: async () => ({ ok: true, data }) } }).default
        state.render(Map)
        state.start()
        await flush()
        const result = state.render(Map)
        const text = plain(result)
        assert.ok(text.includes(`${expected} 투자가능`))
        assert.match(text, /수집 ingest —/)
        assert.match(text, /두뇌 brain 0/)
        assert.match(text, /— 스케줄/)
        assert.doesNotMatch(renderToStaticMarkup(result), /NaN%/)
    })
}

test("cost-adjusted simulation return requires a matching valuation, including measured zero", () => {
    const Hud = load("app/components/AccountHud.tsx", { "@/lib/theme": theme, "@/lib/quotes": { useQuotes: () => ({ q: {} }) } }).default
    const vams = { total_asset: 1010, total_return_pct: 1 }
    const adjusted = { computed_at: "2026-11-30 17:00", raw_return_pct: 1, adjusted_total_asset: 1000, deductions: { total: 10 }, adjusted_return_pct: 0 }
    const text = value => plain(Hud({ vams: { ...vams, adjusted_performance: value }, status: "ok" }))
    assert.match(text(adjusted), /비용 추정 후 모의 수익률 \+0\.00% \(11-30 17:00 KST\)/)
    for (const row of [undefined, { ...adjusted, raw_return_pct: 2 }, { ...adjusted, adjusted_total_asset: 999 }, { ...adjusted, computed_at: "" }, { ...adjusted, computed_at: "invalid-clock" }]) {
        assert.match(text(row), /비용 추정 후 모의 수익률 미측정/)
    }
})
