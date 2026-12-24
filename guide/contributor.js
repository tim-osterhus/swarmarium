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
