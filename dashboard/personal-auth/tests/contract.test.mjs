import test from 'node:test'
import assert from 'node:assert/strict'
import {validFeedback,validReply,freshness,readSequence} from '../public/app.js'

const a = {locator:'a'.repeat(32),project:'Example',brief:'Read',criterion:'Ready?',role:'reviewer',
  expires:5000,version:1,actions:['feedback'],response:null}
const valid = (...assignments) => validReply('view',200,{state:'ready',assignments})
test('validate all rows before rendering any', () => {
  assert.ok(valid() && valid(a))
  for (const patch of [{hidden:3},{role:'admin'},{actions:['approve']},{version:0},{expires:null},
    {criterion:null},{locator:'short'},{response:{action:'feedback',text:'OK'}}]) {
    assert.ok(!valid(a,{...a,locator:'b'.repeat(32),...patch}))
  }
  assert.ok(!valid(a,a))
  assert.ok(!validReply('view',200,{state:'ready',assignments:[a]},'b'.repeat(32)))
  assert.ok(!validReply('view',200,{state:'ready',assignments:[]},a.locator))
})
test('guest cannot receive a criterion, reviewer response or extra keys', () => {
  const guest = {...a,criterion:null,role:'guest',actions:['acknowledge']}
  assert.ok(valid(guest))
  assert.ok(!valid({...guest,criterion:'secret'}))
  const done = {...guest,actions:[],response:{action:'acknowledge',text:''}}
  assert.ok(valid(done))
  assert.ok(!valid({...done,response:{action:'feedback',text:'private'}}))
  assert.ok(!valid({...done,response:{...done.response,id:1}}))
  assert.ok(valid({...done,criterion:'review?',role:'owner',expires:null}))
  assert.ok(!valid({...guest,role:'owner',expires:null}))
})
test('require exact status, operation and shape', () => {
  assert.ok(validReply('logout',200,{state:'signed-out'}))
  assert.ok(validReply('respond',409,{state:'duplicate'}))
  assert.ok(!validReply('respond',200,{state:'duplicate'}))
  assert.ok(!validReply('view',404,{state:'unavailable',count:1}))
  assert.ok(!validReply('login',200,{state:'connected',expires:1,display:'Example'}))
  assert.ok(!validReply('session',200,{state:'connected',expires:1,display:'Example',binding:'x',agent:1}))
})
test('feedback counts Unicode code points', () => {
  assert.ok(validFeedback('🌊'.repeat(500)))
  assert.ok(!validFeedback('🌊'.repeat(501)))
  assert.ok(!validFeedback(' \n '))
})
test('expire from request start or earlier grant or session', () => {
  assert.equal(freshness(0,9000,[a]),4200)
  assert.equal(freshness(2000,9000,[{expires:null},a]),5000)
  assert.equal(freshness(2000,4000,[a]),4000)
})
test('late completions cannot supersede newer decisions', () => {
  const read = readSequence()
  const early = read(), later = read()
  assert.ok(later())
  assert.ok(!early())
  assert.ok(read()())
})
