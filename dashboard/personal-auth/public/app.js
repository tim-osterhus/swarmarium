const locatorPattern = /^[0-9a-f]{32}$/
const validLocator = value => typeof value === 'string' && locatorPattern.test(value)
const positive = value => Number.isSafeInteger(value) && value > 0
const string = value => typeof value === 'string'
const exact = (value, fields) => value !== null && typeof value === 'object' &&
  !Array.isArray(value) && Object.keys(value).length === fields.length &&
  fields.every(field => Object.hasOwn(value, field))

export const validFeedback = text => string(text) && !!text.trim() && [...text].length <= 500

function validAssignment(row) {
  if (!exact(row, ['locator','project','brief','criterion','role','expires','version','actions','response']) ||
      !validLocator(row.locator) || !string(row.project) || !string(row.brief) ||
      !positive(row.version) || !Array.isArray(row.actions)) return false
  const {role, criterion, expires, actions, response} = row
  const owner = role === 'owner'
  if (owner) {
    if (expires !== null || (criterion !== null && !string(criterion))) return false
  } else if (!positive(expires) || !(
    (role === 'reviewer' && string(criterion)) || (role === 'guest' && criterion === null)
  )) return false
  const action = role === 'guest' ? 'acknowledge' : 'feedback'
  if (response === null) return owner ? !actions.length : actions.length === 1 && actions[0] === action
  if (actions.length || !exact(response, ['action','text'])) return false
  if (owner) return (response.action === 'acknowledge' && response.text === '') ||
    (response.action === 'feedback' && validFeedback(response.text))
  return response.action === action &&
    (action === 'feedback' ? validFeedback(response.text) : response.text === '')
}

const errors = {
  400:['invalid'], 401:['signed-out'], 403:['refused'], 404:['unavailable'],
  409:['stale','duplicate'], 429:['limited'], 503:['disconnected']
}

export function validReply(operation, status, body, locator = null) {
  if (status !== 200) return exact(body, ['state']) && errors[status]?.includes(body.state) === true
  switch (operation) {
    case 'login':
    case 'session':
      return exact(body, ['state','binding','display','expires']) && body.state === 'connected' &&
        string(body.binding) && !!body.binding && string(body.display) && positive(body.expires)
    case 'view': {
      if (!exact(body, ['state','assignments']) || body.state !== 'ready') return false
      const rows = body.assignments
      return Array.isArray(rows) && rows.every(validAssignment) &&
        new Set(rows.map(row => row.locator)).size === rows.length &&
        (locator === null || (rows.length === 1 && rows[0].locator === locator))
    }
    case 'respond':
      return exact(body, ['state']) && body.state === 'recorded'
    case 'logout':
      return exact(body, ['state']) && body.state === 'signed-out'
    default:
      return false
  }
}

export async function post(operation, payload, binding) {
  const headers = {'Content-Type':'application/json'}
  if (binding) headers['X-Personal-Binding'] = binding
  try {
    const response = await fetch('/personal/v1/' + operation, {
      method:'POST', credentials:'same-origin', mode:'same-origin', cache:'no-store',
      redirect:'error', signal:AbortSignal.timeout(4200), headers, body:JSON.stringify(payload)
    })
    const body = await response.json()
    if (/^application\/json(?:;|$)/i.test(response.headers.get('Content-Type')) &&
        /\bno-store\b/i.test(response.headers.get('Cache-Control')) &&
        validReply(operation, response.status, body, payload.locator)) {
      return {status:response.status, body}
    }
  } catch {
    // Transport errors and invalid replies never retain an earlier projection.
  }
  return {status:0, body:{state:'disconnected'}}
}

function element(tag, text, className) {
  const node = document.createElement(tag)
  if (text !== undefined) node.textContent = text
  if (className) node.className = className
  return node
}

function button(label, click, className) {
  const node = element('button', label, className)
  node.type = 'button'
  node.addEventListener('click', click)
  return node
}

export function signInForm(message, login) {
  const form = document.querySelector('#entry').content.firstElementChild.cloneNode(true)
  form.querySelector('.warning').textContent = message
  form.querySelector('form').onsubmit = event => {
    event.preventDefault()
    const username = form.querySelector('#username').value
    const password = form.querySelector('#password').value
    event.target.reset()
    login({username, password})
  }
  return form
}

function roleLabel(row) {
  return {owner:'Owner · Read only',reviewer:'Reviewer',guest:'Guest'}[row.role]
}

