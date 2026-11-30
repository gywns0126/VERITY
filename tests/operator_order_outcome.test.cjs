// Offline VM: the ticket, JSX and order journal are real. No request escapes this fixture.
const test = require("node:test")
const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const vm = require("node:vm")
const { randomUUID } = require("node:crypto")
const { execFileSync } = require("node:child_process")
const { createRequire } = require("node:module")
const root = path.resolve(__dirname, "..")
const app = createRequire(path.join(root, "operator-web/package.json"))
const ts = app("typescript")
const jsx = app("react/jsx-runtime")
const flush = () => new Promise(resolve => setImmediate(resolve))
function deferred() { let resolve; const promise = new Promise(r => { resolve = r }); return { promise, resolve } }
function response(payload, ok = true) { return { ok, json: async () => payload } }

function fixture(reply, { locks = { request: async (_key, _options, enter) => enter({}) }, timers = {}, memory = new Map(), clock = Date, balance = () => response({}), weights } = {}) {
    let owner = "fixture-a", broker = "paper", auth = true, active, tree
    let props = { ticker: "123456", name: "합성 종목" }
    let frames = [], dirty = true, writes = 0
    const posts = [], window = new EventTarget()
    const storage = { getItem: key => memory.get(key) ?? null, setItem(key, val) {
        if (key.startsWith("af_blotter") && ++writes === api.failWrite) throw Error("fixture storage")
        memory.set(key, val)
    } }
    function session() {
        const sub = Buffer.from(JSON.stringify({ sub: owner })).toString("base64url")
        memory.set("verity_supabase_session", JSON.stringify({ access_token: "fixture."+sub+".fixture" }))
    }
    session()
    function slot() { return [active.values, active.cursor++] }
    function equal(a,b) { return a && b && a.length === b.length && a.every((v,i) => Object.is(v,b[i])) }
    const react = {
        useState(value) { const [v,i] = slot(); if (!(i in v)) v[i] = value
            return [v[i], next => { const n = typeof next === "function" ? next(v[i]) : next
                if (!Object.is(n,v[i])) { v[i] = n; dirty = true } }] },
        useRef(value) { const [v,i] = slot(); return v[i] ??= { current: value } },
        useMemo(fn,deps) { const [v,i] = slot(); if (!equal(v[i]?.deps,deps)) v[i] = { deps, value: fn() }; return v[i].value },
        useCallback(fn,deps) { return react.useMemo(() => fn,deps) },
        useEffect(fn,deps) { const [v,i] = slot(); if (equal(v[i]?.deps,deps)) return
            v[i]?.cleanup?.(); const item = { deps }; v[i]=item; active.effects.push(() => { item.cleanup=fn() }) },
        useSyncExternalStore(_subscribe,read) { return read() },
    }
    react.useLayoutEffect = react.useEffect
    const profile = async () => auth && broker ? { broker_slug: broker, seed_krw: null } : null
    const imports = { react, "react/jsx-runtime": jsx, "@/lib/theme": { useDark:()=>false,palette:()=>({}),NUM:{} },
        "@/lib/api": { API_BASE:"fixture", fetchOperator: async()=>weights ? {ok:true, data:{weights}} : {ok:false} },
        "@/lib/auth": { authHeaders:()=>auth?{ Authorization:"fixture" }:{},refreshAuth:async()=>auth },
        "@/lib/supabase": { fetchMyProfile:profile } }
    function load(file, baseline) {
        const src = baseline ? execFileSync("git",["show","91956cc3:"+file],{cwd:root,encoding:"utf8"}) : fs.readFileSync(path.join(root,file),"utf8")
        const js = ts.transpileModule(src,{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2022}}).outputText
        const exports={}
        vm.runInNewContext(js,{ exports, require(k){assert.ok(Object.hasOwn(imports,k),k);return imports[k]},
            window, localStorage:storage, navigator:{locks},crypto:{randomUUID}, Event, atob, AbortController, Date:clock,
            setTimeout:timers.setTimeout || (()=>0),clearTimeout:timers.clearTimeout || (()=>{}),
            fetch:async (url,opts)=>{ if(url==="fixture/api/order?market=kr") return balance()
                assert.equal(url,"fixture/api/order");assert.equal(opts.method,"POST")
                posts.push(JSON.parse(opts.body));return reply(opts) } })
        return exports
    }
    const journal=load("operator-web/lib/orderOutcome.ts")
    imports["@/lib/orderOutcome"]=journal
    const Component=load("operator-web/app/components/OrderTicket.tsx",process.env.ORDER_TICKET_BASELINE==="1").default
    function render() {
        let node={type:Component,props,key:"root"}, level=0
        const effects=[]
        while(typeof node.type==="function") {
            if(frames[level]?.key!==node.key || frames[level]?.type!==node.type) {
                for(const f of frames.splice(level)) for(const v of f.values) v?.cleanup?.()
                frames[level]={key:node.key,type:node.type,values:[]}
            }
            active=frames[level++];active.cursor=0;active.effects=[]
            node=node.type(node.props);effects.push(...active.effects)
        }
        tree=node;for(const fn of effects)fn()
    }
    function nodes(n) {
        if(Array.isArray(n))return n.flatMap(nodes)
        if(n===null || n===undefined || typeof n==="boolean")return []
        return n?.props ? [n,...nodes(n.props.children)] : [n]
    }
    const api={posts,journal, failWrite:0,
        async settle() { for(let i=0;i<8;i++){dirty=false;render();await flush();if(!dirty)break}render() },
        button(){return nodes(tree).find(n=>n?.type==="button" && n.props.onClick?.name==="submit")},
        async input(label,value){const n=nodes(tree).find(n=>n?.type==="input" && n.props.placeholder===label)
            assert.ok(n,label);n.props.onChange({target:{value}});await api.settle()},
        async ready(){await api.settle();await api.input("가격 (호가 클릭)","100");await api.input("수량","2")},
        async arm(){assert.equal(api.button().props.disabled,false);await api.button().props.onClick();await api.settle()
            assert.equal(api.button().props.children,"한 번 더 눌러 확정")},
        labeledButton(label){return nodes(tree).find(n=>n?.type==="button" && n.props.children===label)},
        rowValue(label){return nodes(tree).find(n=>n?.props?.k===label)?.props.v},
        text(){return nodes(tree).filter(v=>typeof v==="string").join(" ")},
        setOwner(v){owner=v;session()},setBroker(v){broker=v},setAuth(v){auth=v},select(v){props={...props,ticker:v}},
        rows(who="fixture-a"){return journal.loadOrderEntries(who)},
    }
    return api
}

