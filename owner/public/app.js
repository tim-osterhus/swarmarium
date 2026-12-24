const locator = value => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value)
const text = value => typeof value === 'string' && value.trim().length > 0
const exact = (value, fields) => value !== null && typeof value === 'object' &&
  !Array.isArray(value) && Object.keys(value).length === fields.length &&
  fields.every(field => Object.hasOwn(value, field))

export const validFeedback = value => text(value) && !/[\uD800-\uDFFF]/u.test(value)

const duplicateFeedback = 'Different feedback was already recorded. The first response was kept.'

function reviewerResponse(entry) {
  return exact(entry,['reviewer','version','text']) && text(entry.reviewer) &&
    Number.isSafeInteger(entry.version) && entry.version > 0 && (entry.text === null || validFeedback(entry.text))
}

function registeredDevice(entry) {
  return exact(entry,['name','platform','state']) && text(entry.name) &&
    ['macos','windows'].includes(entry.platform) && ['available','paused'].includes(entry.state)
}

function assignment(row, display) {
  const several = display === 'Owner' && row !== null && typeof row === 'object' && Object.hasOwn(row,'responses')
  if (several && !(Array.isArray(row.responses) && row.responses.length > 1 && row.responses.every(reviewerResponse))) return false
  // Only a setup-only reviewer sees registered computers, and only their own.
  const setup = display === 'Reviewer' && row !== null && typeof row === 'object' &&
    Array.isArray(row.actions) && row.actions[0] === 'setup' && Object.hasOwn(row,'devices')
  if (setup && !(Array.isArray(row.devices) && row.devices.every(registeredDevice))) return false
  if (!exact(row, ['locator','project','brief','criterion','version','role','actions','response','expires',
    ...(several ? ['responses'] : []),...(setup ? ['devices'] : [])]) ||
      !locator(row.locator) || !text(row.project) || !text(row.brief) || !text(row.criterion) ||
      !Number.isSafeInteger(row.version) || row.version < 1 || !Array.isArray(row.actions)) return false
  const {role,expires,response,actions} = row
  if (response !== null && !(exact(response,['action','text']) &&
      response.action === 'feedback' && validFeedback(response.text))) return false
  if (display === 'Owner') return role === 'owner' && expires === null && actions.length === 0
  return display === 'Reviewer' && role === 'reviewer' && Number.isSafeInteger(expires) && expires > 0 &&
    (response ? actions.length === 0 : actions.length === 1 && ['feedback','setup'].includes(actions[0]))
}

function kitInfo(info, target) {
  return exact(info,['filename','bytes','sha256','download']) &&
    info.filename === 'swarmarium-' + target + '.zip' &&
    info.download === '/owner/v1/qa-kit-' + target &&
    Number.isSafeInteger(info.bytes) && info.bytes > 0 &&
    typeof info.sha256 === 'string' && /^[a-f0-9]{64}$/.test(info.sha256)
}

export function desktopTarget(device) {
  const ua = device.userAgent || ''
  if (device.userAgentData?.mobile || /Mobile|Android|iPhone|iPad|iPod|Windows Phone/i.test(ua)) return null
  if (/Macintosh/i.test(ua) && !device.maxTouchPoints) return 'macos'
  if (/Windows NT/i.test(ua) && !/ARM64|aarch64|Win32; x86/i.test(ua)) return 'windows'
  return null
}

export function validReply(op, status, body, target = null, display = 'Owner') {
  if (status !== 200) {
    if (op === 'qa-setup' && status === 404) return exact(body,['state']) && body.state === 'unavailable'
    if (op === 'respond' && exact(body,['state'])) {
      if (status === 413) return body.state === 'too-large'
      if (status === 400) return body.state === 'invalid'
      if (status === 409) return ['stale','duplicate'].includes(body.state)
      if (status === 404) return body.state === 'unavailable'
    }
    const expected = {401:'signed-out',403:'refused',503:'disconnected',404:'unavailable'}[status]
    return !!expected && (status !== 404 || (op === 'view' && locator(target))) &&
      exact(body,['state']) && body.state === expected
  }
  if (op === 'start' || op === 'session') {
    return exact(body,['state','display','binding','expires']) && body.state === 'connected' &&
      ['Owner','Reviewer'].includes(body.display) && typeof body.binding === 'string' && /^[0-9a-f]{64}$/.test(body.binding) &&
      Number.isSafeInteger(body.expires) && body.expires > 0
  }
  if (op === 'qa-setup') {
    return display === 'Reviewer' && exact(body,['macos','windows']) &&
      kitInfo(body.macos,'macos') && kitInfo(body.windows,'windows')
  }
  if (op === 'respond') return display === 'Reviewer' && exact(body,['state']) && body.state === 'recorded'
  if (op === 'logout') return exact(body,['state']) && body.state === 'signed-out'
  if (op !== 'view' || !exact(body,['state','assignments']) || body.state !== 'ready') return false
  const rows = body.assignments
  return Array.isArray(rows) && (display === 'Owner' || (display === 'Reviewer' && rows.length === 1)) &&
    rows.every(row => assignment(row,display)) &&
    new Set(rows.map(row => row.locator)).size === rows.length &&
    (target === null || (rows.length === 1 && rows[0].locator === target))
}

export async function request(op, session, target = null, reply = null) {
  const headers = {'Content-Type':'application/json'}
  if (['view','logout','respond','qa-setup'].includes(op)) headers['X-Personal-Binding'] = session.binding
  try {
    const response = await fetch('/owner/v1/' + op,{
      method:'POST', mode:'same-origin', credentials:'same-origin', cache:'no-store',
      redirect:'error', headers, signal:AbortSignal.timeout(4000),
      body:JSON.stringify(op === 'respond' ? reply : op === 'view' && target ? {locator:target} : {})
    })
    // Authentication failures and an absent kit carry no displayable data.
    if (op === 'qa-setup' && [401,403,404].includes(response.status)) return {status:response.status}
    if (op === 'respond' && response.status === 413) return {status:413,body:{state:'too-large'}}
    const body = await response.json()
    if (/^application\/json(?:;|$)/i.test(response.headers.get('content-type')) &&
        /\bno-store\b/i.test(response.headers.get('cache-control')) &&
        validReply(op,response.status,body,target,session?.display)) {
      const operator = op==='view' && target===null && session.display==='Owner' &&
        response.headers.get('X-Owner-Operator')==='1'
      return {status:response.status,body,operator,orders:operator?response.headers.get('X-Owner-Orders'):null}
    }
  } catch {
    // Network loss, a redirected challenge or an invalid reply leaves no usable projection.
  }
  return {status:0}
}

// Browser session only. Never follow redirects or pass a locator to the kit route.
export async function fetchKit(info, signal) {
  if (!['macos','windows'].some(target => kitInfo(info,target))) return {status:0}
  try {
    const response = await fetch(info.download,{
      method:'GET', mode:'same-origin', credentials:'same-origin', cache:'no-store',
      redirect:'error', signal:AbortSignal.any([signal,AbortSignal.timeout(30000)])
    })
    if ([401,403,404].includes(response.status)) return {status:response.status}
    if (response.status !== 200 || !/\bno-store\b/i.test(response.headers.get('cache-control')) ||
        !/^application\/zip(?:;|$)/i.test(response.headers.get('content-type')) ||
        !/^attachment(?:;|$)/i.test(response.headers.get('content-disposition'))) return {status:0}
    const content = await response.arrayBuffer()
    if (content.byteLength !== info.bytes) return {status:0}
    const digest = await crypto.subtle.digest('SHA-256',content)
    const hash = Array.from(new Uint8Array(digest),byte=>byte.toString(16).padStart(2,'0')).join('')
    if (hash === info.sha256) return {status:200,content}
  } catch {
    // An interrupted or unverified download must never be saved.
  }
  return {status:0}
}

function el(tag, value, className) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (value) node.textContent = value
  return node
}

function button(label, action, className) {
  const node = el('button',label,className)
  node.type = 'button'
  node.onclick = action
  return node
}

function panel(title, message, actions = [], label = '') {
  const section = el('section',null,label ? 'welcome panel' : 'message panel')
  const copy = label ? el('div',null,'copy') : section
  if (label) copy.append(el('div',label,'tag'))
  copy.append(el('h1',title))
  if (message) copy.append(el('p',message))
  if (actions.length) {
    const bar = el('div',null,'actions')
    bar.append(...actions)
    copy.append(bar)
  }
  if (label) section.append(copy, document.querySelector('#current').content.cloneNode(true))
  return section
}

function feedbackBox(row, send, message) {
  const box = el('div',null,'feedback')
  const label = el('label','Your feedback')
  label.htmlFor = 'feedback'
  const input = el('textarea')
  input.id = 'feedback'
  input.autocomplete = 'off'
  input.spellcheck = false
  input.rows = 4
  input.setAttribute('aria-describedby','guidance')
  const guidance = el('p','Send feedback once. Switching tabs clears your draft. Feedback cannot approve or run work. The owner can keep it after access ends.')
  guidance.id = 'guidance'
  const submit = button('Send feedback',()=>{
    if (validFeedback(input.value)) send(row,input.value)
  },'primary')
  submit.disabled = true
  input.oninput = ()=>{
    submit.disabled = !validFeedback(input.value)
  }
  const controls = el('div',null,'controls')
  controls.append(submit)
  if (message) {
    const warning = el('p',message,'warning')
    warning.id = 'feedback-warning'
    warning.setAttribute('role','alert')
    input.setAttribute('aria-describedby','feedback-warning guidance')
    box.append(warning)
  }
  box.append(label,guidance,input,controls)
  return box
}