function responseForm(row, submit) {
  const form = element('form')
  form.autocomplete = 'off'
  const feedback = row.actions[0] === 'feedback'
  const input = element('textarea')
  if (feedback) {
    const label = element('label', 'Your feedback')
    input.required = true
    input.spellcheck = false
    input.oninput = () => input.setCustomValidity('')
    label.append(input)
    form.append(label)
  }
  form.append(element('p', feedback ? 'Use up to 500 characters. Feedback does not approve work.' :
    'Acknowledge receipt to let the owner know you’ve seen this assignment.'))
  const actions = element('div', undefined, 'buttons')
  actions.append(element('button', feedback ? 'Send feedback' : 'Acknowledge receipt', 'primary'))
  form.append(actions)
  form.onsubmit = event => {
    event.preventDefault()
    if (feedback && !validFeedback(input.value)) {
      input.setCustomValidity('Enter 1 to 500 characters of feedback.')
      input.reportValidity()
      return
    }
    submit({locator:row.locator, version:row.version, action:row.actions[0], text:input.value})
  }
  return form
}

export function projection(rows, direct, open, submit) {
  const section = element('section')
  if (rows.length !== 1) {
    section.append(element('h1', 'Your assignments'))
    if (!rows.length) section.append(element('p', 'You have no active assignments.'))
    const list = element('div', undefined, 'list')
    for (const row of rows) {
      const item = button('', () => open(row.locator), 'assignment')
      const info = element('span', undefined, 'info')
      info.append(element('strong', row.project), element('span', row.brief, 'summary'))
      const arrow = element('span', '→', 'arrow')
      arrow.setAttribute('aria-hidden','true')
      item.append(info, element('span', roleLabel(row), 'meta'), arrow)
      list.append(item)
    }
    if (rows.length) section.append(list)
    return section
  }
  const [row] = rows
  section.className = 'detail'
  if (direct) section.append(button('← Your assignments', () => open(null), 'back'))
  const heading = element('div', undefined, 'heading')
  heading.append(element('h1', row.project))
  const panel = element('div', undefined, 'panel')
  const top = element('div', undefined, 'top')
  top.append(element('span', roleLabel(row), 'eyebrow'), element('span', 'Revision ' + row.version, 'meta'))
  panel.append(top, element('h2', 'Assignment'), element('p', row.brief, 'brief'))
  if (row.criterion !== null) panel.append(element('h3', 'Review question'), element('p', row.criterion))
  if (row.response) {
    const answer = element('div', undefined, 'answer')
    const feedback = row.response.action === 'feedback'
    answer.append(element('h3', feedback ? 'Feedback recorded' : 'Receipt acknowledged'))
    if (feedback) answer.append(element('p', row.response.text))
    panel.append(answer)
  } else if (row.actions.length) panel.append(responseForm(row, submit))
  else panel.append(element('p', 'No response recorded.'))
  section.append(heading, panel)
  return section
}

export function freshness(started, sessionExpiry, rows) {
  let deadline = Math.min(started + 4200, sessionExpiry)
  for (const row of rows) if (row.expires !== null) deadline = Math.min(deadline, row.expires)
  return deadline
}

// Every navigation, session change and write discards outstanding reads.
// A newer completed observation supersedes a slower one within the same view.
export function readSequence() {
  let next = 0, applied = 0
  return () => {
    const serial = ++next
    return () => {
      if (serial <= applied) return false
      applied = serial
      return true
    }
  }
}

