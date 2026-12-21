# Private owner workspace

This static client requires Core's dedicated owner origin and a verified upstream identity on every request. Serve only the three UTF-8 files in public through that origin. No frontend build step. Keep the local personal-auth client and the public website separate.

Opening the page checks for an existing session. Only **Open workspace** requests a session. Owners see read-only assignments and any attached feedback. Local administration controls their lifecycle. A direct link selects one assignment, clears its fragment and never falls back to a list on denial. Changing tabs can clear the view. Visible assignment data is checked every 1.5 seconds, with a 4.2 second freshness limit measured from request start and a separate session deadline. Background scheduling may delay browser timers. Core enforces access on the server.

## Optional supervised review

Reviewer access starts disabled. Core verifies the identity, assignment, expiry and active local grant on every request. Only the operator can configure it. This build has no credential input, role selector, HTTP administration or execution functions. The same entry opens a single detail for an authorized reviewer. A copied link does not grant access.

The reviewer may send 1–500 nonblank Unicode characters once. Sending cannot approve or execute anything. A fresh view confirms receipt even when a submission acknowledgement is lost. Unsent drafts are cleared on loss of visibility or authorization, navigation, changes to the assignment or loss of connectivity. The owner can retain feedback after expiry or revocation until the assignment is removed or staged as a fresh version. Suspension keeps the original deadline and response.

**Sign out** ends the workspace session. After confirmation the user can separately sign out across Cloudflare Access applications. That navigation cannot establish when edge revocation completes. An uncertain result requires a session check. No state-changing request is retried automatically.

## Private verification

Use the supplied disposable reviewer-capable lab for both suites. Verify its package digest, isolated working directory, interpreter and commit before running. Keep browser tracing and traffic logging off. From this directory with cached dependencies, Node 24 and Playwright Chromium installed, run in PowerShell with absolute paths and a fresh output directory.

```powershell
npm ci --offline --ignore-scripts --no-audit --no-fund
npm test
node tests/browser.mjs $LabPython $ExtractedLab $PrivateOwnerResults
node tests/browser.mjs $LabPython $ExtractedLab $PrivateReviewerResults reviewer
```

The runner uses private pipes and a new loopback HTTPS lab per width. The Chromium certificate exception is limited to that lab's ephemeral public key. The client never handles assertions. Inspect each suite’s two checks.json files for completion and confirmed disposal. Screenshots contain only synthetic states. The focus refresh check dispatches a focus event. Phone coverage uses touch emulation in desktop Chromium.

Live edge identity, Mac origin, actual device behavior and Access-wide logout remain separate operator checks. Keep the route closed if either layer is unavailable. Never substitute a static host or the local password client.