function assignments(rows, direct, navigate, send, message) {
  if (!rows.length) return panel('No assignments yet',
    'Add your first assignment in the local administration tools. It will appear here automatically.',[],
    'Owner workspace')
  if (direct || rows[0].role === 'reviewer') {
    const [row] = rows
    const section = el('section',null,'detail panel')
    const top = el('div',null,'top')
    const reviewer = row.role === 'reviewer'
    const setupOnly = row.actions[0] === 'setup'
    top.append(reviewer ? el('span',setupOnly ? 'Device setup' : 'Your review','tag') : button('All assignments',()=>navigate(null)),
      el('span','Revision '+row.version,'revision'))
    section.append(top,el('h1',row.project),el('h2','Assignment'),el('p',row.brief))
    if (setupOnly) return section
    section.append(el('h2','Review question'),el('p',row.criterion))
    if (row.responses) {
      section.append(el('h2','Reviewer feedback'))
      for (const item of row.responses) {
        section.append(el('h3',item.reviewer+' · Revision '+item.version),el('p',item.text ?? 'No feedback yet.'))
      }
    } else if (row.response) {
      if (message === duplicateFeedback) section.append(el('p',message,'warning'))
      section.append(el('h2',reviewer ? 'Feedback recorded' : 'Reviewer feedback'), el('p',row.response.text))
    } else if (reviewer) section.append(feedbackBox(row,send,message))
    return section
  }
  const section = el('section')
  const list = el('div',null,'list')
  for (const row of rows) {
    const item = button('',()=>navigate(row.locator),'row')
    const title = el('span')
    title.append(el('strong',row.project),el('span',row.brief,'preview'))
    item.append(title,el('span','Revision '+row.version,'revision'))
    list.append(item)
  }
  section.append(el('div','Owner workspace','tag'),el('h1','Your assignments'),list)
  return section
}

function nativePreparation(packages, download) {
  const choices = el('fieldset',null,'targets')
  const mac = button('Apple silicon Mac',()=>select('macos'))
  const win = button('Windows x64',()=>select('windows'))
  choices.append(el('legend','Which computer?'),mac,win)
  const steps = el('div')
  function select(target) {
    mac.setAttribute('aria-pressed',String(target === 'macos'))
    win.setAttribute('aria-pressed',String(target === 'windows'))
    if (!target) return
    const isMac = target === 'macos'
    const notice = el('p')
    notice.setAttribute('role','status')
    const save = button(isMac ? 'Download for Mac' : 'Download for Windows',async ()=>{
      choices.disabled = true
      try { await download(packages[target],save,notice) }
      finally { choices.disabled = false }
    })
    steps.replaceChildren(save,notice,
      el('p',isMac ? 'Extract the ZIP and open Start.command. If your Mac blocks it, open Terminal in that folder and run'
        : 'Extract the ZIP and open Start.cmd, or run in that folder'),
      el('code',isMac ? 'sh Start.command setup' : '.\\Start.cmd setup','address'))
  }
  select(desktopTarget(navigator))
  return [el('h3','Or download it yourself'),
    el('p','You need Python 3.11 to 3.15, cloudflared, and Codex signed in with your own ChatGPT account. Start tells you if one is missing.'),
    choices,steps]
}

// The request names only this origin and fixed instructions. It carries no secret.
const setupRequest = origin => `Set up this computer for Swarmarium.

1. Run: cloudflared access curl ${origin}/owner/v1/contributor/kits
   I will sign in when my browser opens. The reply lists one installer for macOS and one for Windows.
2. Download the one for this system the same way, adding --output and its filename to the command. Its address is ${origin} followed by its "download" path. Check its size and SHA-256 against the list yourself. If they do not match, stop.
3. Extract it into a new folder. In that folder run "sh Start.command setup" on a Mac or ".\\Start.cmd setup" on Windows.
4. Show me the computer, project, usage choices and end date it prints. Ask me once if I agree, and with which usage. Then run it again exactly as it says for my choice.
5. Tell me when it says Ready.

If Python 3.11 to 3.15 or cloudflared is missing, ask me before you install it. Use Homebrew on a Mac (python@3.14, cloudflared) or winget on Windows (Python.Python.3.14, Cloudflare.cloudflared).
Do not run any task. Keep my Codex sign-in and settings as they are.`

function contributorPanel(info, download) {
  const section = el('section',null,'setup panel')
  const heading = el('h2','Set up this computer')
  heading.tabIndex = -1
  const live = el('div',null,'devices')
  live.setAttribute('role','status')
  let shown
  // Only this list changes when a computer registers or pauses. Focus, selection and scroll stay.
  function update(devices) {
    const next = JSON.stringify(devices)
    if (next === shown) return
    shown = next
    if (!devices.length) return live.replaceChildren(el('p','No computer is registered yet. It appears here when Start says Ready.'))
    const list = el('ul')
    for (const {name,platform,state} of devices) {
      list.append(el('li',name+' · '+(platform === 'macos' ? 'Mac' : 'Windows')+' · '+
        (state === 'available' ? 'Registered and available' : 'Paused'),state))
    }
    live.replaceChildren(list)
  }
  const message = setupRequest(location.origin)
  const prompt = el('blockquote',message)
  prompt.tabIndex = 0
  const notice = el('p')
  notice.setAttribute('role','status')
  const copy = button('Copy setup request',async ()=>{
    try {
      await navigator.clipboard.writeText(message)
      notice.textContent = 'Copied. Paste it into Codex.'
    } catch {
      const range = document.createRange()
      range.selectNodeContents(prompt)
      const selection = window.getSelection()
      selection.removeAllRanges()
      selection.addRange(range)
      notice.textContent = 'The request is selected. Copy it and paste it into Codex.'
    }
  },'primary')
  const steps = el('ol')
  for (const [name,detail] of [['Installer verified','automatically'],['Installed','in a private folder on this computer'],
    ['Signed in','by you, in your browser'],['You agreed','to this computer, project and usage'],['Codex checked','without running a task']]) {
    const item = el('li')
    item.append(el('strong',name),' '+detail)
    steps.append(item)
  }
  section.append(el('div','Your computer, your decision','tag'),heading,
    el('p','Paste this request into Codex on the computer you want to use. You sign in and agree once. Registering runs no work. Every task offer needs its own approval.'),
    copy,notice,prompt,
    el('h3','Your computers'),live,
    el('h3','What happens'),steps,
    ...nativePreparation(info,download),
    el('h3','Stop or remove'),
    el('p','Ask Codex to run Start with pause, resume or withdraw. Withdraw ends the registration for good. Signing out here only ends your browser session.'))
  return {section,heading,update}
}

function readTarget() {
  const fragment = location.hash.slice(1)
  history.replaceState(null,'','/')
  return fragment ? (locator(fragment) ? fragment : false) : null
}

