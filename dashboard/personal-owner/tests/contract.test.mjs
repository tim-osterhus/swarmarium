import test from 'node:test'
import assert from 'node:assert/strict'
import {readdirSync, readFileSync} from 'node:fs'
import {validReply,request} from '../public/app.js'

const id = 'a'.repeat(32)
const session = {state:'connected',binding:'b'.repeat(64),display:'Owner',expires:1800000000000}
const row = {locator:id,project:'Example',brief:'Read',criterion:'Check',role:'owner',actions:[],
  version:1,response:null,expires:null}
const ready = (...assignments)=>({state:'ready',assignments})

test('publish exactly three local files and no credential entry',()=>{
  assert.deepEqual(readdirSync('public').sort(),['app.js','index.html','style.css'])
  const html = readFileSync('public/index.html','utf8')
  const js = readFileSync('public/app.js','utf8')
  assert.doesNotMatch(html,/<(?:form|input|iframe|select|style)\b|style=| on\w+=|https?:/i)
  assert.doesNotMatch(js,/innerHTML|localStorage|sessionStorage|indexedDB|document.cookie|serviceWorker|console\.|\/personal\/v1|https?:\/\//)
})
test('strict connected and signed-out shapes',()=>{
  for (const op of ['start','session']) {
    assert.ok(validReply(op,200,session))
    for (const patch of [{email:'private'},{display:'Guest'},{binding:'B'.repeat(64)},{expires:0}])
      assert.ok(!validReply(op,200,{...session,...patch}))
  }
  assert.ok(validReply('logout',200,{state:'signed-out'}))
  assert.ok(!validReply('logout',200,{state:'refused'}))
  assert.ok(!validReply('logout',200,{state:'signed-out',redirect:'/'}))
})
test('no extra fields, other roles, actions or previous responses',()=>{
  assert.ok(validReply('view',200,ready()))
  assert.ok(validReply('view',200,ready(row)))
  assert.ok(!validReply('view',200,{...ready(),count:1}))
  for (const patch of [{role:'guest'},{actions:['feedback']},{response:{}},{version:0},
    {agent:'private'},{expires:1},{project:null},{brief:[]},{criterion:null},{locator:id.toUpperCase()}])
    assert.ok(!validReply('view',200,ready(row,{...row,locator:'c'.repeat(32),...patch})))
})
test('direct views must match exactly one requested assignment',()=>{
  assert.ok(validReply('view',200,ready(row),id))
  assert.ok(!validReply('view',200,ready(),id))
  assert.ok(!validReply('view',200,ready(row),'c'.repeat(32)))
  assert.ok(!validReply('view',200,ready(row,row)))
  assert.ok(!validReply('view',200,ready(row,{...row,locator:'c'.repeat(32)}),id))
})
test('match failures by status and state',()=>{
  for (const [status,state] of [[401,'signed-out'],[403,'refused'],[404,'unavailable'],[503,'disconnected']]) {
    assert.ok(validReply('view',status,{state},id))
    assert.ok(!validReply('view',status,{state,debug:true},id))
    assert.ok(!validReply('view',status,{state:'ready'},id))
  }
  assert.ok(!validReply('view',404,{state:'unavailable'}))
  assert.ok(!validReply('view',500,{state:'disconnected'}))
})
test('same-origin POST with exact body and binding placement',async t=>{
  const calls=[]
  t.mock.method(globalThis,'fetch',async (path,options)=>{
    calls.push({path,...options})
    return Response.json({state:'refused'},{status:403,headers:{'Cache-Control':'private, no-store'}})
  })
  for (const [op,target] of [['session'],['start'],['view'],['view',id],['logout']]) {
    assert.equal((await request(op,session,target)).status,403)
    const r=calls.at(-1)
    assert.equal(r.path,'/owner/v1/'+op)
    assert.equal(r.body,target?JSON.stringify({locator:id}):'{}')
    assert.equal(r.method,'POST')
    assert.equal(r.cache,'no-store')
    assert.equal(r.credentials,'same-origin')
    assert.equal(r.mode,'same-origin')
    assert.equal(r.redirect,'error')
    const headers={'Content-Type':'application/json'}
    if (['view','logout'].includes(op)) headers['X-Personal-Binding']=session.binding
    assert.deepEqual(r.headers,headers)
  }
  assert.equal(calls.length,5)
})
test('bad responses and interrupted mutations fail closed without replay',async t=>{
  const replies=[new Response('challenge'),Response.json({state:'signed-out',extra:true})]
  const fetch=t.mock.method(globalThis,'fetch',async ()=>{
    if (replies.length) return replies.shift()
    throw Error()
  })
  for (const op of ['session','logout','start']) assert.deepEqual(await request(op,session),{status:0})
  assert.equal(fetch.mock.callCount(),3)
})
