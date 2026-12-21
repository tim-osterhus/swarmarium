import {join} from 'node:path'
import {validReply} from '../public/app.js'

const brief='Return Home after reopening the fictional basket.'
const feedback='Home retained the selection. <em>Plain text</em> 🌊'
const draft='Unsubmitted draft'
const api='/owner/v1/'

// Suppress delivery only after the real server returned success. No synthetic API replies.
async function loseAcknowledgement(page,check) {
  const cdp=await page.context().newCDPSession(page)
  const result=Promise.withResolvers()
  cdp.once('Fetch.requestPaused',event=>{
    result.resolve(event.responseStatusCode)
    cdp.send('Fetch.failRequest',{requestId:event.requestId,errorReason:'ConnectionClosed'})
  })
  await cdp.send('Fetch.enable',{patterns:[{urlPattern:'*/owner/v1/respond',requestStage:'Response'}]})
  return async()=>{
    check(await result.promise===200)
    await cdp.detach()
  }
}

export async function exercise({browser,origins,command,report,dir,delayView,heading,button,axe,stage,check}) {
  const {width,height,touch}=report
  const [home,review,unmapped]=origins
  let name,unexpected=false,starts=0,sends=0
  function begin(test) { name=test; stage(name) }
  function pass() {
    check(!unexpected)
    report.cases.push(name)
    console.log(width,name,'PASS')
  }
  async function contextFor(origin) {
    const context=await browser.newContext({viewport:{width,height},isMobile:touch,hasTouch:touch,
      serviceWorkers:'block'})
    context.setDefaultTimeout(7000)
    context.on('page',page=>page.on('pageerror',()=>{unexpected=true}))
    await context.route('**/*',route=>{
      const req=route.request(),url=new URL(req.url())
      if (url.origin!==origin || url.search || req.headers().authorization) unexpected=true
      else if (['/','/style.css','/app.js','/favicon.ico','/cdn-cgi/access/logout'].includes(url.pathname)) {
        if (req.method()!=='GET') unexpected=true
      } else if (/^\/owner\/v1\/(start|session|view|respond|logout)$/.test(url.pathname)) {
        const op=url.pathname.slice(api.length)
        if (req.method()!=='POST'||req.headers()['content-type']!=='application/json') unexpected=true
        if (op==='start' && origin===review) starts++
        if (op==='respond' && origin===review) sends++
      } else unexpected=true
      return unexpected ? route.abort() : route.continue()
    })
    return context
  }
  const owner=await (await contextFor(home)).newPage()
  const reviewers=await contextFor(review)
  const p=await reviewers.newPage()
  const unrelated=await (await contextFor(unmapped)).newPage()
  const act=control=>touch ? control.tap() : control.press('Enter')
  const click=(page,label)=>act(button(page,label))
  const visit=(page,origin,id)=>page.goto(origin+'/' + (id?'#'+id:''))
  const visible=(page,value)=>page.getByText(value,{exact:true}).first().waitFor()
  const field=p.getByLabel('Your feedback',{exact:true})
  const send=button(p,'Send feedback')
  const inspect=()=>command('inspect')
  const {a,b,c}=await command('seed')
  const stageGrant=(seconds=180)=>command('stage',{locator:a,seconds})
  const forbidden=[a,b,c,'Sibling blue lantern','Unrelated winter orchard']
  const payload=(grant,text=feedback)=>({locator:grant.locator,version:grant.version,action:'feedback',text})
  async function denied(page,origin) {
    const reply=await visit(page,origin)
    check(reply.status()===403 && !await page.locator('#account').count() && !(await page.content()).includes(brief))
  }
  async function open(page,origin,display,id) {
    await visit(page,origin,id)
    await heading(page,'Your private workspace')
    check(!await page.getByText('Owner access').count())
    const response=page.waitForResponse(r=>r.url()===origin+api+'start')
    await click(page,'Open workspace')
    const r=await response,body=await r.json()
    check(r.status()===200 && validReply('start',200,body) && body.display===display)
  }
  // Make independent requests within the browser session. Bindings stay in memory.
  async function call(page,op,data,status,state) {
    const reply=await page.evaluate(async ({op,data})=>{
      async function post(operation,payload,binding) {
        const headers={'Content-Type':'application/json'}
        if (binding) headers['X-Personal-Binding']=binding
        const r=await fetch('/owner/v1/'+operation,{method:'POST',mode:'same-origin',credentials:'same-origin',
          cache:'no-store',redirect:'error',headers,body:JSON.stringify(payload)})
        return {status:r.status,body:await r.json(),cache:r.headers.get('cache-control')}
      }
      const session=await post('session',{})
      return post(op,data,session.body.binding)
    },{op,data})
    check(reply.status===status && reply.body.state===state && /\bno-store\b/.test(reply.cache))
    check(validReply(op,status,reply.body,data.locator,page===owner?'Owner':'Reviewer'))
    if (page!==owner) for (const marker of forbidden) check(!JSON.stringify(reply.body).includes(marker))
    return reply.body.assignments?.[0]
  }
  const ownerRow=()=>call(owner,'view',{locator:a},200,'ready')
  async function surface(page,cleared=false) {
    const result=await page.evaluate(()=>({
      dom:document.documentElement.outerHTML,values:[...document.querySelectorAll('textarea')].map(t=>t.value),
      clean:!document.cookie && !localStorage.length && !sessionStorage.length && history.state===null &&
        !document.querySelector('input,form,iframe,select,[data-locator],.row') &&
        document.documentElement.scrollWidth<=innerWidth && location.href===location.origin+'/'
    }))
    const content=JSON.stringify(result)+await page.locator('body').ariaSnapshot()
    check(result.clean && !await button(page,'All assignments').count())
    for (const marker of forbidden) check(!content.includes(marker))
    if (cleared) {
      check(!result.values.length)
      for (const marker of [brief,draft,feedback]) check(!content.includes(marker))
    }
  }
  async function capture(page,file) {
    const issues=await page.evaluate(async source=>{
      (0,eval)(source)
      const scan=await window.axe.run(document,{runOnly:{type:'tag',
        values:['wcag2a','wcag2aa','wcag21a','wcag21aa','wcag22aa']}})
      return scan.violations.map(v=>v.id)
    },axe)
    if (issues.length) console.log('axe',issues.join(','))
    check(!issues.length)
    await page.screenshot({path:join(dir,file+'.png'),fullPage:true,
      mask:[page.locator('.detail h2:last-of-type + p').filter({hasText:feedback})],maskColor:'#24414a'})
    report.scans.push(file)
  }

  begin('R01 default off, staged off and unverified identity')
  await denied(p,review)
  await denied(unrelated,unmapped)
  await open(owner,home,'Owner')
  await heading(owner,'Your assignments')
  check(await owner.locator('.row').count()===3)
  const first=await stageGrant()
  check(!forbidden.includes(first.locator) && !(await inspect()).reviewing)
  await denied(p,review)
  await command('allow')
  await denied(unrelated,unmapped)
  pass()

  begin('R02 one assignment at root and direct link')
  await open(p,review,'Reviewer')
  await visible(p,brief)
  await field.waitFor()
  await surface(p)
  for (const view of [{},{locator:first.locator}]) {
    const row=await call(p,'view',view,200,'ready')
    check(row.locator===first.locator && row.brief===brief && row.version===first.version &&
      row.expires===first.expires && row.response===null)
  }
  await visit(p,review,first.locator)
  await field.waitFor()
  await surface(p)
  await capture(p,'review')
  pass()

  begin('R03 cross-scope denials, stale version and bad action')
  for (const locator of [a,b,c,'0'.repeat(32)]) {
    await visit(p,review,locator)
    await heading(p,'Assignment unavailable')
    await surface(p,true)
    await call(p,'view',{locator},404,'unavailable')
    await call(p,'respond',{...payload(first),locator},404,'unavailable')
  }
  await capture(p,'unavailable')
  await call(owner,'view',{locator:first.locator},404,'unavailable')
  await call(owner,'respond',{...payload(first),locator:a},403,'refused')
  await call(p,'respond',{...payload(first),version:first.version+1},409,'stale')
  await call(p,'respond',{...payload(first),action:'approve'},403,'refused')
  await call(p,'respond',payload(first,' '),400,'invalid')
  await call(p,'respond',payload(first,'x'.repeat(501)),400,'invalid')
  check((await inspect()).replies===0)
  pass()

  begin('R04 draft lifetime and explicit one-time feedback')
  await visit(p,review,first.locator)
  await field.fill(' ')
  check(await send.isDisabled())
  await field.fill('🌊'.repeat(501))
  check(await send.isDisabled())
  await field.fill('🌊'.repeat(500))
  check(await send.isEnabled())
  await field.fill(draft)
  await p.waitForResponse(r=>r.url()===review+api+'view')
  check(await field.inputValue()===draft)
  await reviewers.setOffline(true)
  await heading(p,'Connection lost')
  await surface(p,true)
  await reviewers.setOffline(false)
  await click(p,'Check session')
  check(await field.inputValue()==='')
  const other=await reviewers.newPage()
  await visit(other,review)
  await other.locator('textarea').waitFor()
  await field.fill(feedback)
  const before=sends
  const posted=p.waitForResponse(r=>r.url()===review+api+'respond')
  await act(send)
  const reply=await posted
  check(reply.status()===200 && validReply('respond',200,await reply.json(),first.locator,'Reviewer'))
  await heading(p,'Feedback recorded')
  await heading(other,'Feedback recorded')
  await visible(p,feedback)
  check(!await p.locator('em,textarea').count() && sends===before+1)
  await call(other,'respond',payload(first),409,'duplicate')
  await other.close()
  check((await inspect()).replies===1 && (await ownerRow()).response.text===feedback)
  await capture(p,'recorded')
  await visit(owner,home,a)
  await heading(owner,'Reviewer feedback')
  await visible(owner,feedback)
  check(!await owner.locator('em,textarea').count())
  await capture(owner,'owner-readback')
  pass()

  begin('R05 suspension, restart, withdrawal and retained owner readback')
  await command('suspend')
  await heading(p,'Access unavailable')
  await surface(p,true)
  check(!(await inspect()).reviewer_sessions)
  await command('allow')
  await open(p,review,'Reviewer')
  await heading(p,'Feedback recorded')
  check((await call(p,'view',{},200,'ready')).expires===first.expires)
  await command('restart')
  await p.reload()
  await heading(p,'Feedback recorded')
  await command('revoke')
  await heading(p,'Access unavailable')
  await surface(p,true)
  check((await ownerRow()).response.text===feedback)
  await denied(p,review)
  pass()

  begin('R06 re-stage and lost acknowledgement after commit')
  const next=await stageGrant()
  check(next.locator!==first.locator && next.version>first.version)
  await command('allow')
  await open(p,review,'Reviewer')
  await field.waitFor()
  check(!await p.getByText(feedback).count() && !(await ownerRow()).response)
  await call(p,'view',{locator:first.locator},404,'unavailable')
  await call(p,'respond',payload(first),404,'unavailable')
  const lost=await loseAcknowledgement(p,check)
  const count=sends
  await field.fill('Second synthetic response')
  await act(send)
  await heading(p,'Feedback recorded')
  await lost()
  check(sends===count+1 && (await inspect()).replies===1 &&
    (await ownerRow()).response.text==='Second synthetic response')
  await command('revoke')
  await heading(p,'Access unavailable')
  pass()

  begin('R07 active draft, delayed read and revocation')
  const current=await stageGrant()
  await command('allow')
  await open(p,review,'Reviewer',current.locator)
  await field.fill(draft)
  const peer=await reviewers.newPage()
  await visit(peer,review)
  await peer.locator('textarea').fill(draft)
  const release=await delayView(p)
  const time=Date.now()
  await command('revoke')
  await Promise.all([p,peer].map(page=>page.getByRole('heading',
    {name:/^(Access unavailable|Session changed)$/}).waitFor()))
  report.withdrawalMs=Date.now()-time
  check(report.withdrawalMs<=4500)
  await release()
  await surface(peer,true)
  await peer.close()
  await surface(p,true)
  await call(p,'view',{locator:current.locator},403,'refused')
  await call(p,'respond',payload(current),403,'refused')
  check(!(await inspect()).replies)
  await capture(p,'withdrawn')
  pass()

  begin('R08 deadline, retained feedback and fresh session')
  const expiring=await stageGrant(4)
  await command('allow')
  await open(p,review,'Reviewer')
  await field.fill(draft)
  await heading(p,'Access unavailable')
  await surface(p,true)
  await call(p,'respond',payload(expiring),403,'refused')
  check(!(await inspect()).replies)
  await command('revoke')
  await stageGrant(5)
  await command('allow')
  await open(p,review,'Reviewer')
  await field.fill('Retain until assignment removal')
  await act(send)
  await heading(p,'Feedback recorded')
  await heading(p,'Access unavailable')
  await surface(p,true)
  await denied(p,review)
  check((await ownerRow()).response.text==='Retain until assignment removal')
  await command('revoke')
  pass()

  begin('R09 logout, explicit return and teardown')
  await stageGrant()
  await command('allow')
  await open(p,review,'Reviewer')
  await field.fill(draft)
  await visit(p,review,'0'.repeat(32))
  await heading(p,'Assignment unavailable')
  await surface(p,true)
  await p.reload()
  check(await field.inputValue()==='')
  await field.fill(draft)
  const startsBefore=starts
  await click(p,'Sign out')
  await heading(p,'Signed out of this workspace')
  await surface(p,true)
  check(!(await inspect()).reviewer_sessions)
  await act(p.getByRole('link'))
  await p.waitForURL(review+'/cdn-cgi/access/logout')
  await p.goBack()
  await p.reload()
  await heading(p,'Your private workspace')
  check(starts===startsBefore)
  await surface(p,true)
  await command('revoke')
  for (const locator of [a,b,c]) await command('remove',{locator})
  await click(owner,'Sign out')
  await heading(owner,'Signed out of this workspace')
  const final=await inspect()
  check(!final.sessions && !final.reviewer_sessions && !final.assignments &&
    !final.reviewing && !final.replies && final.access_logout===1)
  report.final={sessions:final.sessions,assignments:final.assignments,replies:final.replies,
    reviewing:final.reviewing,accessVisits:final.access_logout}
  pass()
}
