# Private personal dashboard v1

Local candidate for the Core personal HTTPS lab only. The initial proposal and acceptance matrix remain as historical inputs. Core's docs/personal-api.md at 0de204600c3601e6c2f6d12fa8b1425d2736b3af governs the wire format. The protocol file uses LF for its agreed SHA-256 of 1b11cd79aaa57922fd3080dd60bdc1834040004ab16f8366c9ece77729faf1f8.

Only public/index.html, public/app.js and public/style.css are served. There is no build step or independent server. The client posts to the same origin. Each home authorizes every read and response. The account view is read-only for owners. Local administration stays with Core. The browser has no agent operations, simulated authorization, credentials for workers or persistent client storage.

A fragment selects a single assignment for the initial sign-in. A denial requires an explicit choice to return to the list. The client drops private content on navigation, loss of visibility, logout, loss of connectivity or expiry. Changing tabs can discard an unfinished draft. Every 1.5 seconds a visible view asks for fresh authorization. A 4.2 second watchdog runs from request start, limited by the earliest known expiry. Browser scheduling can delay timers. The server is authoritative even while the browser is suspended. Confirm a lost response through a fresh read. An interrupted logout needs explicit retry.

## Reproduce privately

Use the verified Windows Core 5ad1aa002aa0e49d78424400933a1211d2dc0643 lab and matching LAB.md. Verify Core archive and extraction before running. From this directory with Node 24, cached packages and Playwright Chromium already installed, run the following in PowerShell. The first argument is the private Core handoff directory containing core-5ad1aa0 and venv. Choose a new private output directory.

```powershell
npm ci --offline --ignore-scripts --no-audit --no-fund
npm test
node tests/browser.mjs $CoreHandoff $NewPrivateOutput
```

The browser test creates one disposable lab per viewport through private pipes. Use a normal clean environment with no Playwright debugging, traffic logging, tracing or persistent browser profile. Only the generated loopback certificate receives a Chromium SPKI exception. Do not record the initial control line or login forms. Check cleanup in each checks.json. Only account-masked screenshots of synthetic post-login states are retained. Narrow Chromium coverage does not establish hardware or Safari behavior.

H01–H09 are bounded functional acceptance checks. Independent review and the owner's explicit go-ahead remain required. This candidate carries no participant, release or hosting authorization.