function start() {
  const main = document.querySelector('#main')
  const account = document.querySelector('#account')
  if (location.protocol !== 'https:') {
    main.textContent = 'Secure connection required'
    document.body.hidden = false
    return
  }
  const channel = new BroadcastChannel('personal-v1-clear')
  let identity, epoch = 0, interval, timeout, target = fragment()
  let loggingOut = false, outcomeUnknown = false

  function fragment() {
    const hash = location.hash.slice(1)
    history.replaceState(null,'','/')
    return hash ? (validLocator(hash) ? hash : false) : null
  }

  function clear() {
    ++epoch
    clearInterval(interval)
    clearTimeout(timeout)
    main.replaceChildren()
    account.replaceChildren()
    return epoch
  }

  function display(node) {
    main.replaceChildren(node)
    main.focus({preventScroll:true})
    window.scrollTo(0,0)
  }

  function gate(title, message, ...buttons) {
    clear()
    const panel = element('section', undefined, 'gate')
    panel.append(element('h1', title))
    if (message) panel.append(element('p', message))
    if (buttons.length) {
      const actions = element('div', undefined, 'buttons')
      actions.append(...buttons)
      panel.append(actions)
    }
    display(panel)
    return epoch
  }

  function entry(message = '') {
    // Preserve an anonymous forwarded link only through its first sign-in.
    if (identity) target = null
    clear()
    identity = null
    loggingOut = outcomeUnknown = false
    if (!document.hidden) display(signInForm(message, credentials => authenticate(credentials)))
  }

  async function authenticate(credentials) {
    const id = gate(credentials ? 'Signing in…' : 'Checking access…')
    const {status,body} = await post(credentials ? 'login' : 'session', credentials ?? {})
    if (credentials && (status === 200 || !status)) channel.postMessage('clear')
    if (epoch !== id) return
    if (status === 200 && body.expires > Date.now()) {
      identity = body
      return open(target)
    }
    if (status === 401) return entry(credentials ? 'Sign-in failed. Check your details.' : '')
    entry(status === 429 ? 'Too many attempts. Try again later.' : 'Could not verify access. Sign in to retry.')
  }

  const signOut = () => button('Sign out', logout)
  const directory = () => button('Your assignments', () => open(null))

  function disconnected() {
    if (loggingOut) {
      gate('Sign-out unconfirmed', 'Your session may still be active. Reconnect and retry.',
        button('Retry sign-out', logout, 'primary'))
    } else if (identity) {
      gate(outcomeUnknown ? 'Response unconfirmed' : 'Connection lost',
        outcomeUnknown ? 'Check the assignment before trying again.' : 'Reconnect to check your access.',
        button('Check again', () => open(target), 'primary'), signOut())
    } else entry('Connection lost. Reconnect and sign in.')
  }

  async function logout() {
    target = null
    loggingOut = true
    const id = gate('Signing out…')
    channel.postMessage('clear')
    const {status} = await post('logout', {}, identity.binding)
    if (epoch !== id) return
    if (status === 200) return entry('You’re signed out.')
    if (status === 401) return entry('This session is no longer available.')
    disconnected()
  }

  function denied() {
    outcomeUnknown = false
    gate('Assignment unavailable', 'Check the link or return to your assignments.', directory(), signOut())
  }

  async function submit(payload) {
    outcomeUnknown = true
    const id = gate('Sending response…')
    const {status,body} = await post('respond', payload, identity.binding)
    if (epoch !== id) return
    if (status === 401) return entry('Sign in again to check your response.')
    if (status === 404 || status === 403) return denied()
    if (status === 200 || status === 409) {
      outcomeUnknown = false
      return open(target, body.state === 'stale' ? 'The assignment changed. Review the new revision.' : '')
    }
    if (status === 400) {
      outcomeUnknown = false
      return open(target, 'The response was invalid. Review the assignment and try again.')
    }
    disconnected()
  }

  function open(locator, message = '') {
    target = locator
    if (target === false) return denied()
    if (!navigator.onLine) return disconnected()
    const id = gate('Checking access…')
    const session = identity
    const sequence = readSequence()
    let previous
    function watch(deadline, grantDue = false) {
      clearTimeout(timeout)
      timeout = setTimeout(() => {
        if (epoch !== id) return
        if (deadline === session.expires) entry('Session expired. Sign in again.')
        else if (grantDue) open(locator)
        else disconnected()
      }, Math.max(0,deadline - Date.now()))
    }
    async function refresh() {
      const current = sequence()
      const started = Date.now()
      const {status,body} = await post('view', locator ? {locator} : {}, session.binding)
      if (id !== epoch || identity !== session || document.hidden || !current()) return
      if (status === 401 || Date.now() >= session.expires) return entry('Session ended. Sign in again.')
      if (status === 404 || status === 403) return denied()
      if (status !== 200) return disconnected()
      const rows = body.assignments
      const deadline = freshness(started, session.expires, rows)
      if (deadline <= Date.now()) return disconnected()
      watch(deadline, rows.some(row => row.expires === deadline))
      const snapshot = JSON.stringify(rows)
      if (snapshot === previous) return
      previous = snapshot
      outcomeUnknown = false
      account.replaceChildren(element('span', session.display), signOut())
      const content = projection(rows, locator !== null, open, submit)
      if (message) {
        content.prepend(element('p', message, 'warning'))
        message = ''
      }
      display(content)
    }
    watch(freshness(Date.now(), session.expires, []))
    interval = setInterval(refresh, 1500)
    refresh()
  }

  function resume() {
    if (document.hidden) return clear()
    if (loggingOut || !navigator.onLine) return disconnected()
    if (identity) open(target)
    else entry()
  }
  channel.onmessage = () => {
    target = null
    entry('Session changed. Sign in again.')
  }
  window.addEventListener('pagehide', clear)
  window.addEventListener('pageshow', event => { if (event.persisted) resume() })
  window.addEventListener('popstate', () => { if (!location.hash) resume() })
  window.addEventListener('hashchange', () => {
    if (!location.hash) return
    target = fragment()
    resume()
  })
  window.addEventListener('offline', disconnected)
  document.addEventListener('visibilitychange', resume)
  document.body.hidden = false
  if (!document.hidden) authenticate()
}

if (typeof document !== 'undefined' && document.querySelector('#main')) start()
