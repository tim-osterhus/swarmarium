import {chromium} from 'playwright'
import {spawn} from 'node:child_process'
import {once} from 'node:events'
import {createInterface} from 'node:readline'
import {readFileSync,mkdirSync,writeFileSync} from 'node:fs'
import {join,resolve} from 'node:path'
import {release} from 'node:os'
import {setTimeout as wait} from 'node:timers/promises'
import {validReply} from '../public/app.js'

const [python,core,out,suite] = process.argv.slice(2)
const reviewing=suite==='reviewer'
const check = ok => { if (!ok) throw Error('Check failed') }
const axe = readFileSync('node_modules/axe-core/axe.min.js','utf8')
const heading = (p,name)=>p.getByRole('heading',{name,exact:true}).waitFor()
const button = (p,name)=>p.getByRole('button',{name,exact:true})
const api = '/owner/v1/'
const access = '/cdn-cgi/access/logout'
let stage = 'launch'

// Hold one genuine authorized response, leaving subsequent requests free to complete.
async function delayView(page) {
  const cdp = await page.context().newCDPSession(page)
  const held = Promise.withResolvers()
  let paused = false
  cdp.on('Fetch.requestPaused',event=>{
    if (!paused && event.responseStatusCode===200) {
      paused=true
      held.resolve()
    } else cdp.send('Fetch.continueRequest',{requestId:event.requestId}).catch(()=>{})
  })
  await cdp.send('Fetch.enable',{patterns:[{urlPattern:'*/owner/v1/view',requestStage:'Response'}]})
  await Promise.race([held.promise,wait(5500,undefined,{ref:false}).then(()=>check(false))])
  return async()=>{
    await cdp.send('Fetch.disable')
    await cdp.detach()
    await wait(150)
  }
}