for(const [name,reply,status] of [
    ["accepted",()=>response({success:true,order_id:"fixture-id"}),"접수"],
    ["business rejection",()=>response({success:false,raw:{rt_cd:"1"}}),"거부"],
    ["missing ID",()=>response({success:true}),"결과 미확인"],
    ["proxy false without business code",()=>response({success:false}),"결과 미확인"],
    ["HTTP 500",()=>response({success:true,order_id:"fake"},false),"결과 미확인"],
    ["null",()=>response(null),"결과 미확인"],
    ["HTML 200",()=>({ok:true,json:async()=>{throw Error("fixture HTML")}}),"결과 미확인"],
    ["transport failure",()=>{throw Error("fixture offline")},"결과 미확인"],
]) test("two-click "+name,async()=>{
    const h=fixture(reply);await h.ready();await h.arm();assert.equal(h.posts.length,0)
    await h.button().props.onClick();await h.settle()
    assert.equal(h.posts.length,1);assert.match(h.text(),new RegExp(status));assert.equal(h.rows().length,1)
    assert.equal(h.rows()[0].status,status);assert.ok(h.rows()[0].id)
    assert.equal(h.rows()[0].pendingUntil,undefined)
    assert.equal(h.rows()[0].brokerOrderId,status==="접수" ? "fixture-id" : undefined)
    assert.equal(h.button().props.disabled,status==="결과 미확인")
})

test("delayed receipt belongs to original owner and original order",async()=>{
    const pending=deferred(),h=fixture(()=>pending.promise);await h.ready();await h.arm()
    const click=h.button().props.onClick,first=click();void click();await flush()
    assert.equal(h.posts.length,1);assert.equal(h.rows()[0].status,"결과 미확인")
    h.select("654321");h.setOwner("fixture-b");await h.settle()
    pending.resolve(response({success:true,order_id:"fixture-id"}));await first;await h.settle()
    assert.equal(h.rows().length,1);assert.equal(h.rows()[0].ticker,"123456");assert.equal(h.rows()[0].qty,2)
    assert.equal(h.rows("fixture-b").length,0);assert.doesNotMatch(h.text(),/주문 접수|fixture-id/)
})