function run() {
  const main = document.querySelector('main')
  const account = document.querySelector('#account')
  document.body.hidden = false
  if (location.protocol !== 'https:') {
    main.append(panel('Secure connection required'))
    return
  }
  const tabs = new BroadcastChannel('owner-v1')
  let target = readTarget()
  let session, revision = 0, refreshTimer, deadlineTimer
  let mode = 'check', transfer
  let workspace
  function closeWorkspace() {
    workspace?.destroy()
    workspace = null
  }

  // Invalidate outstanding reads before changing any private DOM or session.
  function clear(next) {
    ++revision
    closeWorkspace()
    transfer?.abort()
    clearInterval(refreshTimer)
    clearTimeout(deadlineTimer)
    mode = next
    account.replaceChildren()
    main.replaceChildren()
    return revision
  }

  function show(node) {
    main.replaceChildren(node)
    main.focus({preventScroll:true})
    window.scrollTo(0,0)
  }

  function startScreen() {
    clear('entry')
    session = null
    show(panel('Your private workspace',
      'Open your workspace to see the work shared with you. Each session lasts up to 15 minutes.',
      [button('Open workspace',()=>connect('start'),'primary')],'Private access'))
  }

  function signedOut() {
    clear('out')
    const link = el('a','Sign out of Cloudflare Access')
    link.href = '/cdn-cgi/access/logout'
    show(panel('Signed out of this workspace',
      'For a full sign-out, continue below. This signs you out across Cloudflare Access apps and may take time.',
      [link]))
  }

  function pause(reason, notify = true) {
    clear(reason)
    session = null
    if (notify) tabs.postMessage('clear')
    const messages = {
      logout:['Sign-out unconfirmed','Your session may still be active. Check its status before trying again.'],
      refused:['Access unavailable','This workspace could not verify your access.'],
      changed:['Session changed','Check the current session to continue.'],
      offline:['Connection lost','Reconnect to check your session.'],
      error:['Workspace unavailable','Your session could not be verified. Try again when the connection is available.']
    }
    show(panel(...messages[reason],[button('Check session',()=>connect('session'),'primary')]))
  }

  function failed(status) {
    if (status === 401) {
      if (session) {
        target = null
        tabs.postMessage('clear')
      }
      startScreen()
    } else pause(status === 403 ? 'refused' : 'error')
  }

  async function connect(op) {
    if (!navigator.onLine) return pause('offline')
    const previous = session
    const id = clear(op)
    show(panel('Checking access…'))
    if (op === 'start') tabs.postMessage('clear')
    const {status,body} = await request(op)
    if (id !== revision) return
    if (status !== 200) return failed(status)
    if (body.expires <= Date.now()) return pause('error')
    if (previous && (previous.binding !== body.binding || previous.display !== body.display)) return pause('changed',false)
    session = {...body, expires:Math.min(body.expires,Date.now()+900000)}
    navigate(target)
  }

  async function logout() {
    const previous = session
    session = target = null
    const id = clear('logout')
    tabs.postMessage('clear')
    show(panel('Signing out…'))
    const {status} = await request('logout',previous)
    if (status === 200) tabs.postMessage('clear')
    if (id !== revision) return
    if (status === 200) signedOut()
    else pause('logout')
  }

  async function respond(row,value) {
    if (Date.now() >= row.expires) return failed(403)
    if (Date.now() >= session.expires) return failed(401)
    const id = clear('respond')
    show(panel('Sending feedback…'))
    const {status,body} = await request('respond',session,row.locator,{
      locator:row.locator, version:row.version, action:'feedback', text:value
    })
    if (id !== revision) return
    if (status === 401 || status === 403) return failed(status)
    if (status === 413) return navigate(row.locator,'',{row,value})
    // A fresh read of this grant is the only evidence of a recorded response.
    const message = body?.state === 'duplicate' ? duplicateFeedback :
      status === 400 ? 'Check your feedback and try again.' :
      body?.state === 'stale' ? 'The assignment changed. Read it again before replying.' :
      'Feedback is unconfirmed. Check the assignment before sending again.'
    navigate(row.locator,message)
  }

  function navigate(next,message = '',draft = null) {
    target = next
    const id = clear('view')
    const active = session
    let applied = 0, sequence = 0, snapshot, registered = [], showDevices
    const signOut = () => button('Sign out',logout)
    const unavailable = () => {
      clear('missing')
      tabs.postMessage('clear')
      if (active.display === 'Reviewer') {
        show(panel('Assignment unavailable','Check the link or sign out.',[signOut()]))
        return
      }
      show(panel('Assignment unavailable','Check the link or return to your assignments.',
        [button('All assignments',()=>navigate(null)),signOut()]))
    }
    if (target === false) return unavailable()
    show(panel('Checking access…'))

    // Attach setup to this one authorized assignment.
    async function offerSetup(detail, row) {
      const valid = () => revision === id && detail.isConnected && !document.hidden &&
        Date.now() < Math.min(active.expires,row.expires,freshUntil)
      const {status,body} = await request('qa-setup',active)
      if (!valid()) return
      if (status === 401 || status === 403) return failed(status)
      if (status !== 200) {
        detail.append(el('p','Setup is unavailable. Reload this page. If it stays unavailable, tell the owner.','scope'))
        return
      }
      if (body.macos.sha256 !== '0000000000000000000000000000000000000000000000000000000000000000' || body.macos.bytes !== 0 ||
          body.windows.sha256 !== '0000000000000000000000000000000000000000000000000000000000000000' || body.windows.bytes !== 0) {
        detail.append(el('p','This page and the installer are from different versions. Reload this page. If it stays, tell the owner.','scope'))
        return
      }
      const {section,heading,update} = contributorPanel(body,async (info,save,notice)=>{
        if (!valid() || save.disabled) return
        save.disabled = true
        notice.textContent = 'Checking the download…'
        transfer = new AbortController()
        const result = await fetchKit(info,transfer.signal)
        if (!valid()) return
        if (result.status === 401 || result.status === 403) return failed(result.status)
        if (result.status === 404) {
          section.remove()
          jump.remove()
          detail.append(el('p','The installer is no longer available.','scope'))
          return
        }
        save.disabled = false
        if (result.status !== 200) {
          notice.textContent = 'The download did not pass its check, so nothing was saved. Try again.'
          return
        }
        const link = el('a')
        link.href = URL.createObjectURL(new Blob([result.content],{type:'application/zip'}))
        link.download = info.filename
        link.click()
        setTimeout(()=>URL.revokeObjectURL(link.href),1000)
        notice.textContent = 'Downloaded and checked.'
      })
      const jump = button('Set up this computer',()=>{ heading.focus(); heading.scrollIntoView({block:'center'}) },'jump')
      const expiry = new Date(row.expires).toLocaleString(undefined,{dateStyle:'medium',timeStyle:'short'})
      detail.querySelector('.top').append(jump)
      detail.append(el('p','Setup access ends '+expiry+' (local time). Reopen this page if your browser session ends sooner.','scope'))
      main.append(section)
      showDevices = update
      update(registered)
    }

    let freshUntil
    function watch(started, grantExpiry = Infinity) {
      clearTimeout(deadlineTimer)
      const deadline = Math.min(active.expires,grantExpiry,started + 4200)
      freshUntil = deadline
      deadlineTimer = setTimeout(()=>{
        if (revision !== id) return
        if (deadline === grantExpiry) failed(403)
        else if (deadline === active.expires) failed(401)
        else pause('error')
      }, Math.max(0,deadline-Date.now()))
    }
    async function refresh() {
      const serial = ++sequence
      const started = Date.now()
      const {status,body,operator,orders} = await request('view',active,next)
      if (revision !== id || document.hidden || serial <= applied) return
      applied = serial
      if (Date.now() >= active.expires) return failed(401)
      if (status === 404) return unavailable()
      if (status !== 200) return failed(status)
      if (Date.now() >= started+4200) return pause('error')
      const expires = body.assignments[0]?.expires ?? Infinity
      if (expires <= Date.now()) return failed(403)
      watch(started,expires)
      registered = body.assignments[0]?.devices ?? []
      showDevices?.(registered)
      // A change in registered computers alone never rebuilds the page.
      const current = JSON.stringify([operator,body.assignments],(key,value)=>key === 'devices' ? undefined : value)
      if (current === snapshot) return workspace?.setOrders(orders)
      snapshot = current
      showDevices = null
      account.replaceChildren(el('span',active.display),signOut())
      transfer?.abort()
      closeWorkspace()
      const [row] = body.assignments
      const restore = draft && row.locator === draft.row.locator && row.version === draft.row.version &&
        row.expires === draft.row.expires && row.actions[0] === 'feedback'
      if (draft) message = restore ? 'The server rejected the size of your feedback. Your draft is below. Copy it before leaving and ask the operator to check the upload limit.' :
        'The assignment changed. Read it again before replying.'
      const detail = assignments(body.assignments, next !== null,navigate,respond,message)
      if (operator && typeof mountOperator==='function') workspace = mountOperator(active,detail,failed)
      workspace?.setOrders(orders)
      show(workspace?.root ?? detail)
      if (active.display === 'Reviewer' && body.assignments[0].actions[0] === 'setup') offerSetup(detail,body.assignments[0])
      if (restore) {
        const input = detail.querySelector('#feedback')
        input.value = draft.value
        input.oninput()
        input.focus()
      }
      draft = null
      message = ''
    }
    watch(Date.now())
    refreshTimer = setInterval(refresh,1500)
    refresh()
  }

  // Other tabs can invalidate a view. They cannot grant access or start a session.
  tabs.onmessage = () => {
    if (mode === 'out' || mode === 'logout') return
    target = null
    pause('changed',false)
  }
  function hide() {
    if (mode === 'out' || mode === 'logout' || mode === 'changed') return
    clear('hidden')
  }
  function resume() {
    if (document.hidden || ['start','session','respond','logout','out','changed'].includes(mode)) return
    connect('session')
  }
  window.addEventListener('offline',()=> {
    if (mode !== 'out') pause(mode === 'logout' ? 'logout' : 'offline')
  })
  window.addEventListener('pagehide',hide)
  window.addEventListener('pageshow',event=>{ if (event.persisted) resume() })
  window.addEventListener('focus',resume)
  document.addEventListener('visibilitychange',()=>document.hidden ? hide() : resume())
  window.addEventListener('hashchange',()=>{
    if (!location.hash) return
    target = readTarget()
    if (!['logout','out'].includes(mode)) connect('session')
  })
  window.addEventListener('popstate',()=>{ if (!location.hash) resume() })
  resume()
}

if (typeof document !== 'undefined') run()

