import {chromium} from 'playwright'
import {spawn} from 'node:child_process'
import {once} from 'node:events'
import {createInterface} from 'node:readline'
import {mkdirSync, readFileSync, writeFileSync} from 'node:fs'
import {join, resolve} from 'node:path'
import {release} from 'node:os'
import {setTimeout as wait} from 'node:timers/promises'
import {validReply} from '../public/app.js'
import {markers,checkMarkers} from '../markers.mjs'

const [root,output] = process.argv.slice(2)
const feedback = 'The summary is reachable. Keep the return link.'
const criterion = 'Can the summary be reached again?'
const missing = '0'.repeat(32)
const base = '/personal/v1/'
const press = (page,name) => page.getByRole('button',{name,exact:true}).click()
const visible = (page,text) => page.getByText(text,{exact:true}).first().waitFor()
const check = value => { if (!value) throw Error('Check failed') }
const axe = readFileSync('node_modules/axe-core/axe.min.js','utf8')
let stage

async function run(width,height) {
  const dir = join(output,String(width))
  mkdirSync(dir,{recursive:true})
  const report = {width,height,os:process.platform+' '+release(),cases:[],screens:[],cleanup:false}
  stage = 'launch'
  const service = spawn(resolve(root,'venv/Scripts/python.exe'),
    ['-B','-m','tests.personal_lab',resolve('public')],{
      windowsHide:true, cwd:resolve(root,'core-5ad1aa0'),stdio:['pipe','pipe','ignore']
    })
  const closed = once(service,'close')
  const lines = createInterface({input:service.stdout})[Symbol.asyncIterator]()
  const receive = async () => JSON.parse((await lines.next()).value)
  async function command(op,key,params={}) {
    service.stdin.write(JSON.stringify({op,key,...params})+'\n')
    const reply = await receive()
    check(reply.ok)
    if (reply.links) links = reply.links
    return reply
  }
  let browser,links
  try {
    const ready = await receive()
    const {origin,users,spki} = ready
    links = ready.links
    check(/^https:\/\/personal-[a-f0-9]+\.localhost:\d+$/.test(origin))
    check(/^[A-Za-z0-9+/]{43}=$/.test(spki))
    browser = await chromium.launch({args:['--ignore-certificate-errors-spki-list='+spki,
      '--host-resolver-rules=MAP '+new URL(origin).hostname+' 127.0.0.1']})
    report.chromium = browser.version()
    let bad = false
    const pass = id => {
      check(!bad)
      report.cases.push(id)
      console.log(width,id,'PASS')
    }
    const newPage = async context => {
      if (!context) {
        context = await browser.newContext({viewport:{width,height},serviceWorkers:'block'})
        await context.route('**/*',route => {
          const url = new URL(route.request().url())
          if (url.origin !== origin || url.search || !(
            ['/','/app.js','/style.css','/favicon.ico','/personal/v2/view'].includes(url.pathname) ||
            /^\/personal\/v1\/(session|login|view|respond|logout|unknown)$/.test(url.pathname)
          )) { bad = true; return route.abort() }
          return route.continue()
        })
      }
      const p = await context.newPage()
      p.setDefaultTimeout(6500)
      p.on('pageerror',()=>{bad=true})
      p.on('request',r=>{
        if (r.headers().authorization || (r.url().includes('/personal/') && r.method() !== 'POST')) bad=true
      })
      return p
    }
    const visit = (p,locator) => p.goto(origin+'/' + (locator ? '#'+locator : ''))
    async function login(p,user,invalid=false) {
      await p.locator('#username').fill(users[user].username)
      await p.locator('#password').fill(invalid ? 'deliberately-invalid' : users[user].password)
      const reply = p.waitForResponse(r=>r.url()===origin+base+'login')
      await p.locator('#password').press('Enter')
      const response = await reply
      check(response.status()===(invalid ? 401 : 200))
      check(validReply('login',response.status(),await response.json()))
      if (invalid) return visible(p,'Sign-in failed. Check your details.')
      const cookies = await p.context().cookies()
      check(cookies.length===1 && cookies.every(c=>c.secure && c.httpOnly && c.sameSite==='Strict' &&
        c.domain===new URL(origin).hostname && c.path==='/'))
    }
    async function surface(p,keys,shot) {
      const state = await p.evaluate(async()=>({
        dom:document.documentElement.outerHTML, url:location.href, history:history.state,
        clean:!localStorage.length && !sessionStorage.length && !document.cookie &&
          !(await caches.keys()).length && !(await indexedDB.databases()).length &&
          !document.querySelector('select,input[type=hidden],iframe') &&
          document.documentElement.scrollWidth<=innerWidth
      }))
      check(state.url===origin+'/' && state.history===null && state.clean)
      checkMarkers(state.dom,keys)
      checkMarkers(await p.locator('body').ariaSnapshot(),keys)
      check(!/private-order-detail-|never-share-|Private order |Slate/.test(state.dom))
      for (const locator of Object.values(links)) check(!state.dom.includes(locator))
      if (!keys.includes('C')) check(!state.dom.includes('Basalt'))
      if (!keys.length) check(!state.dom.includes('Quartz'))
      if (shot) {
        check(!await p.locator('#signin').count())
        const issues = await p.evaluate(async source=>{
          // Execute the scanner from the isolated test process, never ship it.
          (0,eval)(source)
          const result = await window.axe.run(document,{runOnly:{type:'tag',
            values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})
          return result.violations.map(v=>v.id)
        },axe)
        if (issues.length) console.log('axe',issues.join(','))
        check(!issues.length)
        await p.screenshot({path:join(dir,shot+'.png'),fullPage:true,mask:[p.locator('#account span')],maskColor:'#24414a'})
        report.screens.push(shot)
      }
    }
    // Independent same-origin requests. Keep bindings and cookies inside this disposable context.
    async function api(p,op,payload,status,state,path=base) {
      const reply = await p.evaluate(async ({op,payload,path})=>{
        async function send(endpoint,body,binding) {
          const headers = {'Content-Type':'application/json'}
          if (binding) headers['X-Personal-Binding']=binding
          return fetch(endpoint,{method:'POST',headers,body:JSON.stringify(body),
            cache:'no-store',credentials:'same-origin',redirect:'error'})
        }
        const session = await (await send('/personal/v1/session',{})).json()
        const response = await send(path+op,payload,session.binding)
        return {status:response.status,body:await response.json(),
          headers:[...response.headers].filter(([key])=>key!=='date')}
      },{op,payload,path})
      check(reply.status===status && reply.body.state===state)
      check(validReply(op,status,reply.body,payload.locator))
      check(Object.fromEntries(reply.headers)['cache-control']==='no-store')
      return reply
    }
    async function view(p,role,keys,locator) {
      const {body} = await api(p,'view',locator ? {locator} : {},200,'ready')
      checkMarkers(body,keys)
      check(body.assignments.length===keys.length)
      return keys.map(key=>{
        const row=body.assignments.find(r=>r.locator===links[key])
        check(row && row.brief===markers[key] && row.role===role &&
          row.project===(key==='C'?'Basalt':'Quartz') && row.criterion===(role==='guest'?null:criterion))
        return row
      })
    }
    const write = (locator,version=1,action='feedback')=>({
      locator,version,action,text:action==='feedback'?feedback:''
    })
    const denied = async (p,locator) => {
      await visit(p,locator)
      await visible(p,'Assignment unavailable')
      await surface(p,[])
      const read = await api(p,'view',{locator},404,'unavailable')
      const result = await api(p,'respond',write(locator,99),404,'unavailable')
      check(JSON.stringify(read)===JSON.stringify(result))
      return JSON.stringify(read)
    }
    async function counts(a,b) {
      const {effects,counts} = await command('inspect')
      check(!effects && counts.A===a && counts.B===b && !counts.C && !counts.D)
    }
    // Timestamp DOM removal directly. Locator wait backoff distorts the 4.5 second bound.
    async function measureClear(p) {
      await p.evaluate(marker=>{
        const main=document.querySelector('main')
        window.clearedAt=0
        const observer=new MutationObserver(()=>{
          if (!main.textContent.includes(marker)) {
            window.clearedAt=Date.now()
            observer.disconnect()
          }
        })
        observer.observe(main,{subtree:true,childList:true})
      },markers.A)
      return async()=> {
        await p.waitForFunction(()=>window.clearedAt>0)
        return p.evaluate(()=>window.clearedAt)
      }
    }
    async function holdView(p,all=false) {
      // Pause a real HTTPS response after Core has authorized and sent it.
      const cdp = await p.context().newCDPSession(p)
      const paused = Promise.withResolvers()
      let held
      cdp.on('Fetch.requestPaused',async event=>{
        if (!held && event.responseStatusCode===200) {
          held = event.requestId
          paused.resolve()
        } else if (!all) await cdp.send('Fetch.continueRequest',{requestId:event.requestId}).catch(()=>{})
      })
      await cdp.send('Fetch.enable',{patterns:[{urlPattern:'*/personal/v1/view',requestStage:'Response'}]})
      await Promise.race([paused.promise,wait(5500,undefined,{ref:false}).then(()=>check(false))])
      return async()=>{await cdp.send('Fetch.disable');await cdp.detach();await wait(150)}
    }
    stage='H01'
    const owner=await newPage(),reviewer=await newPage(),guest=await newPage(),none=await newPage()
    for (const [p,user,keys] of [[owner,'owner',['A','B','C']],[reviewer,'reviewer',['A']],
        [guest,'guest',['B']],[none,'none',[]]]) {
      await visit(p,user==='reviewer'?links.A:null)
      await visible(p,'Sign in')
      await surface(p,[])
      if (p===reviewer) await login(p,user,true)
      await login(p,user)
      await visible(p,keys.length ? markers[keys[0]] : 'You have no active assignments.')
      await surface(p,keys,user)
      await view(p,user,keys)
    }
    check(!await guest.getByText(criterion).count())
    await owner.getByText(markers.A).click()
    await visible(owner,criterion)
    check(!await owner.locator('form').count())
    await owner.locator('.back').click()
    await visible(owner,markers.C)
    pass(stage)
    stage='H02'
    const reference=await denied(guest,links.A)
    check(reference===await denied(reviewer,links.B))
    await api(guest,'respond',write(links.A,1,'acknowledge'),404,'unavailable')
    await api(reviewer,'respond',write(links.B),404,'unavailable')
    check((await view(owner,'owner',['A','B','C'])).every(row=>!row.response))
    await counts(0,0)
    pass(stage)
    stage='H03'
    for (const p of [reviewer,guest]) for (const locator of [links.C,links.D,missing]) {
      check(reference===await denied(p,locator))
    }
    await command('offline','D')
    check(reference===await denied(reviewer,links.D))
    await view(guest,'guest',['B'])
    await command('online','D')
    await counts(0,0)
    pass(stage)

    stage='H04'
    await visit(reviewer,links.A)
    await visit(guest,links.B)
    await reviewer.locator('textarea').fill(feedback)
    await api(guest,'respond',write(links.B),403,'refused')
    await api(reviewer,'respond',write(links.A,1,'acknowledge'),403,'refused')
    await api(owner,'respond',write(links.A),403,'refused')
    await press(reviewer,'Send feedback')
    await visible(reviewer,'Feedback recorded')
    await guest.getByRole('button',{name:'Acknowledge receipt'}).press('Space')
    await visible(guest,'Receipt acknowledged')
    await api(reviewer,'respond',write(links.A),409,'duplicate')
    await api(guest,'respond',write(links.B,1,'acknowledge'),409,'duplicate')
    const [a,b,c] = await view(owner,'owner',['A','B','C'])
    check(a.response.text===feedback && b.response.action==='acknowledge' && !c.response)
    await owner.getByText(markers.B).click()
    await visible(owner,'Receipt acknowledged')
    await surface(owner,['B'],'owner-receipt')
    await command('revise','A')
    await api(reviewer,'respond',write(links.A),409,'stale')
    await reviewer.locator('textarea').waitFor()
    check(!(await view(reviewer,'reviewer',['A']))[0].response)
    await counts(1,1)
    pass(stage)

    stage='H05'
    const other=await newPage(reviewer.context())
    await visit(other)
    await visible(other,markers.A)
    const releaseRead=await holdView(reviewer)
    await press(reviewer,'Sign out')
    await visible(reviewer,'You’re signed out.')
    await visible(other,'Sign in')
    await api(other,'view',{},401,'signed-out')
    await surface(reviewer,[])
    await reviewer.evaluate(marker=>{
      window.oldContent=false
      new MutationObserver(records=>{
        for (const record of records) for (const node of record.addedNodes)
          if (node.textContent.includes(marker)) window.oldContent=true
      }).observe(document.body,{subtree:true,childList:true})
    },markers.A)
    await login(reviewer,'guest')
    await visible(reviewer,markers.B)
    await releaseRead()
    await surface(reviewer,['B'])
    await surface(other,[])
    await visible(other,'Sign in')
    await visit(reviewer,links.A)
    await visible(reviewer,'Assignment unavailable')
    await reviewer.goBack()
    await reviewer.waitForFunction(()=>document.querySelector('#signin,.gate,.detail'))
    check(await reviewer.evaluate(marker=>!window.oldContent && !document.body.textContent.includes(marker),markers.A))
    await surface(reviewer,[])
    await reviewer.reload()
    await visible(reviewer,markers.B)
    await surface(reviewer,['B'])
    await other.close()
    await press(reviewer,'Sign out')
    await visible(reviewer,'You’re signed out.')
    await login(reviewer,'reviewer')
    await visible(reviewer,markers.A)
    pass(stage)

    stage='H06'
    await visit(reviewer,links.A)
    await visible(reviewer,markers.A)
    const releaseRevoked=await holdView(reviewer)
    const old=links.A
    const revokedClear=await measureClear(reviewer)
    const removedAt=Date.now()
    await command('remove','A')
    await api(reviewer,'view',{locator:old},404,'unavailable')
    await api(reviewer,'respond',write(old,2),404,'unavailable')
    await visible(reviewer,'Assignment unavailable')
    report.removalMs=await revokedClear()-removedAt
    check(report.removalMs<=4500)
    await releaseRevoked()
    await surface(reviewer,[],'unavailable')
    const grant = (role,seconds=120)=>command('grant','A',{user:'reviewer',role,seconds})
    await grant('guest')
    check(links.A!==old)
    await denied(reviewer,old)
    await visit(reviewer,links.A)
    await visible(reviewer,'Acknowledge receipt')
    check(!await reviewer.getByText(criterion).count())
    await view(reviewer,'guest',['A'])
    await grant('reviewer')
    await visit(reviewer,links.A)
    await visible(reviewer,markers.A)
    const hungClear=await measureClear(reviewer)
    const frozenAt=Date.now()
    const releaseHung=await holdView(reviewer,true)
    await visible(reviewer,'Connection lost')
    report.hungMs=await hungClear()-frozenAt
    check(report.hungMs<=4500)
    await releaseHung()
    await surface(reviewer,[])
    await press(reviewer,'Check again')
    await visible(reviewer,markers.A)
    pass(stage)

    stage='H07'
    await press(reviewer,'Sign out')
    await visible(reviewer,'You’re signed out.')
    await command('session',undefined,{seconds:3})
    await login(reviewer,'reviewer')
    await visible(reviewer,markers.A)
    await command('session',undefined,{seconds:1800})
    const expiredClear=await measureClear(reviewer)
    const expiresAt=await reviewer.evaluate(async()=>{
      const result=await fetch('/personal/v1/session',{method:'POST',credentials:'same-origin',
        headers:{'Content-Type':'application/json'},cache:'no-store',body:'{}'})
      return (await result.json()).expires
    })
    await visible(reviewer,'Sign in')
    report.sessionClearOffsetMs=await expiredClear()-expiresAt
    check(Math.abs(report.sessionClearOffsetMs)<150)
    await surface(reviewer,[])
    await api(reviewer,'view',{},401,'signed-out')
    await login(reviewer,'reviewer')
    await visible(reviewer,markers.A)
    await grant('reviewer',4)
    await visit(reviewer,links.A)
    await visible(reviewer,markers.A)
    const [short]=await view(reviewer,'reviewer',['A'])
    const grantClear=await measureClear(reviewer)
    await visible(reviewer,'Assignment unavailable')
    report.grantClearOffsetMs=await grantClear()-short.expires
    check(Math.abs(report.grantClearOffsetMs)<150)
    await surface(reviewer,[])
    await api(reviewer,'view',{locator:links.A},404,'unavailable')
    await api(reviewer,'respond',write(links.A,short.version),404,'unavailable')
    await press(reviewer,'Sign out')
    await visible(reviewer,'You’re signed out.')
    await login(reviewer,'reviewer')
    await visible(reviewer,'You have no active assignments.')
    await denied(reviewer,links.A)
    pass(stage)

    stage='H08'
    await grant('reviewer')
    await visit(reviewer,links.A)
    await visible(reviewer,markers.A)
    await command('offline','A')
    await api(reviewer,'view',{locator:links.A},503,'disconnected')
    await visible(reviewer,'Connection lost')
    await surface(reviewer,[],'disconnected')
    await command('online','A')
    await press(reviewer,'Check again')
    await reviewer.locator('textarea').fill(feedback)
    let writes=0
    reviewer.on('request',r=>{if (r.url().endsWith('/respond')) ++writes})
    await reviewer.route('**/personal/v1/respond',async route=>{
      await command('offline','A')
      await route.continue()
    },{times:1})
    const failed=reviewer.waitForResponse(r=>r.url().endsWith('/respond'))
    await press(reviewer,'Send feedback')
    check((await failed).status()===503)
    await visible(reviewer,'Response unconfirmed')
    await surface(reviewer,[])
    await command('remove','A')
    await command('online','A')
    await press(reviewer,'Check again')
    await visible(reviewer,'Assignment unavailable')
    await surface(reviewer,[])
    check(writes===1)
    await counts(1,1)
    await reviewer.route('**/personal/v1/logout',route=>route.abort('internetdisconnected'),{times:1})
    await press(reviewer,'Sign out')
    await visible(reviewer,'Sign-out unconfirmed')
    await surface(reviewer,[])
    await press(reviewer,'Retry sign-out')
    await visible(reviewer,'You’re signed out.')
    await guest.context().setOffline(true)
    await visible(guest,'Connection lost')
    await surface(guest,[])
    await guest.context().setOffline(false)
    await press(guest,'Check again')
    await visible(guest,markers.B)
    pass(stage)

    stage='H09'
    await api(guest,'view',{},404,'unavailable','/personal/v2/')
    await api(guest,'unknown',{},404,'unavailable')
    await api(guest,'view',{role:'owner'},400,'invalid')
    await visit(guest,'invalid')
    await visible(guest,'Assignment unavailable')
    await surface(guest,[])
    await view(none,'none',[])
    await surface(none,[])
    await counts(1,1)
    // Observe the browser's own read and binding without exposing their values in the report.
    const wire=none.waitForResponse(r=>r.url()===origin+base+'view')
    const response=await wire
    check(response.request().headers()['x-personal-binding'] &&
      response.request().headers()['content-type']==='application/json' &&
      response.request().postData()==='{}' && validReply('view',response.status(),await response.json()))
    check(!(await response.json()).assignments.length)
    report.workerEffects=0
    report.responseCounts={A:1,B:1,C:0,D:0}
    pass(stage)
  } finally {
    await browser?.close()
    try {
      const stop = await command('stop')
      report.cleanup=stop.removed===true
    } finally {
      service.stdin.end()
      const [exit]=await closed
      report.cleanup=report.cleanup && exit===0
      writeFileSync(join(dir,'checks.json'),JSON.stringify(report,null,2)+'\n')
      console.log(width,'lab removed',report.cleanup)
    }
    check(report.cleanup)
  }
}

try {
  for (const [width,height] of [[1440,900],[390,844]]) await run(width,height)
} catch (error) {
  // Playwright errors can contain submitted values or URLs. Only report source locations.
  console.error('FAIL',stage,error.name,error.stack.match(/browser\.mjs:\d+:\d+/g))
  process.exitCode=1
}