test("changed draft requires a new confirmation; no profile or changed broker prevents POST",async()=>{
    const h=fixture(()=>response({success:true,order_id:"fixture-id"}))
    await h.ready();await h.arm();await h.input("수량","3");await h.arm()
    assert.equal(h.posts.length,0)
    h.setBroker("other-broker");await h.button().props.onClick();await h.settle()
    assert.equal(h.posts.length,0)
    h.setAuth(false);h.setOwner("fixture-b");await h.ready()
    assert.equal(h.button().props.disabled,true)
})

test("durable prewrite precedes POST; failed final write remains blocked across reload until acknowledged",async()=>{
    let now = 1_800_000_000_000
    const clock = class extends Date { static now() { return now } }
    const memory=new Map(),pending=deferred(),h=fixture(()=>pending.promise,{memory,clock})
    await h.ready();await h.arm();h.failWrite=2
    const send=h.button().props.onClick();await flush()
    assert.equal(h.posts.length,1);const id=h.rows()[0].id;assert.equal(h.rows()[0].status,"결과 미확인")
    const reload=fixture(()=>{throw Error("unexpected POST")},{memory,clock});await reload.ready()
    assert.equal(reload.button().props.disabled,true)
    await reload.button().props.onClick();assert.equal(reload.posts.length,0)
    pending.resolve(response({success:true,order_id:"fixture-id"}));await send;await h.settle()
    assert.equal(h.rows()[0].id,id);assert.equal(h.rows()[0].status,"결과 미확인");assert.equal(h.button().props.disabled,true)
    const until = h.rows()[0].pendingUntil
    assert.equal(until, now + 30_000)
    now = until - 1
    assert.throws(() => reload.journal.acknowledgeOrderEntry("fixture-a",id))
    now = until
    assert.equal(reload.rows()[0].reviewed,undefined)
    reload.journal.acknowledgeOrderEntry("fixture-a",id);await reload.settle()
    assert.equal(reload.rows()[0].status,"결과 미확인");assert.equal(reload.button().props.disabled,false)
    assert.equal(reload.posts.length,0);assert.equal(reload.button().props.children,"매수 주문")
})

test("pending write failure prevents transport",async()=>{
    const h=fixture(()=>response({}));await h.ready();await h.arm();h.failWrite=1
    await h.button().props.onClick();await h.settle()
    assert.equal(h.posts.length,0);assert.equal(h.rows().length,0);assert.match(h.text(),/전송하지 않았습니다/)
})

for(const stall of ["fetch","body"])test("15s "+stall+" timeout releases flight and records unknown only",async()=>{
    const never=deferred();let expire,signal,cleared=false
    const timers={setTimeout(fn,ms){if(ms===15000){expire=fn;return 15}return 4},
        clearTimeout(id){if(id===15)cleared=true}}
    const h=fixture(opts=>{signal=opts.signal;return stall==="fetch"?never.promise:{ok:true,json:()=>never.promise}},{timers})
    await h.ready();await h.arm();const send=h.button().props.onClick();await flush()
    expire();await send;await h.settle()
    assert.ok(signal.aborted);assert.ok(cleared);assert.equal(h.rows()[0].status,"결과 미확인")
    assert.equal(h.posts.length,1);assert.ok(h.button().props.disabled);assert.match(h.text(),/증권사 주문 내역/)
    never.resolve(stall==="fetch"?response({success:true,order_id:"late"}):{success:true,order_id:"late"})
    await flush();assert.equal(h.rows()[0].status,"결과 미확인")
    h.journal.acknowledgeOrderEntry("fixture-a",h.rows()[0].id);await h.settle()
    assert.equal(h.button().props.disabled,false);assert.equal(h.posts.length,1)
})

test("busy cross-tab broker lock never enters transport",async()=>{
    const scopes=[];const locks={request(key,opts,cb){assert.equal(opts.ifAvailable,true);scopes.push(key);return cb(null)}}
    const h=fixture(()=>response({}),{locks});await h.ready();await h.arm();await h.button().props.onClick();await h.settle()
    assert.equal(scopes.length,1);assert.match(scopes[0],/fixture-a/);assert.match(scopes[0],/paper/)
    assert.equal(h.posts.length,0);assert.equal(h.rows().length,0)
})

test("unsupported Web Locks disables ticket with reason and never POSTs", async () => {
    const h = fixture(() => { throw Error("unexpected POST") }, { locks: null })
    await h.ready()
    assert.equal(h.button().props.disabled, true)
    assert.match(h.text(), /탭 간 주문 잠금을 지원하지 않아/)
    // A stale/programmatic click must also fail closed, not only the disabled UI.
    await h.button().props.onClick(); await h.settle()
    await h.button().props.onClick(); await h.settle()
    assert.equal(h.posts.length, 0); assert.equal(h.rows().length, 0)
})

