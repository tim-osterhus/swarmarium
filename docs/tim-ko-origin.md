# Private operator origin on macOS

Use this as the owner-only baseline. The [optional supervised reviewer procedure](tim-ko-supervised-review.md) covers the separate off-by-default extension, including upgrades from Stage 1. No reviewer is needed for owner-only operation.

This is a separate deployment candidate. The reviewed local password application stays local. The hosted route reads one dedicated operator inventory, initially empty. Each item belongs to its one local account. There is no connection to a work-order database, participant directory, execution service or personal data source. No record from any other workspace is discovered, imported or shared. Removing and adding creates a new locator. Only a local operator can do either.

## Identity and routing gates for Manager

Keep the route closed until independent review of the exact combined pins and approval to roll out. Do not send any assertion, cookie, code, account identifier, real address, secret or private screen in a receipt.

1. Verify the intended team and self-hosted Access application for exactly `tim-ko.swarmarium.com` including every path. Use one explicit verified owner email, only [one-time PIN](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/) as an allowed sign-in method, require that login method in policy, and deny everyone else. No service, wildcard, bypass, alternate host or unprotected path. Check existing organization sessions cannot satisfy this rule through another method. Disable edge caching, transformation, script injection, analytics and request capture for this app. Check the whole application before exposing the origin.
2. Independently verify and pin the HTTPS team issuer without trailing slash, the single application AUD tag (64 lowercase hex), exact verified email and the matching canonical lowercase UUID `sub` on the Mac. Verify the subject using trusted Access administration or the owner's authenticated and verified [application identity](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/application-token/). A denied placeholder behind Access may be used for initial identity verification before attaching this origin. Do not trust an unverified token or select the first visitor. If the exact binding is unknown, stop with the route closed. Re-enrollment can change the subject. There is no automatic rebind.
3. Use a dedicated Tunnel with only this hostname, HTTP origin `http://127.0.0.1:8789`, [HTTP Host Header](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/origin-parameters/) exactly `tim-ko.swarmarium.com` and a deny catch-all. Keep connector credentials separate. Use connector Access enforcement as defense in depth. Validate no alternate routes. Keep the app on a trusted single-user Mac. HTTP is confined to loopback. TLS ends at Cloudflare. Local machine compromise, privileged processes and a hostile edge are outside this trust boundary.
4. Cloudflare supplies the [signed assertion](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/) on every request. PyJWT uses only the pinned issuer's HTTPS certs endpoint and its matching RSA key, with a five-minute JWKS cache and a four-second fetch timeout. Missing keys fail closed. Only RS256, a header with alg and kid (optional typ must be JWT), app payload, exact issuer, one AUD, subject, verified identity email and valid integer iat, nbf and exp are accepted. Cloudflare documents the email as IdP-verified. The app also rejects an explicit false email_verified and service identity markers. OTP is enforced by the Access policy. The application assertion alone does not attest the login method. No forwarded client information, email header, worker token or password is trusted. An expired or invalid assertion cannot use a local session.
5. Verify the clock and system trust store for the Python 3.11 interpreter before starting. Require working outbound TLS to the pinned public keys. Do not disable certificate checks. Issued bearer tokens can remain valid cryptographically until expiry. Disable the local account immediately on suspected compromise and close the route, then revoke at Access. Local disable deletes every session. Re-enable also starts fresh.

## Build and independent review

Use CPython 3.11. The Mac handoff includes an immutable zipapp, pinned binary dependencies for Apple silicon and the plist renderer. From a clean private repository with both reviewed objects, rebuild with `python3.11 -I -B examples/tim-ko/build.py "$CORE" "$WEB" /private/new/origin.pyz` and compare SHA-256. Each input is a full commit ID. The builder reads two Python modules and three static blobs with Git. The entry point and package marker are fixed. No local files, fixtures, credentials or agent package enter the zipapp. The optional `owner` extra provides development dependencies. The deployable entry is the zipapp with the matching UI.

In a fresh private checkout install `.[owner,personal,dev]` into an isolated environment for tests only. Run `python -B -m pytest -q tests/test_owner_origin.py tests/test_personal.py`. Check there were no skips. For browser validation run Web's tests against `tests.owner_lab` with isolated profiles. Only the lab injects ephemeral assertions on loopback. The Windows checks use a real SQLite store, a real Waitress listener, synthetic signing keys and a stub for the cert fetch. Check macOS filesystem modes, startup and the live boundary separately. Never point Tunnel at a test runner.

## Local preparation by Manager after review

Verify the private handoff digest from the Core thread before extracting into a new owner-only location. Do not reuse an existing deployment or overlay a venv. Work from the verified `release` directory. The steps below require native arm64 CPython 3.11 and a trusted local filesystem without inherited access for others. Use a physical absolute path. Keep the application, state, backups and private input outside sync folders. Inspect ACLs with `ls -lde`. Stop on unexpected entries. No root or global packages.

