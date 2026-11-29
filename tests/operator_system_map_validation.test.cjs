const assert = require("node:assert/strict")
const fs = require("node:fs")
const { createRequire } = require("node:module")
const path = require("node:path")
const test = require("node:test")
const vm = require("node:vm")

const app = path.resolve(__dirname, "../operator-web")
const appRequire = createRequire(path.join(app, "package.json"))
const ts = appRequire("typescript")
const { renderToStaticMarkup } = appRequire("react-dom/server")
const source = fs.readFileSync(path.join(app, "app/components/SystemMapCard.tsx"), "utf8")
const code = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022,
} }).outputText

async function render(response) {
    const state = [null, null]
    let cursor = 0
    let effect
    const imports = {
        react: {
            useState() {
                const index = cursor++
                return [state[index], next => { state[index] = next }]
            },
            useEffect(next) { effect = next },
        },
        "@/lib/theme": { useDark: () => false, palette: () => ({}), cardStyle: () => ({}) },
        "@/lib/api": {
            async fetchPublic(file) {
                assert.equal(file, "metadata/system_map.json")
                return response
            },
        },
        "react/jsx-runtime": appRequire("react/jsx-runtime"),
    }
    const exports = {}
    vm.runInNewContext(code, { exports, require(name) {
        assert.ok(Object.hasOwn(imports, name), name)
        return imports[name]
    } })
    const loading = renderToStaticMarkup(exports.default())
    const cleanup = effect()
    await new Promise(setImmediate)
    cursor = 0
    const result = renderToStaticMarkup(exports.default())
    cleanup()
    return { loading, result }
}

const success = validation => ({ ok: true, data: { subsystems: { validation } } })

test("new payload uses elapsed trading days and leaves unknown independent N uncounted", async () => {
    const { result } = await render(success({
        t_trading_days: 41, t_calendar_days: 60, n_trading_days: 39, n_independent: null,
        next_milestone: { status: "retired", next_n: null, days_remaining: null, label: "독립 관측 N 미집계" },
    }))
    assert.match(result, /T=41/)
    assert.match(result, /경과 거래일 · 독립 관측 N 미집계/)
    assert.doesNotMatch(result, /T=(39|60)|N=41/)
})

test("legacy days are T only and their milestone label stays hidden", async () => {
    const { result } = await render(success({
        n_trading_days: 37, next_milestone: { next_n: 100, days_remaining: 63, label: "N=100까지 63일" },
    }))
    assert.match(result, /T=37/)
    assert.match(result, /독립 관측 N 미집계/)
    assert.doesNotMatch(result, /N=37|N=100까지|63일/)
})

test("explicit zero is preserved for both T and independent N", async () => {
    const { result } = await render(success({
        t_trading_days: 0, n_trading_days: 42, n_independent: 0,
        next_milestone: { label: "N=100까지 100일" },
    }))
    assert.match(result, /T=0/)
    assert.match(result, /독립 관측 N=0/)
    assert.doesNotMatch(result, /T=42|미집계|N=100까지/)
})

test("known N remains separate from calendar days when trading days are missing", async () => {
    const { result } = await render(success({ t_calendar_days: 73, n_independent: 1250 }))
    assert.match(result, /T=—/)
    assert.match(result, /독립 관측 N=1,250/)
    assert.doesNotMatch(result, /T=73|T=0|미집계/)
})

test("card preserves loading and error states", async () => {
    const { loading, result } = await render({ ok: false, error: "http", status: 503 })
    assert.match(loading, /시스템 맵 로딩/)
    assert.match(result, /시스템 맵 로드 실패 — HTTP 503/)
    assert.doesNotMatch(loading + result, /독립 관측/)
})