// Packaged inside the owner module. Each mount belongs to one verified workspace view.
function mountOperator(session,assignments,onSessionError) {
  const root = el('section')
  const nav = el('nav')
  nav.setAttribute('aria-label','Workspace')
  const view = el('div')
  view.id = 'view'
  view.tabIndex = -1
  const dialog = el('dialog')
  dialog.setAttribute('aria-labelledby','detail-title')
  const surface = el('div',null,'operator')
  surface.append(view,dialog)
  const toolbar = el('div',null,'operator workspace-nav')
  toolbar.append(nav)
  root.append(toolbar,assignments)
  let baseline, scope, timer, first
  let mode = 'assignments'
  let disposed = false
  let generation = 0

  // Shared DOM primitives for the creator view and the standalone replay.
let epoch = 0
let proofTimeout, listenerTimeout

function node(tag,value,cls) {
  const n = document.createElement(tag)
  if (cls) n.className = cls
  if (typeof value === 'string') n.textContent = value
  else if (value) n.append(...value)
  return n
}
const block = (cls,...children) => node('div',children,cls)
const line = text => node('p',text)
const tag = text => node('span',text,'tag')
function button(content,action,cls) {
  const b = node('button',content,cls)
  b.onclick = action
  return b
}

const facts = (label,values) => block('fact',node('strong',label),node('span',values.join(' · ') || 'None'))

function closeDetail() {
  epoch++
  if (dialog.open) dialog.close()
  dialog.replaceChildren()
}
function clear() {
  clearTimeout(proofTimeout)
  clearTimeout(listenerTimeout)
  closeDetail()
  view.replaceChildren()
}

function sheet(title,subtitle,...body) {
  const heading = node('h2',title)
  heading.id = 'detail-title'
  heading.tabIndex = -1
  dialog.replaceChildren(block('head',tag(subtitle),button('Close',closeDetail)),heading,...body)
  if (!dialog.open) dialog.showModal()
  dialog.scrollTop = 0
  heading.focus({preventScroll:true})
}

// One creator-bound Core projection. Only the briefing cursor persists across refreshes.
function check(ok) {
  if (!ok) throw Error('Projection changed')
}
function same(a,b) {
  if (a===b) return true
  if (!a || !b || typeof a!=='object' || typeof b!=='object' || Array.isArray(a)!==Array.isArray(b)) return false
  return Object.keys(a).length===Object.keys(b).length &&
    Object.keys(a).every(k=>Object.hasOwn(b,k) && same(a[k],b[k]))
}
async function currentRead(ticket,op,params={}) {
  check(ticket===epoch)
  const value = await read(op,params)
  check(value && ticket===epoch)
  return value
}
// Scope comes from the authenticated host. Never follow a nested job into another project.
function checkScope(value,snapshot) {
  if (!value || typeof value!=='object') return
  if (Object.hasOwn(value,'project_id')) check(value.project_id===snapshot.project_id)
  if (Object.hasOwn(value,'work_order_id')) check(value.work_order_id===snapshot.work_order_id)
  for (const child of Object.values(value)) checkScope(child,snapshot)
}
function checkOrder(snapshot,item) {
  checkScope(snapshot,snapshot)
  checkScope(item,snapshot)
  // Older peer projections place execution on the item only.
  if (snapshot.execution!==undefined || item.execution?.task==='owner-agent-v1')
    check(same(item.execution,snapshot.execution))
  check(same(item.listener,snapshot.listener))
  check(same(item.pickup,snapshot.pickup))
  if (item.pickup!==undefined) check(same(Object.keys(item.pickup).sort(),['detail','state']) &&
    Object.values(item.pickup).every(v=>typeof v==='string' && v.trim()))
  if (item.execution?.scope && item.capability && ['owner','project'].includes(item.capability.scope))
    check(item.execution.scope===item.capability.scope)
  const {item_id,revision,evidence_ref} = item
  check(snapshot.scope==='single_order' && typeof item_id==='string' && item_id &&
    typeof revision==='string' && revision && same(snapshot.attention,{item_id,revision}))
  check(snapshot.cutoff.item_id===item_id && snapshot.cutoff.revision===revision &&
    Number.isSafeInteger(snapshot.cutoff.seq) && typeof snapshot.cutoff.prefix==='string')
  for (const key of ['project_id','work_order_id','source_revision','waiting_on','reason','status',
                     'review_state','independent_work','last_recorded_ms','evidence_ref']) {
    check(Object.hasOwn(item,key) && same(item[key],snapshot[key]))
  }
  check(same(item.authorization,snapshot.authorization))
  check(same(item.capability,snapshot.capability))
  for (const key of ['order_version','policy_revision']) {
    if (item.capability && item.authorization && Object.hasOwn(item.capability,key) && Object.hasOwn(item.authorization,key))
      check(item.capability[key]===item.authorization[key])
  }
  check(Array.isArray(item.dependencies) && Array.isArray(item.independent_work) &&
    Array.isArray(snapshot.coverage.unknown) && Array.isArray(snapshot.coverage.present))
  if (evidence_ref!==null) {
    check(item.review_state==='APPROVED' && evidence_ref.item_id===item_id &&
      evidence_ref.revision===revision && evidence_ref.submission_revision===item.submission_revision &&
      typeof evidence_ref.sha256==='string')
  }
}

async function orderReads(ticket) {
  const get = (op,params)=>currentRead(ticket,op,params)
  const snapshot = await get('project_snapshot')
  const {cutoff} = snapshot
  const since = baseline ?? cutoff
  check(since.item_id===cutoff.item_id && Number.isSafeInteger(since.seq) && since.seq>=0 && since.seq<=cutoff.seq)
  const list = await get('list_attention')
  checkScope(list,snapshot)
  check(list.items.length===1 && same(list.cutoff,cutoff))
  const [item] = list.items
  checkOrder(snapshot,item)
  const brief = await get('get_briefing',{since})
  checkScope(brief,snapshot)
  for (const key of Object.keys(snapshot)) check(same(snapshot[key],brief[key]))
  check(same(snapshot.listener,brief.listener) && same(snapshot.execution,brief.execution) &&
    same(snapshot.pickup,brief.pickup))
  check(same(item.authorization,brief.authorization))
  check(same(item.capability,brief.capability))
  check(brief.superseded===(since.revision!==cutoff.revision))
  // An unchanged cutoff can follow pickup. Read this order from its first event
  // rather than treating an empty delta as evidence that no worker started.
  let cursor = null
  const events = []
  while (true) {
    const page = await get('list_activity',{since:cursor})
    checkScope(page,snapshot)
    check(Array.isArray(page.events) && typeof page.more==='boolean')
    check(same(page.cutoff,cutoff) && page.cursor.item_id===cutoff.item_id &&
      page.cursor.revision===cutoff.revision && page.cursor.seq===events.length+page.events.length &&
      page.cursor.seq<=cutoff.seq)
    for (const event of page.events) {
      check(event.seq===events.length+1)
      events.push(event)
    }
    cursor = page.cursor
    if (!page.more) break
    check(page.events.length>0 && cursor.seq<cutoff.seq)
  }
  check(same(cursor,cutoff) && same(events.slice(since.seq),brief.changes))
  const last = events.at(-1)
  check(last && last.at_ms===item.last_recorded_ms)
  check(same(snapshot,await get('project_snapshot')))
  const undispatched = !snapshot.coverage.present.includes('launch')
  const waiting = pickupReason(item)
  check(undispatched || item.reason!=='NOT_DISPATCHED')
  if (waiting) {
    check(['OPEN','CLAIMED','CHANGES_REQUESTED'].includes(item.status) && item.pickup &&
      item.waiting_on===waiting.owner && item.kind===(item.reason==='OWNER_INPUT_REQUIRED'?'approval':'blocker') &&
      item.recommendation===item.pickup.detail && same(item.dependencies,[item.reason]) &&
      item.decision_surface===null && same(item.options,[]) && same(item.actions,[]))
  }
  if (undispatched) {
    check(waiting || (item.reason==='NOT_DISPATCHED' && item.kind==='fyi' && item.waiting_on===null &&
      (!item.pickup || starting(item))))
    check(item.status==='OPEN' && same(snapshot.coverage.present,['order']) &&
      item.decision_surface===null && same(item.options,[]) && same(item.actions,[]) &&
      !item.authorization && !item.capability && item.review_state===null &&
      (item.submission_revision===0 || item.submission_revision===null) && item.evidence_ref===null &&
      events.length===1 && last.kind==='created')
  }
  const activity = {undispatched,quiet:undispatched && !item.pickup,last:last.kind,original:events.find(e=>e.kind==='policy_exception' ||
      (e.kind==='approved' && e.mode==='policy')),started:events.some(e=>e.kind==='running'),
    acknowledged:events.some(e=>e.kind==='acknowledged'),
    admitted:item.status==='CLAIMED' || events.some(e=>['admitted','observed','acknowledged','running','held','cancel_requested','submitted'].includes(e.kind))}
  activity.events=events
  return {snapshot,item,brief,since,activity}
}

const readable = code=>code==null?'Not recorded':code.replaceAll('_',' ').toLowerCase()
// What the owner's pickup listener reports about an order. It says itself what to do next.
const pickupReasons = {
  NOT_ROUTED:{owner:'owner',title:'No route for this order'},
  PICKUP_WAITING:{owner:'controller',title:'Waiting for pickup'},
  PICKUP_HELD:{owner:'owner',title:'Pickup held'},
  PICKUP_PAUSED:{owner:'owner',title:'Pickup paused'},
  LISTENER_OFFLINE:{owner:'owner',title:'Listener offline'},
  OWNER_INPUT_REQUIRED:{owner:'owner',title:'Your approval is needed'},
  RECONCILE:{owner:'controller',title:'Attempt unresolved'}
}
function pickupReason(item) {
  // The authority can also ask for reconciliation without a listener.
  if (item.reason==='RECONCILE' && item.pickup?.state!=='uncertain') return null
  return Object.hasOwn(pickupReasons,item.reason) ? pickupReasons[item.reason] : null
}
// The listener is at work a moment before the launch is on record. Any other state without one contradicts the record.
const starting = item => item.reason==='NOT_DISPATCHED' && item.pickup?.state==='running'
function pickupNotice(item) {
  if (starting(item)) return ['Starting',item.pickup.detail]
  const title = pickupReason(item)?.title ??
    (item.reason==='REVIEW_REQUIRED' && item.pickup && item.recommendation===item.pickup.detail &&
      item.authorization?.next!=='reconcile' ? 'Independent review needed' : null)
  return title && [title,item.recommendation]
}
function ongoing(item) {
  return block('work',facts('Waiting',item.dependencies.map(readable)),
    facts('Can continue',item.independent_work.length
      ? item.independent_work.map(work=>readable(work.action)) : ['None listed for this order']))
}
// These are display labels for a single authorized record, never eligibility decisions.
function guidance(item,activity) {
  const notice = pickupNotice(item)
  if (notice) return notice
  if (item.authorization?.next==='reconcile') return ['Attempt unresolved',advisory.reconcile]
  switch (item.reason) {
    case 'STALE_INPUT': case 'INTENT_CHANGED':
      return ['Order input changed',item.recommendation]
    case 'VERSION_CONFLICT':
      return ['Order version changed',item.recommendation]
    case 'RECONCILE': case 'HELD': case 'CANCEL_REQUESTED':
      return ['Attempt unresolved','Keep pickup paused. Have the controller reconcile this attempt. Do not retry.']
    case 'CONSENT_REQUIRED': case 'NO_CONTRIBUTION': case 'ROUTE_DENIED':
      return ['Device consent required','The contributor should check the assignment and local opt-in. Leave pickup off without explicit consent.']
    case 'SESSION_UNAVAILABLE': case 'OFFLINE': case 'PAUSED':
      return ['Device availability unconfirmed','Check the contributing device for a pause or lost session. Respect the pause and verify fresh consent before resuming.']
    case 'CONTRIBUTION_EXHAUSTED': case 'PROJECT_EXHAUSTED': case 'CONCURRENCY_LIMIT':
    case 'CAPABILITY_UNAVAILABLE': case 'CAPACITY_UNKNOWN':
      return ['Waiting for capacity','Wait for an eligible slot within the approved limits. An offer alone cannot confirm availability.']
    case 'OFFER_EXPIRED':
      return ['Allowance ended','Leave pickup off. Only the contributor can choose a fresh allowance after checking expiry or withdrawal.']
    case 'DISPATCH_REQUIRED':
      return ['Dispatcher decision needed','The dispatcher must check this exact revision and its limits. Work has not been released.']
    case 'PICKUP_PENDING':
      return ['Pickup unconfirmed','Check the local controller and its opt-in window. Dispatch approval alone does not confirm pickup or execution.']
    case 'IN_PROGRESS':
      if (activity.started) return ['Worker start recorded','Wait for a submission. A recorded start does not confirm continuing availability or success.']
      if (activity.acknowledged) return ['Pickup acknowledged','Receipt confirmed. Execution is unconfirmed. Reconcile the original attempt. Do not retry.']
      return ['Awaiting execution evidence','Check the current attempt. A running worker has not been confirmed.']
    case 'REVIEW_REQUIRED':
      return ['Independent review needed','The reviewer must verify the exact submitted revision and digest. The creator can inspect the result after approval.']
  }
  if (item.review_state==='APPROVED' && item.evidence_ref)
    return ['Review complete','Inspect the approved submission and its digest in the order details.']
  return [item.reason?readable(item.reason):readable(item.status),item.recommendation]
}

// These are labels for an authority projection. No worker or tool discovery here.
const capabilityNames = {
  live_search:'Live search',browser_control:'Browser Control',
  static_sources:'Supplied static sources',simulation:'Simulation'
}
const scopes = {public_read_only:'Public read-only',owner:'Owner',project:'Shared project'}
const qualification = {
  current:'Current proof',verified:'Verified capability',missing:'Proof missing',stale:'Proof stale',expired:'Proof expired',
  not_required:'No special capability required',mismatch:'Proof mismatch',denied:'Tool denied',unavailable:'Worker unavailable',withdrawn:'Proof withdrawn'
}
const proofReasons = {
  NO_REQUIREMENT:'This order asks for no special capability.',
  QUALIFIED:'Qualified for this scope',VERIFIED:'Verified for this scope',NO_PROOF:'No matching demonstration',STALE_PROOF:'Proof needs renewal',
  ROUTE_MISMATCH:'Different execution route',MODEL_MISMATCH:'Different model',
  CONFIGURATION_MISMATCH:'Different configuration',TOOL_DENIED:'Tool unavailable for this order',
  WORKER_UNAVAILABLE:'Availability could not be confirmed',WITHDRAWN:'Contributor withdrew',POLICY_CHANGED:'Policy changed'
}
const capabilityAdvice = {
  qualify:'Obtain a fresh demonstration on the exact approved route for',
  select:'Before admission, check the standing policy for an eligible worker with current proof for',
  renew:'Renew the proof under the standing policy before pickup for',
  wait:'Wait for the authority to confirm availability. Do not start another attempt.',
  reconcile:'Reconcile the original attempt with the controller. Do not retry, relaunch or select a replacement.',
  review:'Have an independent reviewer check the exact result and source evidence.',
  none:'No capability action requested.'
}
const known = (labels,key)=>typeof key==='string' && Object.hasOwn(labels,key)?key:null
const positive = n=>Number.isSafeInteger(n) && n>0?n:null
function capabilityFields(raw,auth) {
  if (raw==null) return raw
  // Core can report a missing proof before a policy exists. Never infer a positive revision.
  const noPolicy = auth?.reason==='NO_POLICY' && auth.policy_revision===null &&
    raw.policy_revision===null && raw.qualification==='missing' && raw.reason==='NO_PROOF'
  const normal = ['owner','project'].includes(raw.scope)
  const tool = x=>known(capabilityNames,x) || (normal && typeof x==='string' && x.trim() && !/[\x00-\x1f]/.test(x))
  const list = xs=>Array.isArray(xs) && xs.every(tool) && new Set(xs).size===xs.length ? xs : null
  const c = {
    required:list(raw.required),demonstrated:list(raw.demonstrated),unmet:list(raw.unmet),
    qualification:known(qualification,raw.qualification),reason:known(proofReasons,raw.reason),
    scope:known(scopes,raw.scope),next:known(capabilityAdvice,raw.next),
    order_version:positive(raw.order_version),policy_revision:positive(raw.policy_revision),
    proof_revision:positive(raw.proof_revision),expires_at_ms:positive(raw.expires_at_ms)
  }
  if (c.expires_at_ms>8640000000000000) c.expires_at_ms=null
  // Withhold an incomplete positive claim. Never upgrade an absent or expired proof.
  const confirmed=c.qualification==='current'||c.qualification==='verified'
  const unneeded=c.qualification==='not_required'
  if (!c.required ||
      !c.demonstrated || !c.unmet || c.unmet.some(k=>!c.required.includes(k)) ||
      !c.scope || !c.order_version || (!c.policy_revision && !noPolicy && !normal) || !c.reason || !c.next ||
      (raw.proof_revision!==null && !c.proof_revision) || (raw.expires_at_ms!==null && !c.expires_at_ms) ||
      confirmed !== (c.reason==='VERIFIED'||c.reason==='QUALIFIED') ||
      unneeded !== (c.reason==='NO_REQUIREMENT') ||
      (unneeded && (c.required.length || c.demonstrated.length || c.unmet.length || c.next!=='wait')) ||
      (confirmed && (!c.proof_revision || !c.expires_at_ms || c.unmet.length || !c.required.length ||
        c.demonstrated.includes('simulation') || !c.required.every(k=>c.demonstrated.includes(k))))) {
    c.qualification=null
  }
  if (!c.qualification) {
    c.next=null
    c.reason=null
  }
  return c
}
const capabilityList = xs=>xs?.map(k=>Object.hasOwn(capabilityNames,k)?capabilityNames[k]:k).join(' · ') ?? 'Unknown'
function capabilityPanel(c,item) {
  if (!c) return block('capability legacy',facts('Worker capability',['Unknown · no qualification supplied']))
  const expiry = c.expires_at_ms ? new Date(c.expires_at_ms).toISOString().slice(0,19).replace('T',' ')+' UTC' : 'Unknown'
  const completed = ['owner','project'].includes(c.scope) &&
    (item.review_state==='PENDING' || item.review_state==='APPROVED') && item.submission_revision>0
  const future = completed && c.reason==='WORKER_UNAVAILABLE'
  if (c.qualification==='not_required') return block('capability',tag('Worker capability'),
    node('h3',qualification.not_required),block('auth-grid',facts('Required',[]),facts('Scope',[scopes[c.scope]])),
    line(proofReasons.NO_REQUIREMENT+' The result still needs independent review.'))
  return block('capability',tag(completed?'Capability after submission':'Worker capability'),
    node('h3',future?'Worker unavailable for new work':qualification[c.qualification] || 'Held · unknown qualification'),
    block('auth-grid',facts('Required',[capabilityList(c.required)||'None reported']),
      facts('Demonstrated',[capabilityList(c.demonstrated)||'None reported']),
      facts('Unmet',[capabilityList(c.unmet)||'None reported']),
      facts('Scope',[scopes[c.scope] || 'Unknown'])),
    line(future?'Current availability does not change the recorded submission or review.':
      proofReasons[c.reason] || 'Qualification needs verification.'),
    line(c.demonstrated?.includes('simulation')
      ? 'Simulation only. A simulated result cannot verify live tools.'
      : 'Capability describes the selected scope. Proof alone cannot confirm execution.'),
    line('Order version '+(c.order_version??'unknown')+' · Policy revision '+(c.policy_revision??'unknown')+
      ' · Proof revision '+(c.proof_revision??'unknown')),line('Proof expiry · '+expiry))
}

function capabilityStep(c) {
  if (!c.next) return holdAdvice
  if (['qualify','select','renew'].includes(c.next)) {
    if (!c.unmet.length) return holdAdvice
    return capabilityAdvice[c.next]+' '+capabilityList(c.unmet)+'.'
  }
  return capabilityAdvice[c.next]
}

function readiness(item,activity,inDialog=false) {
  const notice = pickupNotice(item)
  if (notice) return block('readiness',tag('Order progress'),node(inDialog?'h3':'h2',notice[0]),facts('Next step',[notice[1]]))
  const auth = authorizationFields(item.authorization)
  const c = item.capability
  const execution = executionFields(item.execution)
  let [title,next] = auth && !auth.next ? ['Decision held',holdAdvice] : guidance(item,activity)
  if (resultBlockers.includes(item.reason)) {
    // Core's legacy renew code cannot repair a participant task contract.
    if (activity.admitted || auth?.next==='reconcile') {
      title='Attempt unresolved'
      next=advisory.reconcile
    } else if (item.waiting_on==='creator' && (!auth || (auth.reason===item.reason && auth.next==='renew'))) {
      title=item.reason==='EXPECTED_RESULT_REQUIRED'?'Expected result required':'Result kind mismatch'
      next='Keep this request blocked. The creator should compare the intended result with the selected task and correct the mismatch before any new submission. Do not retry the existing request.'
    } else {
      title='Decision held'
      next=holdAdvice
    }
  } else if (!c && renewalException(auth) && item.reason==='SESSION_UNAVAILABLE') {
    next='Keep pickup paused. The dispatcher should verify the device session and current consent under the standing policy.'
  } else if (auth?.next==='wait' && !c && item.reason==='PICKUP_PENDING') {
    next='Wait for the next pickup receipt. If pickup stalls, the contributor should check the local controller and consent window. Do not launch another attempt.'
  } else if (item.reason==='IN_PROGRESS' && activity.started && execution?.task==='owner-agent-v1' &&
             (!auth || auth.next==='wait') && !execution.progress_count) {
    // The controller records running before the host can accept or refuse the turn.
    title='Start requested'
    next='Execution is unconfirmed. Check this attempt for progress or a result. Do not retry or start a second attempt.'
  } else if (auth?.next==='wait' && (!c || c.next==='wait' || ['owner','project'].includes(c.scope)) && item.reason==='IN_PROGRESS') {
    if (activity.started) {
      next='Wait for submission on this attempt. The start record does not confirm continued activity or success.'
      if (execution?.task==='owner-agent-v1' && execution.progress_count>0)
        next+=' The controller recorded progress. Keep this attempt open.'
    } else if (activity.acknowledged) {
      next='Wait for a start record. Acknowledgement confirms receipt only. Do not retry.'
    } else if (activity.admitted) {
      title=activity.last==='observed'?'Delivery observed':'Admission recorded'
      next='Wait for acknowledgement. Pickup and execution are unconfirmed until their own receipts arrive. Do not retry.'
    }
  } else if (auth?.next==='none' && !c && item.review_state==='APPROVED' && item.evidence_ref) {
    next='No further action is required. To inspect the exact submission and digest, open the order details and select “View approved result”.'
  } else if (auth?.next && !c) next=advisory[auth.next]
  if (c) {
    const normal = c.scope==='owner'||c.scope==='project'
    const uncertain = auth?.next==='reconcile' || c.next==='reconcile' ||
      ['HELD','CANCEL_REQUESTED','RECONCILE'].includes(item.reason) ||
      (activity.admitted && (auth?.next==='dispatch' || (!normal && ['qualify','renew','select'].includes(c.next))))
    if (uncertain) {
      title='Attempt unresolved'
      next=capabilityAdvice.reconcile
    } else if (!c.next || (auth && !auth.next)) {
      title='Decision held'
      next=holdAdvice
    } else if (item.review_state==='APPROVED' && item.evidence_ref) {
      title='Review complete'
      next='No capability action requested. Open the order details and select “View approved result” to inspect the exact submission and digest.'
    } else if (item.reason==='REVIEW_REQUIRED' && item.review_state==='PENDING') {
      title='Independent review needed'
      next=capabilityAdvice.review
    } else if (auth?.reason==='NO_POLICY') {
      title='Standing policy missing'
      next='Keep the order on hold. Ask the policy owner to configure the exact scope and required proof. A new policy cannot release this request automatically.'
    } else if (['HOST_CONTROL_UNPROVEN','PROJECT_BOUNDARY'].includes(auth?.reason)) {
      title='Project access unconfirmed'
      next='Keep work paused. Verify that the project environment enforces both owners’ access rules for jobs, tools and results.'
    } else if (auth?.reason==='LIVE_PROOF_REQUIRED') {
      title='Live proof required'
      next='This order requires a fresh demonstration on the selected live route before pickup.'
    } else if (auth?.reason==='SESSION_UNAVAILABLE' || auth?.reason==='WORKER_UNAVAILABLE') {
      title='Worker session unavailable'
      next='Before admission, verify the contributing device has an active session, consent and current proof under the standing policy. Keep pickup paused until verified.'
    } else if (auth?.reason==='CONTRIBUTOR_OPT_IN_REQUIRED') {
      title='Device consent required'
      next='Keep pickup off. The contributor must independently consent on the selected device to this input, proof and policy revision. Consent on another device does not transfer.'
    } else if (['PAUSED','WITHDRAWN','REVOKED'].includes(auth?.reason)) {
      title='Pickup stopped'
      next='Respect the pause or withdrawal. Verify the outcome with the controller. Only the contributor can choose fresh consent before a new pickup.'
    } else if (item.reason==='QUEUED' && normal && auth?.next==='wait' && !activity.admitted) {
      title='Queued behind earlier work'
      next='Wait for the earlier assignment to settle. This order has no reserved slot. The controller will recheck consent and capacity before pickup.'
    } else if (item.reason==='PICKUP_PENDING' && (normal || c.next==='wait')) {
      title='Pickup unconfirmed'
      next='Wait for the authority to confirm pickup. Worker availability and execution remain unconfirmed. Do not start a second attempt.'
    } else if (c.qualification!=='not_required' && !(item.reason==='IN_PROGRESS' && (normal || c.next==='wait') && auth?.next==='wait')) {
      if (!['review','none'].includes(c.next)) title=['current','verified'].includes(c.qualification)?'Qualification recorded':'Capability exception'
      next=capabilityStep(c)
    }
  }
  return block('readiness',tag('Order progress'),node(inDialog?'h3':'h2',title),facts('Next step',[next]),
    ...((!item.submission_revision && (item.listener || item.reason==='PICKUP_PENDING'))?[listenerLine(item.listener)]:[]))
}

const validStamp=n=>Number.isSafeInteger(n) && n>0 && n<=8640000000000000
function observed(value) {
  return value?.state==='observed' && validStamp(value.observed_at_ms) && validStamp(value.expires_at_ms) &&
    value.observed_at_ms<=Date.now() && Date.now()<value.expires_at_ms
}
function listenerLine(value) {
  return line(observed(value)
    ? 'Recent check-in · '+new Date(value.observed_at_ms).toISOString()+' · valid until '+new Date(value.expires_at_ms).toISOString()+'. Pickup needs its own receipt.'
    : 'Listener status is unknown.')
}

function executionFields(raw) {
  if (!raw) return undefined
  const {task,mode,intake,scope,progress_count,provider_verified}=raw
  return {
    task:typeof task==='string'?task:null,
    mode:['configured','local','simulation'].includes(mode)?mode:null,
    intake:['exact_selection','supervised_intake','create_work_order'].includes(intake)?intake:null,
    ...(scope===undefined?{}:{scope:['owner','project'].includes(scope)?scope:null}),
    ...(progress_count===undefined?{}:{progress_count:Number.isSafeInteger(progress_count)&&progress_count>=0?progress_count:null}),
    provider_verified:typeof provider_verified==='boolean'?provider_verified:null
  }
}

function executionPanel(raw) {
  const e=executionFields(raw)
  if (!e) return []
  const usage=e.mode==='simulation'?'Simulation':e.provider_verified===true && e.mode==='configured'
    ? 'Verified by the authority':e.provider_verified===false?'Unverified':'Unknown'
  return [block('execution',tag('Execution record'),
    block('auth-grid',facts('Route',[e.mode?readable(e.mode):'Unknown']),facts('Provider use',[usage]),
      facts('Scope',[scopes[e.scope] || 'Unknown']),facts('Intake',[e.intake==='create_work_order'?'Create work order':e.intake?readable(e.intake):'Unknown']),
      facts('Task',[e.task || 'Unknown']),facts('Progress reports',[String(e.progress_count??'Unknown')])),
    line('Progress reports do not establish individual tool calls. Check the authorized tool receipts for actual use.'),
    ...(e.scope==='project'?[line('Both owners must enforce this project’s boundary for delegated jobs, tools and results.')]:[]))]
}

function orderScope(item) {
  return block('scope',facts('Project',[item.project_id]),facts('Work order',[item.work_order_id]),
    facts('Order version',[String(item.source_revision)]))
}

function participantGuide() {
  return node('details',[node('summary','How to check participant readiness'),
    line('Verify the device and project independently. Setup and an offered slot alone cannot confirm availability.'),
    line('Each contributor verifies the device fingerprint independently and chooses the workspace, limits and consent on that device. A second device needs its own opt-in.'),
    line('Your own work can use your configured session, instructions and tools. Check the order, owner budget and active authorization.'),
    line('For outside work both sides must enforce a shared project boundary on jobs, delegated tools and results. Keep personal sessions and host access outside that boundary.'),
    line('Acknowledgement confirms receipt only. Look for execution, submission and independent review separately.'),
    line('To stop, pause pickup or withdraw locally and verify the outcome. Signing out only ends the browser session. Reconcile an uncertain attempt with the controller. Do not retry.')],
    'guide')
}

function eventLabel(kind,policyOnly) {
  switch (kind) {
    case 'approved': return policyOnly?'policy authorization recorded':'launch approved'
    case 'acknowledged': return 'pickup acknowledged · receipt only'
    case 'settled': return 'usage settled'
    default: return readable(kind)
  }
}

// Only display Core's bounded codes. A policy decision never grants browser actions.
const resultBlockers = ['EXPECTED_RESULT_REQUIRED','RESULT_KIND_MISMATCH']
const policyReasons = [
  ...resultBlockers,
  'HOST_CONTROL_UNPROVEN','PROJECT_BOUNDARY','OUTPUT_LIMIT','INPUT_LIMIT','TOOL_EVIDENCE_REQUIRED',
  'RECEIPT_MISMATCH','INVALID_CITATION','NO_POLICY','INPUT_OUT_OF_SCOPE','POLICY_MATCH','SESSION_UNAVAILABLE','POLICY_REVOKED',
  'POLICY_EXPIRED','POLICY_EXHAUSTED','STALE_INPUT','WITHDRAWN','POLICY_SUPERSEDED',
  'RECONCILE','HELD','CANCEL_REQUESTED','VERSION_CONFLICT','PAUSED',
  'WORKSPACE_UNAVAILABLE','SEPARATE_OPT_IN','LAUNCH_EXPIRED',
  'NO_PROOF','LIVE_PROOF_REQUIRED','STALE_PROOF','TOOL_DENIED','ROUTE_MISMATCH',
  'MODEL_MISMATCH','CONFIGURATION_MISMATCH','PROFILE_MISMATCH','WORKER_UNAVAILABLE','POLICY_CHANGED',
  'DISPATCH_APPROVED','DISPATCH_DECLINED','TASK_OUT_OF_SCOPE','CREATOR_OUT_OF_SCOPE',
  'ROUTE_CHANGED','WRONG_WORKSPACE','CONTRIBUTOR_OPT_IN_REQUIRED','OFFER_OUT_OF_SCOPE',
  'NO_CONTRIBUTION','OFFER_EXPIRED','CONTRIBUTION_EXHAUSTED','PROJECT_EXHAUSTED',
  'CONCURRENCY_LIMIT','CAPABILITY_UNAVAILABLE','ROUTE_DENIED','EXPIRED','CANCELLED','REVOKED'
]
const advisory = {
  dispatch:'The designated dispatcher must decide on this exact order version.',
  renew:'Reconcile the original order. The responsible owner must renew the applicable authorization separately.',
  reconcile:'Reconcile the original attempt with the controller. Do not retry or relaunch while the outcome is uncertain.',
  review:'An independent reviewer must check the exact submission and digest.',
  wait:'Wait for the next confirmed update. Do not start a second attempt.',
  none:'No further action is requested.'
}
const holdAdvice = 'Keep the order on hold. Refresh the record and ask the responsible owner to check it.'
const modes = {policy:'Standing policy',manual:'Manual dispatch'}
const decisions = {exception:'Exception pending',pending:'Decision pending',authorized:'Dispatch authorized',
  invalidated:'Authorization invalidated',denied:'Dispatch denied'}

function authorizationFields(record) {
  if (record==null) return record
  const fields = {}
  const allowed = {
    mode:Object.keys(modes),decision:Object.keys(decisions),next:Object.keys(advisory),
    policy_state:['active','expired','revoked','superseded',null],reason:policyReasons
  }
  let invalid = false
  for (const [key,values] of Object.entries(allowed)) {
    if (!Object.hasOwn(record,key)) continue
    const valid = values.includes(record[key])
    fields[key] = valid?record[key]:null
    if (!valid) invalid = true
  }
  for (const key of ['policy_revision','order_version']) {
    if (!Object.hasOwn(record,key)) continue
    const n = record[key]
    const valid = (key==='policy_revision' && n===null) || (Number.isSafeInteger(n) && n>0)
    fields[key] = valid?n:null
    if (!valid) invalid = true
  }
  if (Object.hasOwn(record,'input_sha256')) {
    const hash = record.input_sha256
    const valid = typeof hash==='string' && /^[0-9a-f]{64}$/.test(hash)
    fields.input_sha256 = valid?hash:null
    if (!valid) invalid = true
  }
  // Suppress advice on incomplete or unrecognised records. Never default to manual.
  if (invalid || !fields.mode || !fields.decision || !fields.reason || !fields.order_version || !fields.next) {
    fields.next = null
  }
  return fields
}

// For an exception Core distinguishes a policy hold (renew) from a manual decision (dispatch).
const renewalException = auth=>auth?.decision==='exception' && auth.next==='renew'

// An exception code can also be repeated by Core as the blocker and dependency.
function displayItem(item) {
  const auth = authorizationFields(item.authorization)
  const c = capabilityFields(item.capability,auth)
  if (c) item={...item,capability:c}
  // Older dispatcher rows can still describe an approval that Core refuses.
  if ((c || renewalException(auth)) && item.waiting_on==='dispatcher')
    item={...item,kind:'blocker',consequence:'The order stays on hold.'}
  if ((!auth || auth.next) && (!c || c.next)) return item
  return {...item,reason:null,dependencies:[],consequence:'Unknown until the decision is verified.'}
}

function authorizationPanel(item,activity) {
  const record = authorizationFields(item.authorization)
  const policyOnly=!!item.capability || resultBlockers.includes(item.reason) || renewalException(record)
  if (!record) return block('authorization legacy',facts('Dispatch authorization',
    [policyOnly?'Standing policy only · decision unknown':'Unknown · no decision details supplied']))
  const value = v=>v==null?'Unknown':String(v)
  let title = 'Held · unknown authorization'
  if (record.next) {
    title = decisions[record.decision]
    if (policyOnly && ['pending','exception'].includes(record.decision)) title='Policy requirement unmet'
    if (resultBlockers.includes(item.reason)) title='Participant request blocked'
    if (record.decision==='authorized' && record.mode==='manual')
      title = policyOnly?'Authorization needs verification':'Manual dispatch authorized'
    if (record.decision==='authorized' && record.mode==='policy' && record.reason==='POLICY_MATCH')
      title = 'Automatic policy match recorded'
    if (record.next==='reconcile' && record.decision==='authorized') title = 'Reconciliation required'
  }
  const panel = block('authorization',tag('Dispatch authorization'),node('h3',title),
    block('auth-grid',facts('Method',[policyOnly?'Standing policy only':modes[record.mode] || 'Unknown']),
      facts('Evaluated order version',[value(record.order_version)]),
      facts('Policy revision',[item.authorization.policy_revision===null?'Not evaluated':value(record.policy_revision)]),
      facts('Policy state',[record.policy_state?readable(record.policy_state):'Unknown'])),
    facts('Decision reason',[record.reason?readable(record.reason):'Unknown']))
  const original = activity.original
  if (original && original.reason!==record.reason && policyReasons.includes(original.reason)) {
    const revision = Number.isSafeInteger(original.policy_revision) && original.policy_revision>0
      ? ' · policy revision '+original.policy_revision : ''
    panel.append(facts('Earlier evaluation',[readable(original.reason)+revision]))
  }
  if (policyOnly) panel.append(line('The dispatcher cannot approve this order by hand.'))
  if (!policyOnly && (activity.acknowledged || activity.started || item.submission_revision)) return panel
  panel.append(line(policyOnly
    ? 'An advertisement or policy match cannot confirm worker availability, pickup or execution. Results require independent review.'
    : 'Pickup needs separate confirmation. Result approval requires independent review.'))
  return panel
}

function comparison(item,snapshot) {
  const {item_id,revision,waiting_on,dependencies,independent_work,status,evidence_ref,
    reason,source_revision,submission_revision,last_recorded_ms,review_state} = item
  const {cutoff,coverage} = snapshot
  const pre = node('pre',JSON.stringify({item_id,revision,cutoff,waiting_on,dependencies,
    independent_work,status,reason,source_revision,submission_revision,last_recorded_ms,review_state,
    coverage,evidence_ref,authorization:authorizationFields(item.authorization),capability:item.capability,
    execution:executionFields(item.execution),
    pickup:item.pickup,
    listener:item.listener && (observed(item.listener)?{state:'observed',observed_at_ms:item.listener.observed_at_ms,
      expires_at_ms:item.listener.expires_at_ms}:{state:'unknown'})},null,2))
  pre.id = 'projection'
  return node('details',[node('summary','Exact references and comparison fields'),pre])
}

function progress(item,activity,inDialog=false) {
  if (activity.undispatched && !activity.quiet) return [readiness(item,activity,inDialog)]
  if (activity.undispatched) {
    return [block('brief',node(inDialog?'h3':'h2','Open · not dispatched'),
      line('Order creation is the only event so far. No action is required.'))]
  }
  return [readiness(item,activity,inDialog),...executionPanel(item.execution),capabilityPanel(item.capability,item),authorizationPanel(item,activity)]
}

// Optional reading aid. The complete submission below remains the source of truth.
function sourceSummary(text,simulated) {
  if (!text.trimStart().startsWith('{')) return []
  let report
  try { report=JSON.parse(text) } catch { return [] }
  if (!Array.isArray(report?.citations) || !report.citations.length) return []
  const records=new Map()
  for (const e of report.citations) {
    if (!e || typeof e.url!=='string' || !e.url.trim()) return []
    if (!records.has(e.url)) records.set(e.url,[])
    records.get(e.url).push(e)
  }
  const body=[node('h3',simulated?'Simulated sources':'Sources in the submission')]
  if (typeof report.summary==='string') body.push(line(report.summary))
  if (typeof report.limitations==='string') body.push(facts('Limitations',[report.limitations]))
  body.push(line('Repeated observations of one URL are grouped. Multiple records from the same registry share a source. These are statements in the result, separate from tool receipts.'))
  let index=0
  for (const [url,entries] of records) {
    const parts=[node('summary','Record '+(++index)+' · '+url)]
    for (const e of entries) {
      if (typeof e.tool==='string') parts.push(node('h3',Object.hasOwn(capabilityNames,e.tool)?capabilityNames[e.tool]:e.tool))
      if (typeof e.quote==='string') parts.push(line(e.quote))
      if (typeof e.published==='string') parts.push(facts('Published',[e.published]))
      if (validStamp(e.retrieved_ms)) parts.push(facts('Retrieved',[new Date(e.retrieved_ms).toISOString()]))
      if (typeof e.source_sha256==='string') parts.push(facts('Source SHA-256',[e.source_sha256]))
      if (typeof e.text==='string') parts.push(node('pre',e.text,'artifact-source'))
    }
    body.push(node('details',parts,'record'))
  }
  return [...body,node('h3','Exact approved submission')]
}

async function openOrder(snapshot,item,activity,evidence=false) {
  const ticket = ++epoch
  try {
    const get = (op,params)=>currentRead(ticket,op,params)
    const reference = snapshot.attention
    const raw = await get('get_attention',{reference})
    check(same(raw,item))
    const detail = displayItem(raw)
    if (evidence) {
      const ref = detail.evidence_ref
      check(ref && detail.review_state==='APPROVED')
      const reply = await get('get_evidence',{reference:ref})
      checkScope(reply,snapshot)
      const result = reply.evidence
      if (detail.execution?.task==='owner-agent-v1') check(result.ref==='inline:owner-result.txt')
      check(reply.item_id===ref.item_id && reply.revision===ref.revision &&
        result.revision===ref.submission_revision && result.sha256===ref.sha256 && typeof result.text==='string')
      const bytes = new TextEncoder().encode(result.text)
      check(!result.truncated && !reply.truncated && !/[\uD800-\uDFFF]/u.test(result.text))
      const hash = await crypto.subtle.digest('SHA-256',bytes)
      check(Array.from(new Uint8Array(hash),n=>n.toString(16).padStart(2,'0')).join('')===ref.sha256)
      check(same(snapshot,await get('project_snapshot')))
      if (ticket!==epoch) return
      const simulated=detail.execution?.mode==='simulation' || detail.capability?.demonstrated?.includes('simulation')
      const title=simulated?'Approved simulation result':'Approved result'
      sheet(title,'Submission '+result.revision,
        ...sourceSummary(result.text,simulated),
        node('pre',result.text,'artifact'),
        facts('Verified size',[bytes.length+' bytes · UTF-8']),facts('SHA-256',[result.sha256]),facts('Item revision',[ref.revision]),
        button('Back to item',()=>openOrder(snapshot,item,activity),'source'))
      return
    }
    check(same(snapshot,await get('project_snapshot')))
    if (ticket!==epoch) return
    const title = activity.undispatched && !detail.waiting_on?'Order details':detail.waiting_on?'Waiting on '+detail.waiting_on:'Recorded outcome'
    sheet(title,detail.kind+' · '+detail.status,
      ...progress(detail,activity,true),
      ...(activity.quiet?[]:[ongoing(detail),facts('If you wait',[detail.consequence])]),
      orderScope(detail),
      facts('Item',[detail.item_id]),facts('Item revision',[detail.revision]),
      detail.evidence_ref ? button('View approved result',()=>openOrder(snapshot,item,activity,true),'source')
        : line(activity.undispatched?'No result has been submitted for review.':'No approved evidence available.'),
      button(mode==='press'?'Find in Needs You':'See in The Press',
        ()=>render(mode==='press'?'inbox':'press',reference),'cross'))
  } catch { if (ticket===epoch) unavailable() }
}

async function renderOrder(ticket,press,focus) {
  const {snapshot,item:raw,brief,since,activity} = await orderReads(ticket)
  const item = displayItem(raw)
  if (ticket!==epoch) return
  const {coverage,cutoff} = snapshot
  const policyHold = item.capability || renewalException(authorizationFields(item.authorization))
  const policyOnly = policyHold || resultBlockers.includes(item.reason)
  const waiting = item.waiting_on?'Waiting on '+item.waiting_on:'No pending decision'
  const reason = pickupNotice(item)?.[0] ?? (item.reason?readable(item.reason):readable(item.review_state))
  const row = button([node('span',[node('small',item.kind+' · order version '+item.source_revision),
    node('strong',activity.quiet?'Order details':waiting),node('span',activity.quiet?'View reference':reason,'next')]),
    node('span',item.status,item.waiting_on?'waiting':'')],()=>openOrder(snapshot,raw,activity),'item')
  row.dataset.item = item.item_id
  row.dataset.revision = item.revision
  check(Number.isSafeInteger(item.last_recorded_ms))
  const stamp = new Date(item.last_recorded_ms).toISOString().slice(0,19).replace('T',' ')
  const firstStart = item.execution?.task==='owner-agent-v1' && activity.events.find(e=>e.kind==='running')
  function labelFor(event) {
    if (firstStart && event.kind==='running')
      return event.seq===firstStart.seq?'start requested':'controller update'
    return eventLabel(event.kind,policyOnly || event.mode==='policy')
  }
  const hero = block('hero',block('intro',tag('One order · Creator'),node('h1',press?'The Press':'Needs You')),
    block('stamp',node('strong','Last confirmed · '+labelFor(activity.events.at(-1))),line(stamp+' UTC'),line('Briefing #'+since.seq+' · Current #'+cutoff.seq)))
  const order = node('section',[...progress(item,activity),row,
    ...(activity.quiet?[]:[ongoing(item)]),...(activity.undispatched?[]:[facts('Review',[readable(item.review_state)])]),
    orderScope(item),comparison(item,snapshot)],'stream order')
  if (press && (!item.capability || item.capability.next) && (!item.authorization || authorizationFields(item.authorization).next))
    order.insertBefore(block('brief',node('h3','Order brief'),line(policyHold && !resultBlockers.includes(item.reason)
      ? 'Order version '+item.source_revision+' is '+readable(item.status)+'. Standing policy only. Coverage is limited to this order.'
      : item.reason==='IN_PROGRESS' && item.authorization?.next==='wait'
        ? 'Order version '+item.source_revision+' is claimed. The last confirmed event is shown above. Coverage is limited to this order.'
        : brief.summary)),row)
  const log = block('updates',node('h2','Since the briefing'))
  if (brief.superseded) log.append(line('The previous item revision is superseded.'))
  if (!brief.changes.length) log.append(line('No new events recorded for this order.'))
  for (const event of brief.changes) {
    const label = labelFor(event)
    log.append(line('#'+event.seq+' · '+label+(event.verdict?' · '+readable(event.verdict):'')))
  }
  const receipts = node('details',[node('summary','Activity and receipts · '+activity.events.length)],'receipts')
  for (const event of activity.events) {
    const fields=[]
    for (const [key,label] of [['limit','authorized limit'],['reserved_units','reserved units'],['units','settled units'],['revision','revision']])
      if (Number.isSafeInteger(event[key]) && event[key]>=0) fields.push(label+' '+event[key])
    if (validStamp(event.expires_at_ms)) fields.push('expires '+new Date(event.expires_at_ms).toISOString())
    if (event.verdict) fields.push(readable(event.verdict))
    if (typeof event.sha256==='string' && /^[0-9a-f]{64}$/.test(event.sha256)) fields.push('SHA-256 '+event.sha256)
    const when=validStamp(event.at_ms)?new Date(event.at_ms).toISOString():'Time unknown'
    receipts.append(facts('#'+event.seq+' · '+labelFor(event),[when,...fields]))
  }
  const context = block('stream order',log,receipts,node('h2','Source coverage'),
    facts('Reported',coverage.present.map(readable)),facts('Unknown',coverage.unknown.map(readable)),
    ...(activity.undispatched?[]:[participantGuide()]))
  if (item.capability?.expires_at_ms) {
    const remaining = item.capability.expires_at_ms-Date.now()
    // A past deadline can describe an already expired proof.
    if (!['stale','expired','withdrawn'].includes(item.capability.qualification)) check(remaining>0)
    if (remaining>0) proofTimeout=setTimeout(unavailable,Math.min(remaining,2147483647))
  }
  if (observed(item.listener)) {
    clearTimeout(listenerTimeout)
    listenerTimeout=setTimeout(()=>render(mode),Math.min(item.listener.expires_at_ms-Date.now(),2147483647))
  }
  baseline = since
  view.append(hero,block('streams',order,context))
  if (focus) {
    if (same(focus,snapshot.attention)) row.focus()
    else view.focus()
  }
  return snapshot
}


  let orderHeader, selected, scoped = false
  const chooser = el('select')
  const label = el('label','Work order','order-picker')
  label.append(chooser)
  const choices = new Map()
  chooser.onchange = () => {
    selected = choices.get(chooser.value)?.order
    baseline = scope = undefined
    render(mode)
  }

  const choiceKey = ({project_id,work_order_id}) => project_id+' '+work_order_id
  function setOrders(header) {
    if (disposed || header===orderHeader) return
    orderHeader = header
    if (!scoped && header==null) return // Legacy single, server-bound origin.
    scoped = true
    choices.clear()
    try {
      const data = JSON.parse(header)
      const several = Array.isArray(data)
      const projects = several ? data : [data]
      check(projects.length && new Set(projects.map(p=>p?.project_id)).size===projects.length)
      for (const entry of projects) {
        const {project_id} = entry
        check(text(project_id))
        // Titles are optional and untrusted. They never reach a request.
        const titled = value=>Object.hasOwn(value,'title') ? ['title'] : []
        const many = exact(entry,['project_id','read_orders'])
        check(many || exact(entry,['project_id','read_order_id','read_generation',...titled(entry)]))
        const rows = many ? entry.read_orders : [{work_order_id:entry.read_order_id,generation:entry.read_generation,
          ...(Object.hasOwn(entry,'title')?{title:entry.title}:{})}]
        check(Array.isArray(rows) && (!many || rows.length>=2))
        for (const row of rows) {
          check(exact(row,['work_order_id','generation',...titled(row)]) && text(row.work_order_id) && positive(row.generation))
          const {title,...bound} = row
          check(title===undefined || (text(title) && title.length<=120))
          const order = {project_id,...bound}
          const key = choiceKey(order)
          check(!choices.has(key))
          choices.set(key,{order,label:[...(several?[project_id]:[]),...(title?[title]:[]),
            bound.work_order_id,'generation '+bound.generation].join(' · ')})
        }
      }
    } catch {
      choices.clear()
    }
    if (selected && !same(selected,choices.get(choiceKey(selected))?.order)) {
      selected = baseline = scope = undefined
    }
    chooser.replaceChildren(new Option('Choose an order',''))
    for (const [key,entry] of choices) chooser.add(new Option(entry.label,key))
    chooser.value = selected ? choiceKey(selected) : ''
    chooser.disabled = !choices.size
    surface.insertBefore(label,view)
    if (mode!=='assignments') render(mode)
  }

  function reset() {
    generation++
    clearTimeout(timer)
    view.removeAttribute('aria-busy')
    clear()
  }
  function unavailable() {
    reset()
    if (disposed) return
    view.append(node('h1','View unavailable'),line('Access or the order changed. Select a view to check again.'))
    view.focus()
  }
  async function read(operation,options) {
    const version = generation
    check(!disposed && !document.hidden && session.display==='Owner' && Date.now()<session.expires)
    check(!scoped || selected)
    const response = await fetch('/owner/v1/operator',{
      method:'POST',mode:'same-origin',credentials:'same-origin',cache:'no-store',redirect:'error',
      headers:{'Content-Type':'application/json','X-Personal-Binding':session.binding},
      signal:AbortSignal.timeout(4000),body:JSON.stringify({operation,options,...selected})
    })
    check(!disposed && generation===version)
    if (response.status===401 || response.status===403) onSessionError(response.status)
    check(response.status===200 && /^application\/json(?:;|$)/i.test(response.headers.get('Content-Type')) &&
      /\bno-store\b/i.test(response.headers.get('Cache-Control')))
    const value = await response.json()
    check(!disposed && generation===version && !document.hidden && Date.now()<session.expires)
    if (operation==='project_snapshot') {
      first ??= value
      const binding = [value.project_id,value.work_order_id,value.attention.item_id]
      check(binding.every(text))
      if (scoped) check(value.project_id===selected.project_id && value.work_order_id===selected.work_order_id)
      if (!scope) scope=binding
      // Selection replaces the single creation item with the order's first launch.
      // The old briefing cursor cannot address that new event history.
      // Without a cursor yet, only the first view was interrupted.
      if ((!baseline || (baseline.seq===1 && baseline.item_id===scope[2])) && scope[2]===scope[1] &&
          scope[0]===value.project_id && scope[1]===value.work_order_id && scope[2]!==binding[2] &&
          value.reason!=='NOT_DISPATCHED' && value.coverage.present.includes('launch')) {
        baseline=undefined
        scope=binding
      }
      check(same(scope,binding))
    }
    return value
  }
  // Validate the visible order independently of assignment refresh, including open evidence.
  function watch(version,snapshot) {
    timer = setTimeout(async()=>{
      try {
        const current = await read('project_snapshot',{})
        if (version!==generation) return
        if (!same(current,snapshot)) return render(mode)
        watch(version,snapshot)
      } catch {
        if (version===generation) unavailable()
      }
    },1500)
  }
  async function render(next,focus,again=0) {
    if (disposed) return
    reset()
    mode=next
    for (const tab of nav.children) tab.setAttribute('aria-pressed',String(tab.dataset.tab===mode))
    root.lastChild.replaceWith(mode==='assignments'?assignments:surface)
    if (mode==='assignments') return
    if (scoped && !selected) {
      view.append(node('h1',mode==='press'?'The Press':'Needs You'),
        line(choices.size?'Choose an authorized order to see its current record.':'Order access unavailable.'))
      return
    }
    const version=generation
    const ticket=epoch
    first=undefined
    view.setAttribute('aria-busy','true')
    try {
      const snapshot=await renderOrder(ticket,mode==='press',focus)
      if (version===generation && snapshot) watch(version,snapshot)
    } catch {
      if (version!==generation) return
      // A record that moved between two reads is read again from the start. One that did not move is inconsistent.
      const before=first
      const moved=again<3 && before && await read('project_snapshot',{}).then(now=>!same(now,before),()=>false)
      if (version!==generation) return
      if (moved) return render(next,focus,again+1)
      unavailable()
    } finally {
      if (version===generation) view.removeAttribute('aria-busy')
    }
  }
  for (const [id,label] of [['assignments','Assignments'],['inbox','Needs You'],['press','The Press']]) {
    const tab=button(label,()=>render(id))
    tab.id=id
    tab.dataset.tab=id
    tab.setAttribute('aria-pressed',String(id===mode))
    nav.append(tab)
  }
  dialog.oncancel=event=>{event.preventDefault();closeDetail()}
  return {root,setOrders,destroy(){
    disposed=true
    reset()
    choices.clear()
    selected=baseline=scope=null
    root.replaceChildren()
  }}
}
