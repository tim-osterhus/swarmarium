const locator = value => typeof value === 'string' && /^[a-f0-9]{32}$/.test(value)
const text = value => typeof value === 'string' && value.trim().length > 0
const exact = (value, fields) => value !== null && typeof value === 'object' &&
  !Array.isArray(value) && Object.keys(value).length === fields.length &&
  fields.every(field => Object.hasOwn(value, field))

function assignment(row) {
  return exact(row, ['locator','project','brief','criterion','version','role','actions','response','expires']) &&
    locator(row.locator) && text(row.project) && text(row.brief) && text(row.criterion) &&
    Number.isSafeInteger(row.version) && row.version > 0 && row.role === 'owner' &&
    Array.isArray(row.actions) && !row.actions.length && row.response === null && row.expires === null
}

export function validReply(op, status, body, target = null) {
  if (status !== 200) {
    const expected = {401:'signed-out',403:'refused',503:'disconnected',404:'unavailable'}[status]
    return !!expected && (status !== 404 || (op === 'view' && locator(target))) &&
      exact(body,['state']) && body.state === expected
  }
  if (op === 'start' || op === 'session') {
    return exact(body,['state','display','binding','expires']) && body.state === 'connected' &&
      body.display === 'Owner' && typeof body.binding === 'string' && /^[0-9a-f]{64}$/.test(body.binding) &&
      Number.isSafeInteger(body.expires) && body.expires > 0
  }
  if (op === 'logout') return exact(body,['state']) && body.state === 'signed-out'
  if (op !== 'view' || !exact(body,['state','assignments']) || body.state !== 'ready') return false
  const rows = body.assignments
  return Array.isArray(rows) && rows.every(assignment) &&
    new Set(rows.map(row => row.locator)).size === rows.length &&
    (target === null || (rows.length === 1 && rows[0].locator === target))
}

export async function request(op, session, target = null) {
  const headers = {'Content-Type':'application/json'}
  if (op === 'view' || op === 'logout') headers['X-Personal-Binding'] = session.binding
  try {
    const response = await fetch('/owner/v1/' + op,{
      method:'POST', mode:'same-origin', credentials:'same-origin', cache:'no-store',
      redirect:'error', headers, signal:AbortSignal.timeout(4000),
      body:JSON.stringify(op === 'view' && target ? {locator:target} : {})
    })
    const body = await response.json()
    if (/^application\/json(?:;|$)/i.test(response.headers.get('content-type')) &&
        /\bno-store\b/i.test(response.headers.get('cache-control')) &&
        validReply(op,response.status,body,target)) return {status:response.status,body}
  } catch {
    // Network loss, a redirected challenge or an invalid reply leaves no usable projection.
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

function assignments(rows, direct, navigate) {
  if (!rows.length) return panel('No assignments yet',
    'Add your first assignment in the local administration tools. It will appear here automatically.',[],
    'Owner workspace')
  if (direct) {
    const [row] = rows
    const section = el('section',null,'detail panel')
    const top = el('div',null,'top')
    top.append(button('All assignments',()=>navigate(null)),el('span','Revision '+row.version,'revision'))
    section.append(top,el('h1',row.project),el('h2','Assignment'),el('p',row.brief),
      el('h2','Review question'),el('p',row.criterion))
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
  let mode = 'check'

  // Invalidate outstanding reads before changing any private DOM or session.
  function clear(next) {
    ++revision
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
      'Open a read-only session to see your assignments. Each session lasts up to 15 minutes.',
      [button('Open workspace',()=>connect('start'),'primary')],'Owner access'))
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
    if (previous && previous.binding !== body.binding) return pause('changed',false)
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

  function navigate(next) {
    target = next
    const id = clear('view')
    const active = session
    let applied = 0, sequence = 0, snapshot
    const signOut = () => button('Sign out',logout)
    const unavailable = () => {
      clear('missing')
      tabs.postMessage('clear')
      show(panel('Assignment unavailable','Check the link or return to your assignments.',
        [button('All assignments',()=>navigate(null)),signOut()]))
    }
    if (target === false) return unavailable()
    show(panel('Checking access…'))

    function watch(started) {
      clearTimeout(deadlineTimer)
      const deadline = Math.min(active.expires,started + 4200)
      deadlineTimer = setTimeout(()=>{
        if (revision !== id) return
        if (deadline === active.expires) failed(401)
        else pause('error')
      }, Math.max(0,deadline-Date.now()))
    }
    async function refresh() {
      const serial = ++sequence
      const started = Date.now()
      const {status,body} = await request('view',active,next)
      if (revision !== id || document.hidden || serial <= applied) return
      applied = serial
      if (Date.now() >= active.expires) return failed(401)
      if (status === 404) return unavailable()
      if (status !== 200) return failed(status)
      if (Date.now() >= started+4200) return pause('error')
      watch(started)
      const current = JSON.stringify(body.assignments)
      if (current === snapshot) return
      snapshot = current
      account.replaceChildren(el('span',active.display),signOut())
      show(assignments(body.assignments, next !== null,navigate))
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
    if (document.hidden || ['start','session','logout','out','changed'].includes(mode)) return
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
