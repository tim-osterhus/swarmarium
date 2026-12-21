# Private personal dashboard verification

This optional Core path is for a supervised, disposable integration review. The existing agent gateway, peer enrollment, CLI and MCP paths do not accept human sessions. They retain their existing permissions and lifetimes. The [v1 browser contract](personal-api.md) is separate.

## Trust and scope

A trusted local operator initializes an otherwise empty identity database and creates local people. The directory assigns a random stable ID independent of the username. The project owner controls the local installation files. Only that operator can bind a home or publish, revise, remove and regrant an assignment. The HTTP surface has no administration, registration or recovery endpoint. Do not register an existing installation for this review.

A user signs in with an actual local password. Argon2id checks the verifier. The server uses a dummy verifier for unknown names and allows at most eight failed attempts in the preceding minute across this local installation. This small pilot limit can temporarily deny other sign-ins. A successful login rotates the opaque session. SQLite stores its digest, subject, separate browser binding and absolute expiry. Logout deletes that session. Other browsers have separate sessions. An idle or disconnected browser cannot extend its deadline. Keep credentials and bindings out of logs.

One local service can open multiple explicitly registered SQLite project homes, one per project. The directory indexes subject and locator for routing. It holds no brief or feedback. The service checks the actual installation, project, local owner and trusted issuer in the selected database. A missing database stays missing. An inaccessible authorized home fails the aggregate read. Unassigned homes are never consulted. A reader supplied with another person's address has no route or authority.

Each home publishes an explicit brief and optional criterion tied to one real work order and its exact version. It checks the current subject, grant, expiry and work version on reads and responses. The human never receives the order payload or a worker credential. A local owner can view their own curated assignments but cannot respond through this UI. Only one recipient per assignment is supported in this slice. Guest acknowledgement and reviewer feedback have no effect on execution, resource reservation, artifact approval, merge or delivery. A human response is keyed by order and assignment version. A revision clears the current response. Removing or replacing access also rotates the locator. Prior records remain in the local audit history.

The directory lock serializes session changes and local administration. The project transaction checks permission and commits a response and its audit event together. The directory access log records successful and refused operations. The home keeps assignment, access and response events separately from worker audit events. Read and change logs contain subject IDs, times and operations, not passwords or session cookies. A missing response from the server is an unknown outcome. Read current state before deciding what to do next.

## Reproduce with synthetic data only

Use Python 3.11 in a fresh environment in the private candidate checkout. Install `python -m pip install ".[personal,dev]"`, then run `python -B -m pytest -q tests/test_personal.py`. The test module requires the personal extra. An import skip does not count as a pass.

Run `python -B -m tests.personal_roundtrip <reviewed-static-directory>` for a portable HTTPS check. It verifies the three served asset digests, signs in four people, tests disconnect-safe authority state across two restart cycles and reports cleanup. This exercises the HTTP interface. The separate Web browser suite exercises the UI.

Both runners start `python -B -m tests.personal_lab <reviewed-static-directory>` with private parent pipes. The directory contains only index.html, app.js and style.css. The test parent keeps one startup message with random passwords in memory. Never run this command as a public service, redirect the startup message to a log or copy it to another machine. Use a fresh Chromium profile with just the ephemeral certificate's SPKI pin. The lab binds to 127.0.0.1 on an OS-assigned port under a unique .localhost hostname. No system trust changes are needed.

The lab creates three separate home databases and four assignments. An ephemeral synthetic writer creates the underlying work orders, then its device and worker are revoked before login. The first project has two distinct recipients. The second exposes a third assignment only to the first owner's account. The last has a separate owner outside the four sign-ins. Verify each account, cross-link results, stale and duplicate responses, actual expiry, grants and denial after removal, disconnect, reconnect and restart. Inspect the home counts and ensure worker effects remain zero. Send the stop command and verify the removal acknowledgement and zero exit status. Closing the input pipe triggers teardown too.

## Limits and review gate

The independent security boundary here is the local operator and protected OS storage. The three project databases share a process and host. This does not test remote federation or isolation from a malicious OS owner. Directory and home files have separate commits. An interrupted admin update can leave a stale routing index. Home checks still enforce current access. Stop the lab and rebuild fresh disposable state if its records disagree. No recovery of a production identity directory, cross-host atomicity, MFA, hostile-load resilience, public TLS endpoint or durable operational deployment is qualified. Client clearing cannot retract information already seen.

Keep outreach, enrollment, participant credentials and Phase B participation on hold until integrated verification, independent review and explicit owner authorization. A browser pass only qualifies the exact pinned synthetic combination.

Implementation references include [Argon2id guidance](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html), [session cookie scope](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) and [Flask host and response controls](https://flask.palletsprojects.com/en/stable/web-security/).
