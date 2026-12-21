# Personal dashboard v1 · private local review

Core base bb16bc59de998baaccbe5e7cfbad740468369937. Web baseline dd47a3010ecf95c0b48310e9412abe697fda1a67, proposal 5e9d70051937e8190b505156477a2cec68c275ed. This contract accepts the Web projection and test plan H01–H09. Local disposable installations only. No outside participants.

## Browser contract

One HTTPS origin on a random loopback port. The entry is / or /#<locator>. Drop the fragment before rendering. Treat the locator as opaque, never a credential. A denied link stays unavailable without automatic directory fallback. Serve only index.html, app.js and style.css from the reviewed Web build. No inline code, external assets, dynamic HTML from server values, frames, browser persistence or service workers.

All operations use same-origin POST /personal/v1/<operation>, Content-Type application/json, credentials same-origin, no-store. No query string. Exact JSON object shapes only. No role, home address, worker token or identity override. Responses are JSON with Cache-Control: no-store. Bad versions and unknown operations return 404 unavailable. The server requires the configured Host and Origin. A secure host-only HttpOnly SameSite=Strict cookie carries the opaque session. Never read it in JS. login and session return a second, session-specific binding. Pass it in X-Personal-Binding on view, respond and logout. Keep it only in memory. Do not log or store passwords, cookies or bindings in evidence.

| Operation | Exact request | 200 response |
|---|---|---|
| login | {"username":"rill","password":"<local password>"} | {"state":"connected","binding":"<opaque>","display":"Rill","expires":1800000000000} |
| session | {} | same as login, without rotation or renewal |
| view | {} or {"locator":"<locator>"} | {"state":"ready","assignments":[...]} |
| respond | {"locator":"<locator>","version":1,"action":"feedback","text":"Check the return path."} | {"state":"recorded"} |
| logout | {} | {"state":"signed-out"} |

Each login creates a fresh session and invalidates the previous cookie's session on success. Clear old content on account change. A new document may bootstrap once via session. An old tab must not silently adopt a different binding. A 401 clears its state. Explicit login can reconnect. A successful logout invalidates this session across tabs. An uncertain logout requires explicit confirmation before showing success. Never automatically replay writes. Clear during navigation, visibility loss, offline events, denial or failed freshness. Reject late results by sequence and session. Recheck visible content at least every 2 seconds, including when returning from history. Clear by 4.5 seconds without fresh authorization in an active tab, even if a fetch hangs. Clear at known expiry too. The server always rechecks.

## Exact assignment shape

```json
{"locator":"f9b0baa9000000000000000000000001","project":"Quartz","brief":"Check the return path.","criterion":"Can the summary be reached?","role":"reviewer","expires":1800000000000,"version":1,"actions":["feedback"],"response":null}
```

Locators are 32 lowercase hex. Times are Unix milliseconds. Every assignment has exactly these nine keys. The authorized list can be empty. A direct view returns a list of one or 404. Version is a positive integer. A content revision advances it and resets the response. Removal or regrant retires the locator. No prior response follows a new grant.

- reviewer gets criterion text and feedback. Send 1–500 nonblank characters of plain text.
- guest gets criterion null and acknowledge. Send text equal to the empty string.
- owner gets criterion text or null and actions []. Only explicitly bound home owners see these projections. Administration stays local, outside HTTP. expires is the grant deadline or null for owner.
- After one response actions is [] and response is exactly {"action":"feedback","text":"Check the return path."} or {"action":"acknowledge","text":""}. The version stays fixed. Re-read after a write. A response is human input only, with no approval or execution effect.

## Errors

The sole key is state, e.g. {"state":"unavailable"}. No partial results, redirects, discovery metadata or diagnostic text. Check status as well as state.

| HTTP | state | Meaning |
|---|---|---|
| 400 | invalid | invalid keys, types or text |
| 401 | signed-out | invalid credentials, session, expiry or binding |
| 403 | refused | origin, header or action not allowed on an accessible record |
| 404 | unavailable | missing, removed, expired or unrelated locator, unknown version or operation |
| 409 | stale | wrong version for an accessible record |
| 409 | duplicate | response already recorded for that version, even if identical |
| 429 | limited | too many login attempts |
| 503 | disconnected | required home or authentication store unavailable |

For an allowed locator check version, verb, then prior response. Missing or unauthorized locators fail before action or version checks. Unrelated home outage never causes discovery. Resolve an uncertain response with a fresh view. No worker API is mounted here. Launch controls and generated synthetic credentials are operator-only and travel separately from this protocol.