test("rejected lock acquisition never POSTs or writes an order", async () => {
    const locks = { request: async () => { throw Error("fixture lock rejection") } }
    const h = fixture(() => response({}), { locks })
    await h.ready(); await h.arm(); await h.button().props.onClick(); await h.settle()
    assert.equal(h.posts.length, 0); assert.equal(h.rows().length, 0)
    assert.match(h.text(), /전송하지 않았습니다/)
})

test("acquired Web Lock wraps exactly one accepted POST", async () => {
    let acquired = false, calls = 0
    const locks = { request: async (_key, opts, enter) => {
        assert.equal(opts.ifAvailable, true); calls++; acquired = true
        try { return await enter({}) } finally { acquired = false }
    } }
    const h = fixture(() => { assert.equal(acquired, true); return response({ success: true, order_id: "fixture-lock" }) }, { locks })
    await h.ready(); await h.arm(); await h.button().props.onClick(); await h.settle()
    assert.equal(calls, 1); assert.equal(h.posts.length, 1); assert.equal(h.rows()[0].status, "접수")
})

test("ORD01: another tab cannot acknowledge an in-flight order", async () => {
    const memory = new Map()
    const pending = deferred()
    const first = fixture(() => pending.promise, { memory })
    const other = fixture(() => response(null), { memory })
    await first.ready()
    await other.ready()
    await first.arm()
    await other.arm()
    const sending = first.button().props.onClick()
    await flush()

    const [entry] = other.rows()
    assert.equal(entry.status, "결과 미확인")
    assert.throws(() => other.journal.acknowledgeOrderEntry("fixture-a", entry.id))
    assert.equal(other.rows()[0].reviewed, undefined)
    // This tab was already armed before the first tab persisted the pending order.
    await other.button().props.onClick()
    await other.settle()
    assert.equal(other.button().props.disabled, true)
    assert.deepEqual([first.posts.length, other.posts.length], [1, 0])

    pending.resolve(response(null))
    await sending
    const [outcome] = other.rows()
    assert.equal(outcome.id, entry.id)
    assert.equal(outcome.pendingUntil, undefined)
    assert.equal(outcome.status, "결과 미확인")
    other.journal.acknowledgeOrderEntry("fixture-a", entry.id)
    await other.settle()
    assert.equal(other.button().props.children, "매수 주문")
    assert.equal(other.button().props.disabled, false)
    assert.deepEqual([first.posts.length, other.posts.length], [1, 0])
})

test("balance distinguishes confirmed zero holdings from unknown sell capacity", async () => {
    const summary = [{ dnca_tot_amt: "500", tot_evlu_amt: "1,000" }]
    const cases = [
        ["confirmed empty", response({ rt_cd: "0", output1: [], output2: summary }), "보유 0주"],
        ["HTTP failure", response({ rt_cd: "0", output1: [], output2: summary }, false), "잔고 조회 실패"],
        ["broker failure", response({ rt_cd: "1", output1: [], output2: summary }), "잔고 조회 실패"],
        ["missing holdings", response({ rt_cd: "0", output2: summary }), "잔고 조회 실패"],
        ["unknown quantity", response({ rt_cd: "0", output1: [{ pdno: "123456" }], output2: summary }), "잔고 조회 실패"],
        ["object pdno", response({ rt_cd: "0", output1: [{ pdno: { code: "123456" }, hldg_qty: "3", pchs_avg_pric: "80" }], output2: summary }), "잔고 조회 실패"],
        ["numeric pdno", response({ rt_cd: "0", output1: [{ pdno: 123456, hldg_qty: "3", pchs_avg_pric: "80" }], output2: summary }), "잔고 조회 실패"],
        ["confirmed holding", response({ rt_cd: "0", output1: [{ pdno: "123456", hldg_qty: "3", pchs_avg_pric: "80" }], output2: summary }), "가능 3주"],
    ]
    for (const [name, payload, expected] of cases) {
        const pending = deferred()
        const h = fixture(() => { throw Error("unexpected POST") }, {
            balance: () => pending.promise, weights: { "123456": 0.25 },
        })
        await h.ready()
        assert.match(h.text(), /잔고 조회 중/, name)
        pending.resolve(payload)
        await h.settle()
        const ok = expected !== "잔고 조회 실패"
        assert.equal(h.rowValue("예수금"), ok ? "500원" : "잔고 조회 실패", name)
        assert.equal(h.rowValue("전량 체결 시 예상 평단"), expected === "가능 3주" ? "80 → 88" : undefined, name)
        assert.equal(h.text().includes("중용 목표"), ok, name)
        await h.labeledButton("매도").props.onClick()
        await h.settle()
        assert.ok(h.text().includes(expected), name)
        assert.equal(h.text().includes("보유 0주"), expected === "보유 0주", name)
        assert.equal(h.labeledButton("최대").props.disabled, expected !== "가능 3주", name)
        assert.equal(h.button().props.disabled, false, name)
        assert.equal(h.posts.length, 0, name)
    }
})