async function run(width,height,touch) {
  const dir=join(out,String(width))
  mkdirSync(dir,{recursive:true})
  const report={width,height,touch,os:process.platform+' '+release(),cases:[],scans:[],cleanup:false}
  const child=spawn(resolve(python),['-B','-m','tests.owner_lab',resolve('public'),...(reviewing?['reviewer']:[])],
    {cwd:resolve(core),windowsHide:true,stdio:['pipe','pipe','ignore']})
  const closed=once(child,'close')
  const lines=createInterface({input:child.stdout})[Symbol.asyncIterator]()
  const read=async()=>JSON.parse((await lines.next()).value)
  async function command(op,fields={}) {
    child.stdin.write(JSON.stringify({op,...fields})+'\n')
    const result=await read()
    check(result.ok)
    return result
  }
  const mode=value=>command('mode',{value})
  let browser,started=false
  try {
    const {origin,spki,reviewer,other:unrelated}=await read()
    started=true
    const origins=reviewing?[origin,reviewer,unrelated]:[origin]
    check(origins.every(url=>/^https:\/\/owner-[0-9a-f]{20}\.localhost:\d+$/.test(url)) &&
      new Set(origins.map(url=>new URL(url).hostname)).size===origins.length && /^[a-zA-Z0-9+/]{43}=$/.test(spki))
    browser=await chromium.launch({args:['--ignore-certificate-errors-spki-list='+spki,
      '--host-resolver-rules='+origins.map(url=>'MAP '+new URL(url).hostname+' 127.0.0.1').join(', ')]})
    report.chromium=browser.version()
    if (reviewing) {
      const {exercise}=await import('./reviewer-browser.mjs')
      return await exercise({browser,origins,command,report,dir,delayView,heading,button,axe,
        stage:name=>{stage=name},check})
    }
    const context=await browser.newContext({viewport:{width,height},hasTouch:touch,
      isMobile:touch,serviceWorkers:'block'})
    let unexpected=false,starts=0,logouts=0,accessVisits=0
    const allowed=['/','/app.js','/style.css','/favicon.ico',access]
    await context.route('**/*',route=>{
      const req=route.request(), url=new URL(req.url())
      const op=url.pathname.slice(api.length)
      if (url.origin!==origin || url.search || req.headers().authorization) unexpected=true
      else if (url.pathname.startsWith(api) && ['session','view','start','logout'].includes(op)) {
        const h=req.headers()
        const protectedOp=op==='view'||op==='logout'
        const data=req.postData() || ''
        if (req.method()!=='POST'|| h['content-type']!=='application/json' ||
          !!h['x-personal-binding']!==protectedOp ||
          !(data==='{}' || (op==='view' && /^\{"locator":"[0-9a-f]{32}"\}$/.test(data)))) unexpected=true
        if (op==='start') starts++
        if (op==='logout') logouts++
      } else if (!allowed.includes(url.pathname) || req.method()!=='GET') unexpected=true
      if (url.pathname===access) {
        accessVisits++
        if (!req.isNavigationRequest()) unexpected=true
      }
      return unexpected ? route.abort() : route.continue()
    })
    const page=async()=>{
      const p=await context.newPage()
      p.setDefaultTimeout(6500)
      p.on('pageerror',()=>{unexpected=true})
      return p
    }
    const p=await page()
    const visit=(p,id)=>p.goto(origin+'/' + (id?'#'+id:''))
    const act=async control=>touch ? control.tap() : control.press('Enter')
    const click=name=>act(button(p,name))
    const pass=()=>{
      check(!unexpected)
      report.cases.push(stage)
      console.log(width,stage,'PASS')
    }
    const clean=async (p,privateText)=>{
      check(p.url()===origin+'/')
      check(await p.evaluate(secret=>
        !localStorage.length && !sessionStorage.length && history.state===null && !document.cookie &&
        !document.querySelector('input,form,iframe,select,[data-locator]') &&
        document.documentElement.scrollWidth<=innerWidth &&
        (!secret || !document.documentElement.outerHTML.includes(secret)),privateText))
      if (privateText) check(!(await p.locator('body').ariaSnapshot()).includes(privateText))
    }
    const capture=async name=>{
      await clean(p)
      const issues=await p.evaluate(async source=>{
        (0,eval)(source)
        const scan=await window.axe.run(document,{runOnly:{type:'tag',
          values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})
        return scan.violations.map(v=>v.id)
      },axe)
      if (issues.length) console.log('axe',issues.join(','))
      check(!issues.length)
      await p.screenshot({path:join(dir,name+'.png'),fullPage:true})
      report.scans.push(name)
    }
    const response=op=>p.waitForResponse(r=>r.url()===origin+api+op)
    const verify=async (pending,op,status,target)=>{
      const r=await pending, data=await r.json()
      check(r.status()===status && validReply(op,status,data,target))
      check(/\bno-store\b/i.test(r.headers()['cache-control']))
      return data
    }
    const open=async()=>{
      const previous=starts, connected=response('start')
      await click('Open workspace')
      await verify(connected,'start',200)
      check(starts===previous+1)
      const cookies=await context.cookies()
      check(cookies.length===1 && cookies.every(c=>c.secure && c.httpOnly && c.sameSite==='Strict'))
    }
    stage='O01 bootstrap'
    const initial=response('session')
    await visit(p)
    await verify(initial,'session',401)
    await heading(p,'Your private workspace')
    await capture('entry')
    if (!touch) {
      await p.keyboard.press('Tab')
      check(await button(p,'Open workspace').evaluate(b=>document.activeElement===b &&
        getComputedStyle(b).outlineStyle==='solid'))
    }
    await p.reload()
    await heading(p,'Your private workspace')
    check(starts===0 && (await command('inspect')).sessions===0)
    pass()

    stage='O02 explicit start and empty workspace'
    const empty=response('view')
    await open()
    await heading(p,'No assignments yet')
    check(!(await verify(empty,'view',200)).assignments.length)
    await capture('empty')
    check((await command('inspect')).sessions===1)
    pass()

    stage='O03 list, detail, forwarded and missing links'
    const {locator}=await command('add')
    await heading(p,'Your assignments')
    const list=await verify(response('view'),'view',200)
    check(list.assignments.length===1 && list.assignments[0].locator===locator)
    const {brief,criterion}=list.assignments[0]
    await capture('list')
    const onFocus=response('session')
    await p.evaluate(()=>window.dispatchEvent(new Event('focus')))
    await verify(onFocus,'session',200)
    await heading(p,'Your assignments')
    await act(p.locator('.row'))
    await heading(p,'Review question')
    await p.getByText(criterion,{exact:true}).waitFor()
    await click('All assignments')
    await heading(p,'Your assignments')
    const direct=response('view')
    await visit(p,locator)
    await heading(p,'Review question')
    await verify(direct,'view',200,locator)
    await clean(p,locator)
    await capture('detail')
    await visit(p,'0'.repeat(32))
    await heading(p,'Assignment unavailable')
    await clean(p,brief)
    await visit(p,'invalid')
    await heading(p,'Assignment unavailable')
    await clean(p,brief)
    check(starts===1)
    pass()

    stage='O04 two tabs, stale read and explicit Access exit'
    await visit(p,locator)
    await heading(p,'Review question')
    const other=await page()
    await visit(other)
    await heading(other,'Your assignments')
    const releaseRead=await delayView(p)
    const signed=response('logout')
    await click('Sign out')
    await verify(signed,'logout',200)
    await heading(p,'Signed out of this workspace')
    await heading(other,'Session changed')
    await releaseRead()
    await clean(other,brief)
    await clean(p,brief)
    check((await command('inspect')).sessions===0 && !accessVisits && logouts===1)
    await capture('signed-out')
    const link=p.getByRole('link')
    check(await link.getAttribute('href')===access)
    await act(link)
    await p.waitForURL(origin+access)
    check(accessVisits===1 && (await command('inspect')).access_logout===1)
    await p.goBack()
    await p.getByRole('heading',{name:/^(Signed out of this workspace|Your private workspace)$/}).waitFor()
    await clean(p,brief)
    check(starts===1 && (await command('inspect')).sessions===0)
    await p.reload()
    await heading(p,'Your private workspace')
    await clean(p,brief)
    await other.close()
    check(starts===1 && (await command('inspect')).sessions===0)
    pass()

    stage='O05 lost logout and session recovery'
    await open()
    await heading(p,'Your assignments')
    let dropped=0
    await p.route('**/owner/v1/logout',r=>{dropped++;return r.abort('internetdisconnected')},{times:1})
    await click('Sign out')
    await heading(p,'Sign-out unconfirmed')
    await clean(p,brief)
    check(!await p.getByRole('link').count() && dropped===1)
    await click('Check session')
    await heading(p,'Your assignments')
    check(starts===2 && logouts===1 && (await command('inspect')).sessions===1)
    pass()

    stage='O06 offline, restart and local expiry'
    await context.setOffline(true)
    await heading(p,'Connection lost')
    await clean(p,brief)
    await context.setOffline(false)
    await command('restart')
    await click('Check session')
    await heading(p,'Your assignments')
    await command('expire')
    await heading(p,'Your private workspace')
    await clean(p,brief)
    check(starts===2 && (await command('inspect')).sessions===0)
    pass()

    stage='O07 edge denials and outage'
    await open()
    await heading(p,'Your assignments')
    for (const value of ['missing','expired','wrong-subject','wrong-email','outage']) {
      await mode(value)
      const refused=await p.waitForResponse(r=>r.url()===origin+api+'view' && r.status()!==200)
      await verify(refused,'view',value==='outage'?503:403)
      await p.locator('.row').waitFor({state:'detached'})
      await clean(p,brief)
      check(!await button(p,'Open workspace').count())
      const probe=await page()
      const denied=await visit(probe)
      check([403,503].includes(denied.status()))
      check(!(await probe.content()).includes(brief) && !await probe.locator('#account').count())
      await probe.close()
      await mode('valid')
      await click('Check session')
      await heading(p,'Your assignments')
    }
    check(starts===3)
    pass()

    stage='O08 deletion with an older authorized read in flight'
    await visit(p,locator)
    await heading(p,'Review question')
    const releaseOld=await delayView(p)
    await command('remove',{locator})
    await heading(p,'Assignment unavailable')
    await releaseOld()
    await clean(p,brief)
    await capture('unavailable')
    await click('All assignments')
    await heading(p,'No assignments yet')
    check((await command('inspect')).assignments===0)
    pass()

    stage='O09 disabled identity and explicit return'
    await command('disable')
    await heading(p,'Access unavailable')
    const disabled=await page()
    check((await visit(disabled)).status()===403)
    check(!await disabled.locator('#account').count())
    await disabled.close()
    await clean(p,brief)
    check((await command('inspect')).sessions===0)
    await command('enable')
    await click('Check session')
    await heading(p,'Your private workspace')
    check(starts===3)
    await open()
    await heading(p,'No assignments yet')
    await click('Sign out')
    await heading(p,'Signed out of this workspace')
    const final=await command('inspect')
    check(!final.sessions && !final.assignments && final.access_logout===1 && starts===4 && logouts===2)
    report.final={sessions:final.sessions,assignments:final.assignments,accessVisits,starts}
    pass()
  } finally {
    await browser?.close()
    try {
      if (started) report.cleanup=(await command('stop')).removed===true
    } finally {
      child.stdin.end()
      const [exit]=await closed
      report.cleanup=report.cleanup && exit===0
      writeFileSync(join(dir,'checks.json'),JSON.stringify(report,null,2)+'\n')
      console.log(width,'lab removed',report.cleanup)
    }
    check(report.cleanup)
  }
}

try {
  for (const args of [[1440,900,false],[390,844,true]]) await run(...args)
} catch (error) {
  // Preserve only a stage and source locations. Browser errors may include private values.
  console.error('FAIL',stage,error.name,error.stack.match(/(?:reviewer-)?browser\.mjs:\d+:\d+/g))
  process.exitCode=1
}
