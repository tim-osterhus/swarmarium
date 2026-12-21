import test from 'node:test'
import assert from 'node:assert/strict'
import {validFeedback,validReply,request} from '../public/app.js'

const session={state:'connected',display:'Reviewer',binding:'c'.repeat(64),expires:1800000000000}
const item={locator:'a'.repeat(32),project:'Example',brief:'Read',criterion:'Ready?',role:'reviewer',
  version:2,actions:['feedback'],response:null,expires:session.expires}
const feedback={action:'feedback',text:'The return path works.'}
const done={...item,actions:[],response:feedback}
const owner={...done,role:'owner',expires:null}
const ready=(...assignments)=>({state:'ready',assignments})
const valid=(...rows)=>validReply('view',200,ready(...rows),null,'Reviewer')

test('reviewer session accepts only its single scoped view',()=>{
  assert.ok(validReply('session',200,session))
  assert.ok(valid(item) && valid(done))
  assert.ok(!valid() && !valid(item,{...item,locator:'b'.repeat(32)}))
  assert.ok(!valid(owner))
  assert.ok(!validReply('view',200,ready(item),null,'Owner'))
  assert.ok(!validReply('view',200,ready(item),'b'.repeat(32),'Reviewer'))
  assert.ok(!validReply('view',200,ready(),null,'Guest'))
  assert.ok(validReply('view',200,ready(owner),null,'Owner'))
})
test('reject extra data, invalid deadlines and extra actions',()=>{
  for (const patch of [{actions:[]},{actions:['approve']},{expires:null},{expires:0},{actions:['feedback','feedback']},
    {response:feedback},{identity:'hidden'},{version:-1},{role:'owner'}]) assert.ok(!valid({...item,...patch}))
  for (const patch of [{action:'approve'},{text:' '},{account:'hidden'},{text:'a'.repeat(501)}]) {
    const response={...feedback,...patch}
    assert.ok(!valid({...done,response}))
    assert.ok(!validReply('view',200,ready({...owner,response})))
  }
})
test('feedback accepts 1–500 nonblank Unicode scalar values',()=>{
  for (const value of [null,1,'',' \n\t','\ud800','a\udc00','🌊'.repeat(501)]) assert.ok(!validFeedback(value))
  for (const value of ['🌊'.repeat(500),'OK','<strong>plain</strong>','e\u0301']) assert.ok(validFeedback(value))
})
test('response status must match state and operation',()=>{
  for (const [status,state] of [[200,'recorded'],[400,'invalid'],[409,'stale'],[409,'duplicate'],[404,'unavailable']]) {
    assert.ok(validReply('respond',status,{state},item.locator,'Reviewer'))
    assert.ok(!validReply('respond',status,{state,meta:true},item.locator,'Reviewer'))
    assert.ok(!validReply('session',status,{state}))
  }
  assert.ok(!validReply('respond',200,{state:'recorded'},item.locator,'Owner'))
  assert.ok(!validReply('respond',409,{state:'recorded'},item.locator,'Reviewer'))
})
test('only the four feedback fields and the session binding are sent once',async t=>{
  const payload={locator:item.locator,version:item.version,...feedback}
  const fetch=t.mock.method(globalThis,'fetch',async()=>{throw Error()})
  assert.deepEqual(await request('respond',session,item.locator,payload),{status:0})
  assert.equal(fetch.mock.callCount(),1)
  const [path,options]=fetch.mock.calls[0].arguments
  assert.equal(path,'/owner/v1/respond')
  assert.equal(options.method,'POST')
  assert.deepEqual(JSON.parse(options.body),payload)
  assert.deepEqual(options.headers,{'Content-Type':'application/json','X-Personal-Binding':session.binding})
  assert.equal(options.cache,'no-store')
  assert.equal(options.credentials,'same-origin')
  assert.equal(options.redirect,'error')
})
