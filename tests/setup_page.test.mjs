// The page's own validation of server replies. Run: node --test tests/setup_page.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import {validReply} from '../owner/public/app.js'

const row = (extra = {}) => ({locator:'a'.repeat(32),project:'Demo',brief:'Connect this computer',criterion:'Setup',version:1,
  role:'reviewer',actions:['setup'],response:null,expires:Date.now()+60000,...extra})
const view = (assignment, display = 'Reviewer') => validReply('view',200,{state:'ready',assignments:[assignment]},null,display)
const device = (extra = {}) => ({name:'Tims-Mac',platform:'macos',state:'available',...extra})

test('setup rows may carry registered computers',()=>{
  assert(view(row()))
  assert(view(row({devices:[]})))
  assert(view(row({devices:[device()]})))
  assert(view(row({devices:[device(),device({name:'Büro PC',platform:'windows',state:'paused'}),device()]})))
})

test('any other device shape is refused',()=>{
  const {state,...missing} = device()
  for (const devices of [null,{},'x',[null],[[]],['Tims-Mac'],[missing],[device({id:'1'})],[device({name:''})],[device({name:7})],
    [device({platform:'linux'})],[device({state:'withdrawn'})],[device(),device({state:null})]]) {
    assert(!view(row({devices})),JSON.stringify(devices))
  }
  assert(!view(row({devices:[],more:1})))
})

test('all other rows stay exactly as they were',()=>{
  const feedback = row({actions:['feedback']})
  assert(view(feedback))
  assert(!view({...feedback,devices:[]}))
  assert(!view({...row(),actions:[],response:{action:'feedback',text:'Done'},devices:[]}))
  const owner = {...row(),role:'owner',actions:[],expires:null}
  assert(view(owner,'Owner'))
  assert(!view({...owner,devices:[]},'Owner'))
  assert(!view({...owner,actions:['setup'],devices:[]},'Owner'))
})

test('only the pair of native installers is accepted',()=>{
  const kit = target => ({filename:`swarmarium-${target}.zip`,bytes:5,sha256:'b'.repeat(64),download:'/owner/v1/qa-kit-'+target})
  const accepts = body => validReply('qa-setup',200,body,null,'Reviewer')
  assert(accepts({macos:kit('macos'),windows:kit('windows')}))
  assert(!accepts({macos:kit('windows'),windows:kit('macos')}))
  assert(!accepts({macos:kit('macos')}))
  assert(!accepts({...kit('qa'),download:'/owner/v1/qa-kit'}))
  assert(!validReply('qa-setup',200,{macos:kit('macos'),windows:kit('windows')},null,'Owner'))
})