```sh
set -eu
umask 077
BASE="$HOME/Library/Application Support/Swarmarium-tim-ko"
REL="$(pwd -P)"
STATE="$BASE/state"
mkdir -m 700 "$BASE"
python3.11 -I -c 'import platform,sys; assert platform.machine()=="arm64" and sys.version_info[:2]==(3,11)'
python3.11 -I -m venv "$BASE/venv"
PY="$BASE/venv/bin/python3.11"
"$PY" -I -m pip --isolated --disable-pip-version-check install --no-index --require-hashes --find-links "$REL/wheels" -r "$REL/requirements.txt"
"$PY" -I -m pip --disable-pip-version-check check
owner() { "$PY" -I -B "$REL/origin.pyz" "$STATE" "$@"; }
```

Initialize from a local private pipe. This example reads the four values without echo, command history or a config file. Use a local terminal with a controlling TTY and no session recording. Do not paste assertions. Use only disposable values in a separate temporary workspace during review. The init command refuses an existing state directory.

```sh
"$PY" -I -c 'import getpass,json;print(json.dumps({k:getpass.getpass(k+" ") for k in ("issuer","audience","email","subject")}))' | owner init
owner status
ls -lde "$BASE" "$STATE" "$STATE/owner.sqlite"
```

Expect disabled, zero sessions and zero locators. Require directories 0700 and the database 0600. No inherited access for other users. The non-root service checks the state directory and file owner and modes, rejects links, and never recreates missing state. Check loopback port 8789 and launch label are unused. Refuse an existing plist, job or listener. Keep the route detached while testing.

```sh
LABEL=com.swarmarium.tim-ko.origin
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"
test ! -e "$PLIST"
mkdir -p "$HOME/Library/LaunchAgents"
(set -C; "$PY" -I -B "$REL/agent.py" "$REL" "$STATE" > "$PLIST")
plutil -lint "$PLIST"
launchctl bootstrap "$DOMAIN" "$PLIST"
launchctl print "$DOMAIN/$LABEL" >/dev/null
```

This per-user LaunchAgent starts at login and restarts the service after exit. Keep the operator signed in. It cannot serve during sleep, shutdown, or logout. Output is discarded. Inspect process status locally. Wait for startup and confirm only 127.0.0.1 listens. With the expected Host but no assertion, verify HTTP 403 and no sensitive content on both the page and an asset, even with spoofed forwarding or email headers. A signed disposable integration test must independently verify positive access. Never log raw requests. Do not install synthetic credentials into the real workspace.

```sh
lsof -nP -iTCP:8789 -sTCP:LISTEN
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' -H 'Host: tim-ko.swarmarium.com' http://127.0.0.1:8789/
```

Only after the release gate, explicit Access checks and exact account binding, use `owner enable` and attach the one protected route. Confirm unauthenticated traffic reaches Access only. Confirm Tim can complete OTP and explicitly open an empty dashboard. Session inspection cannot sign in. Start rotates the presented local cookie, bound to the configured account and limited to 15 minutes or assertion expiry, whichever is earlier. Views and logout require the fresh binding. Confirm a restart preserves state and valid sessions without extending expiry. Check a separate browser without Access, denied other identities using disposable fixtures, disabled owner, missing and expired assertions, reconnect, two tabs, Back and logout. Never provision another identity for this check.

If needed in a disposable workspace, administer one fictional item locally. The add result has its locator. Removal is immediate for subsequent reads. The local audit retains event names and times. SQLite deletion is not forensic erasure. A client may retain already displayed content.

```sh
printf '%s\n' '{"project":"Glass Orchard","brief":"Reopen a basket.","criterion":"Is Home available?"}' | owner add
owner status
printf '{"locator":"%s"}\n' "$LOCATOR" | owner remove
```

Local logout deletes the current browser session. The separately labeled [Access logout](https://developers.cloudflare.com/cloudflare-one/access-controls/access-settings/session-management/) goes to `/cdn-cgi/access/logout` at the edge and affects other Access applications too. Expect propagation time. Verify independently before assuming revocation. Never force this wider action as part of a test without operator consent. Do not redirect automatically to the protected route. A new session always requires explicit start.

## Stop and rollback

Detach the dedicated route first, run `owner disable`, confirm disabled and zero sessions, then `launchctl bootout "$DOMAIN/$LABEL"`. Verify the job and listener are gone. Retire just this plist from LaunchAgents before the next login. Keep state private. For any future restored backup, disable and purge sessions again before reconnecting. No prior hosted version is approved as a fallback. Never substitute the password app, a worker gateway, a fixture or an unprotected port. Failure at any gate keeps the route closed. Report only build identifiers, sanitized outcomes, scope and remaining gates.
