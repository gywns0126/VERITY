const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const vm = require('node:vm')
const path = require('node:path')
const ts = require('../operator-web/node_modules/typescript')
const source = fs.readFileSync(path.join(__dirname, '../operator-web/lib/orderOutcome.ts'), 'utf8')
function fixture() {
    const data = new Map()
    const exports = {}
    vm.runInNewContext(ts.transpileModule(source, {compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 }}).outputText, {
        exports, atob, Event, localStorage: { getItem: k => data.get(k) ?? null, setItem: (k,v) => data.set(k,v) },
        window: { dispatchEvent() {} },
    })
    return { api: exports, data }
}
test('explicit broker success, refusal, and unknown transport remain distinct', () => {
    const {api:a} = fixture()
    const received = a.classifyOrderOutcome(true,{success:true,order_id:'00123',raw:{rt_cd:'0', output:{ODNO:'00123'}}})
    assert.equal(received.status,'접수')
    assert.equal(received.brokerOrderId,'00123')
    assert.equal(a.classifyOrderOutcome(true,{success:true,order_id:'00123',raw:{rt_cd:'0',output:{ODNO:' 00123 '}}}).brokerOrderId,'00123')
    assert.equal(a.classifyOrderOutcome(true,{success:true,order_id:'0000'}).status,'결과 미확인')
    assert.equal(a.classifyOrderOutcome(true,{success:true,order_id:'00123',raw:{rt_cd:'0',output:{}}}).status,'결과 미확인')
    assert.equal(a.classifyOrderOutcome(true,{success:true,order_id:'123',raw:{output:{ODNO:'456'}}}).status,'결과 미확인')
    assert.equal(a.classifyOrderOutcome(true,{success:false,raw:{rt_cd:'1'},message:'거절'}).status,'거부')
    for (const body of [null,{},[],true,{success:true},{success:true,order_id:'123',raw:{rt_cd:'1'}},{success:false,raw:{rt_cd:''}},{success:false,message:'upstream returned non-JSON'}, {success:'true',order_id:'123'}]) {
        assert.equal(a.classifyOrderOutcome(true,body).status,'결과 미확인')
    }
    assert.equal(a.classifyOrderOutcome(false,{success:true,order_id:'123'}).status,'결과 미확인')
})
test('owner records exclude unscoped history and preserve unknown until acknowledgement', () => {
    const {api:a,data} = fixture()
    data.set('af_blotter', JSON.stringify([{ticker:'old',status:'접수'}]))
    const e = {ts:'2026-11-29T12:00:00Z',ticker:'005930',side:'BUY',qty:2,price:100,status:'결과 미확인',broker:'one'}
    a.appendOrderEntry('A',e)
    assert.equal(a.loadOrderEntries('A').length,1)
    assert.equal(a.loadOrderEntries('B').length,0)
    a.clearOrderEntries('A')
    assert.equal(a.loadOrderEntries('A').length,1)
    a.acknowledgeOrderEntry('A',e.ts)
    assert.equal(a.loadOrderEntries('A')[0].reviewed,true)
    assert.equal(a.loadOrderEntries('A')[0].status,'결과 미확인')
    assert.ok(data.has('af_blotter'))
})
test('owner survives token renewal and changes with another identity', () => {
    const {api:a,data} = fixture()
    for (const owner of ['A','A','B']) {
        data.set('verity_supabase_session',JSON.stringify({access_token:'x.'+Buffer.from(JSON.stringify({sub:owner})).toString('base64url')+'.sig'}))
        assert.equal(a.getOrderOwner(),owner)
    }
    data.delete('verity_supabase_session')
    assert.equal(a.getOrderOwner(),null)
})

test('one request updates its pending record without duplicating another request', () => {
    const {api:a} = fixture()
    const e = {ts:'one',ticker:'005930',side:'BUY',qty:2,price:100,status:'결과 미확인'}
    a.appendOrderEntry('A',e)
    a.appendOrderEntry('A',{...e,ts:'two'})
    a.appendOrderEntry('A',{...e,status:'접수'})
    assert.equal(a.loadOrderEntries('A').length,2)
    assert.equal(a.loadOrderEntries('A').find(r => r.ts === 'one').status,'접수')
    assert.equal(a.loadOrderEntries('A').find(r => r.ts === 'two').status,'결과 미확인')
})

test('pending records survive history limits and identical timestamps with distinct ids', () => {
    const {api:a} = fixture()
    const e = {id:'pending1',ts:'same',ticker:'005930',side:'BUY',qty:2,price:100,status:'결과 미확인'}
    a.appendOrderEntry('A',e)
    a.appendOrderEntry('A',{...e,id:'pending2'})
    for(let i=0;i<55;i++) a.appendOrderEntry('A',{...e,id:'done'+i,status:'접수'})
    assert.equal(a.loadOrderEntries('A').filter(r=>r.status==='결과 미확인').length,2)
    a.acknowledgeOrderEntry('A','pending1')
    assert.equal(a.loadOrderEntries('A').find(r=>r.id==='pending2').reviewed,undefined)
})
test('in-flight acknowledgement is refused even through a stale other-tab handler', () => {
    const {api:a} = fixture()
    a.appendOrderEntry('A',{id:'active',ts:'same',ticker:'005930',side:'BUY',qty:2,price:100,status:'결과 미확인',pendingUntil:Date.now()+30000})
    assert.throws(()=>a.acknowledgeOrderEntry('A','active'),/응답/)
    assert.equal(a.loadOrderEntries('A')[0].reviewed,undefined)
})
test('corrupt or invalid stored history cannot be overwritten as an empty list', () => {
    for (const raw of ['{', 'null', '{}', '[null]', '[{"status":"결과 미확인"}]']) {
        const {api:a,data} = fixture()
        data.set('af_blotter_v2:A',raw)
        assert.throws(()=>a.loadOrderEntries('A'))
        assert.throws(()=>a.appendOrderEntry('A',{id:'new',ts:'same',ticker:'005930',side:'BUY',qty:2,price:100,status:'결과 미확인'}))
        assert.equal(data.get('af_blotter_v2:A'),raw)
    }
})