const journalKey = "af_blotter_v2:fixture-a"
const legacyPending = { ts: "fixture-old", ticker: "123456", side: "BUY", qty: 2, price: 100, status: "결과 미확인" }

for (const [kind, bytes] of [
    ["invalid JSON", "[{"],
    ["invalid root", '{"rows":[]}'],
    ["invalid row beside pending order", JSON.stringify([legacyPending, { ticker: "broken" }])],
    ["object name", JSON.stringify([{ ...legacyPending, status: "접수", name: { label: "fixture" } }])],
    ["storage read exception", JSON.stringify([legacyPending])],
]) test("unreadable journal preserves bytes and blocks POST: " + kind, async () => {
    let readFails = false
    const memory = new Map()
    const read = memory.get.bind(memory)
    memory.get = key => {
        if (key === journalKey && readFails) throw Error("fixture read failure")
        return read(key)
    }
    const h = fixture(() => response({}), { memory })
    await h.ready()
    await h.arm()
    memory.set(journalKey, bytes)
    readFails = kind === "storage read exception"
    // No storage notification: the already-armed click must reread before proceeding.
    await h.button().props.onClick()
    await h.settle()
    assert.equal(h.posts.length, 0)
    assert.equal(h.button().props.disabled, true)
    assert.match(h.text(), /기존 주문 기록을 읽을 수 없어/)
    const reload = fixture(() => response({}), { memory })
    await reload.ready()
    assert.equal(reload.button().props.disabled, true)
    assert.match(reload.text(), /기존 주문 기록을 읽을 수 없어/)
    assert.equal(reload.posts.length, 0)
    assert.equal(read(journalKey), bytes)
})

test("unreadable history after confirmation preflight prevents durable write and POST", async () => {
    const memory = new Map()
    const locks = { request(_key, _options, enter) {
        memory.set(journalKey, "broken after confirmation")
        return enter({})
    } }
    const h = fixture(() => response({}), { memory, locks })
    await h.ready()
    await h.arm()
    await h.button().props.onClick()
    await h.settle()
    assert.equal(h.posts.length, 0)
    assert.equal(memory.get(journalKey), "broken after confirmation")
    assert.equal(h.button().props.disabled, true)
    assert.match(h.text(), /기존 주문 기록을 읽을 수 없어/)
})

test("legacy unknown broker blocks all of the owner's brokers until reviewed", async () => {
    for (const broker of ["paper", "other-broker"]) {
        const memory = new Map([[journalKey, JSON.stringify([legacyPending])]])
        const h = fixture(() => response({}), { memory })
        h.setBroker(broker)
        await h.ready()
        assert.equal(h.button().props.disabled, true)
        await h.button().props.onClick()
        assert.equal(h.posts.length, 0)
        h.journal.acknowledgeOrderEntry("fixture-a", legacyPending.ts)
        await h.settle()
        assert.equal(h.button().props.disabled, false)
        assert.equal(h.rows()[0].status, "결과 미확인")
    }
    const memory = new Map([[journalKey, JSON.stringify([{ ...legacyPending, broker: "other-broker" }])]])
    const h = fixture(() => response({}), { memory })
    await h.ready()
    assert.equal(h.button().props.disabled, false)
})

for (const [field, label] of [["quantity", "수량"], ["price", "가격 (호가 클릭)"]]) {
    test("unsafe " + field + " cannot arm, journal or POST", async () => {
        const memory = new Map()
        const h = fixture(() => response({}), { memory })
        await h.ready()
        for (const value of ["9007199254740992", "9".repeat(400)]) {
            await h.input(label, value)
            assert.equal(h.button().props.disabled, true)
            await h.button().props.onClick()
            await h.settle()
            assert.equal(h.button().props.children, "매수 주문")
            assert.equal(h.posts.length, 0)
            assert.equal(memory.has(journalKey), false)
        }
    })
}
