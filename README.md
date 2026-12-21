# Swarmarium Core v1.0

Swarmarium Core is an authoritative, transactional work-order control plane for multi-agent execution. It uses **Python 3.11+ stdlib only** for local SQLite operation and supports **PostgreSQL 14+** via an optional `psycopg` (v3) or `psycopg2` (v2) driver.

This README covers the current work-order core. The [product v1.0 specification](docs/swarmarium-v1.0.md) includes future release targets. See the [North Star](docs/swarmarium-north-star.txt), [architecture](docs/architecture-decision.md), [roadmap](docs/ROADMAP.md) and [research index](docs/README.md). The [SpacetimeDB experiment](spacetime/README.md) documents the additional backend used in the three-machine pilot.

## Core Guarantees

- **Authoritative Lifecycle**: Strictly enforced transitions (`OPEN -> CLAIMED -> SUBMITTED -> APPROVED | CHANGES_REQUESTED`) backed by transactional storage.
- **Individual Actor Authentication & Authorization**: Bearer tokens are stored exclusively as SHA-256 hashes (verified with `hmac.compare_digest`), and actor permissions are read fresh from the database on every request with zero permission side effects.
- **Lease Fencing & Optimistic Concurrency**: Monotonic `version` and `fence_token` enforcement with server-time lease expiration and safe takeover.
- **Immutable Audit & Artifact Integrity**: Append-only `submissions`, `reviews`, and ordered `audit_events`; reviews bind strictly to exact `submission_revision` and lowercase 64-hex `artifact_sha256`, and submitters cannot review their own submissions.
- **Atomic Idempotency**: Mutating endpoints (`create`, `claim`, `checkpoint`, `submit`, `review`) support `Idempotency-Key` with canonical payload + target hashing. Replays return the exact original permitted receipt after fresh authentication and permission checks; mismatched payloads/targets fail with `409 Conflict`. All mutation retries must reuse the same `Idempotency-Key` to receive replay protection; keyless calls do not receive replay protection (explicit-key contract, no automatic retries).
- **Strict JSON Input**: Request bodies and CLI JSON flags reject duplicate object keys, non-finite or unroundtrippable JSON number literals, and lone UTF-16 surrogates; pass precise measurements or evidence values as JSON strings.

## Requirements

- Python **3.11+** (no third-party runtime dependencies for SQLite)
- SQLite **3.35+** (bundled with Python 3.11+; required for SQLite `RETURNING` support)
- `pytest>=8.0` for running the test suite
- Optional for PostgreSQL: `psycopg[binary]>=3.1` (or `psycopg2-binary`)

## Private owner setup

For a new project, follow the [owner installation and device pairing guide](docs/owner-setup.md). The setup creates one SQLite project per private directory. New invitations last 20 minutes by default. A device request stays pending until the local owner verifies and approves the exact fingerprint. Worker credentials default to 24 hours. See [restricted peer onboarding](docs/peer-onboarding.md) for protected files, explicit renewal limits and the hybrid SSH profile. The CLI and MCP accept a worker credential file. Keep owner files and device keys outside the worker's environment.

[Contributor budgets](docs/budgets.md) are an opt-in Step 4 feature for owner-managed SQLite. Reserve contributed units under a live lease or a named review assignment. Governed orders support ordered fallback, a local file check with recoverable receipts, checkpoint continuation and mandatory review deferral. The ledger does not dispatch model calls.

Use the [session and harness guide](docs/harnesses.md) to publish an explicit capability profile, inspect recent sessions, diagnose a connection or configure an opt-in Codex CLI pickup notice.

## Local SQLite Quickstart & CLI Walkthrough

Run directly from the repository root with `python -m swarmarium` (no global install required):

### 1. Seed Disposable Local Test Actors

> **Warning**: `seed-test-actors` provisions deterministic disposable tokens (`creator-1`, `worker-a`, `worker-b`, `reviewer-1`, `dual-1`, `reader-1`) strictly for local development and automated tests. Never use these tokens in production.

```bash
python -m swarmarium seed-test-actors --dsn ./swarmarium.db
```

Supported `--dsn` values: plain SQLite paths, `:memory:`, `sqlite:///abs/path` (POSIX), `sqlite:///C:/abs/path` (Windows), `sqlite://./rel.db` (relative; SQLite URI credentials are rejected), and `postgresql://` / `postgres://` URIs. Relative SQLite paths and URIs resolve against the startup working directory and remain pinned to that absolute path for the store instance lifetime (use an explicit absolute path or URI for cross-directory or cross-process restarts).

### 2. Start the Local HTTP v1 Server

```bash
python -m swarmarium serve --dsn ./swarmarium.db --host 127.0.0.1 --port 8000
```

Once bound and ready, `serve` emits a single JSON readiness line on `stdout` (including the bound port when `--port 0` is used) and logs HTTP requests to `stderr` (suppressible with `--quiet`).

### 3. Run a Full Lifecycle Trace via CLI

In a second terminal (Linux/macOS Bash):

```bash
export SWARMARIUM_URL="http://127.0.0.1:8000"

# Health check (unauthenticated)
python -m swarmarium health

# Verify creator identity
python -m swarmarium me --token swarm-test-creator-1

# 1. Creator creates a work order (with Idempotency-Key)
python -m swarmarium create \
  --token swarm-test-creator-1 \
  --title "Verify ledger invariants" \
  --description "Run end-to-end verification" \
  --payload '{"priority":"high"}' \
  --idempotency-key demo-create-1

# 2. Worker pulls available work orders
python -m swarmarium pull --token swarm-test-worker-a --available

# Replace <WO_ID> with work_order.work_order_id from step 1:
# 3. Worker claims the work order (version 1 -> version 2, fence_token 1)
python -m swarmarium claim <WO_ID> \
  --token swarm-test-worker-a \
  --expected-version 1 \
  --lease-seconds 300 \
  --idempotency-key demo-claim-1

# 4. Worker submits artifact & test evidence (version 2 -> version 3, revision 1)
python -m swarmarium submit <WO_ID> \
  --token swarm-test-worker-a \
  --expected-version 2 \
  --fence-token 1 \
  --artifact-ref "git://commit/abc123" \
  --artifact-sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
  --test-evidence '{"pytest":"passed","tests":42}' \
  --idempotency-key demo-submit-1

# 5. Independent reviewer approves the exact revision & SHA-256 (version 3 -> version 4)
python -m swarmarium review <WO_ID> \
  --token swarm-test-reviewer-1 \
  --expected-version 3 \
  --submission-revision 1 \
  --artifact-sha256 "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" \
  --verdict APPROVE \
  --notes "Verified clean" \
  --idempotency-key demo-review-1

# 6. Inspect durable state and ordered audit trail
python -m swarmarium get <WO_ID> --token swarm-test-reader-1
python -m swarmarium audit --work-order-id <WO_ID> --token swarm-test-reader-1
```

On Windows PowerShell, set `$env:SWARMARIUM_URL = "http://127.0.0.1:8000"`. Note that Windows PowerShell 5.1 strips unescaped inner double quotes passed to native executables, so escape inner quotes (e.g. `--payload '{\"priority\":\"high\"}'`); PowerShell 7.3+ and Bash accept `'{"priority":"high"}'` directly.

### Verify a Local Artifact

Set `WORK_ORDER_ID` to the work order ID and `SWARMARIUM_TOKEN` to a bearer token with `work:read` permission. Use `SWARMARIUM_URL` or `--url` to select the gateway.

```bash
python -m swarmarium verify "$WORK_ORDER_ID" ./artifact.patch
```

`verify` reads the latest submission for that work order and computes the SHA-256 of the local file's exact bytes. A match exits zero and prints JSON with `work_order_id`, `submission_revision`, `artifact_sha256`, and `matches: true` on stdout. A mismatch, unreadable file, missing submission, or failed gateway read exits nonzero and prints a JSON error on stderr. The command only reads the local file and work order.

## Addressed review delivery

Use the same submit command with `--reviewer-actor-id reviewer-1` to request review. The optional `--context-ref` can identify a pinned procedure or other retained evidence. The submitter needs read and submit access. Choose a different active actor with read and review access. Addressing a notification grants no permissions and leaves the existing independent review policy intact. Omitting the recipient preserves the original workflow.

```bash
# Reviewer uses their own token, with SWARMARIUM_URL set to the project's gateway.
python -m swarmarium inbox --after-seq 0 --limit 100
# After the receiving client has inspected the request, use its message_id.
python -m swarmarium receipt "$MESSAGE_ID" --stage OBSERVED
python -m swarmarium receipt "$MESSAGE_ID" --stage ACKNOWLEDGED
# Run verify on the retained artifact, then use the existing review command
# with the current version and the exact revision and digest from the request.
python -m swarmarium verify "$WORK_ORDER_ID" "$ARTIFACT"

# Submitter uses their own token to inspect delivery and collect the decision.
python -m swarmarium inbox --sent
python -m swarmarium inbox
```

- **Commit and retry.** The authority stores one addressed `REVIEW_REQUEST` in the submission transaction. Reviewing that revision delivers one `REVIEW_COMPLETED` with the actual verdict back to its submitter. Reuse the same idempotency key and payload after a lost submit or review reply. Changing the address or context changes the request.
- **Reconnect.** `GET /v1/inbox?after_seq=0&limit=100&sent=false` returns up to 500 authorized messages in increasing order. Save `next_after_seq` separately per project, actor and direction after durably handling the page. Redelivery is safe to deduplicate by project and message ID. The cursor tracks new messages. To refresh acknowledgments or status on older messages, reread those pages. Restart at zero after a grant change. Pulling never marks a message seen or wakes an agent.
- **Immediate pickup.** On SQLite, `pickup(wait_seconds=0)` requests `GET /v1/inbox/pending` with no query parameters. It returns up to 100 visible unacknowledged messages in order, including observed items and completions. Sparse batches can contain more pending items than one history page. Normal schema initialization adds a partial index over pending messages. Opening an older database without initialization keeps the same results but can require a scan. The client falls back to history only on HTTP 404 with code `NOT_FOUND`. This adds one probe for older servers, PostgreSQL and SpacetimeDB. Old clients keep using history.
- **Positive waits.** Positive `wait_seconds` retains history pagination, the per-call cursor, reconnect retries and the existing deadline. This avoids a probe on every poll against unsupported backends. The immediate lookup improvement applies only to zero-wait pickup. Revisit polling separately with a deadline and compatibility benchmark.
- **Receipts.** `POST /v1/inbox/{message_id}/receipt` accepts `{"stage":"OBSERVED"}` or `{"stage":"ACKNOWLEDGED"}` from the recipient. Acknowledgment includes observation. Repeats preserve the first timestamps, keyed by recipient, message and stage. Omit `Idempotency-Key` for this operation. A receipt reports what the client attests to. It leaves the work order and its audit version unchanged.
- **Act safely.** Only act on a `PENDING` request after rechecking the current submission. Older messages can be `COMPLETED` or `SUPERSEDED`. A context reference is private to the request's participants. Ordinary work-order readers can still see submission evidence and the artifact reference. Keep credentials out of both. Retain and transfer the actual bytes separately.

SQLite and PostgreSQL initialize the additional table on normal schema setup. Rebuild and publish the current [SpacetimeDB module](spacetime/README.md) before using addressed delivery. Restarting an existing database alone does not update its module. Existing submissions have no retroactive messages.

## Portable workspace recovery

A worker can save a small, explicit selection from a repository, an ICM-style workspace or a shared part of a vault. Start with a short map and just the files required for the next step. Nothing follows note links or scans a directory. Check the contents for secrets and choose the recipients before saving. The gateway stores these bytes in the project's private database. No public file service is required.

For example, while holding a live claim, prepare `progress.json` alongside a project map, a procedure and an intermediate result. Use UTF-8. Pin the procedure revision and include any completed or uncertain external actions. Optional fields include `unresolved` and `rejected`.

```json
{
  "objective": "Verify a recorded replay",
  "criteria": "Match both events in order and preserve the review stop",
  "procedure": "review.md v1",
  "stage": "Inputs verified",
  "completed": "Captured two verified events",
  "next_action": "Build the replay and compare it to events.json",
  "review_stop": "Submit the result to reviewer-1 for independent review",
  "effects": [{"reference": "pilot/verified-events", "status": "completed"}]
}
```

With `SWARMARIUM_URL` and the current actor's `SWARMARIUM_TOKEN` set privately, substitute the actual order, version and fence. The example starts with worker-a at version 2. Use a new operation key for each new mutation.

```sh
python -m swarmarium checkpoint "$ORDER" --expected-version 2 --fence-token 1 \
  --idempotency-key save-inputs-1 --root . --entrypoint MAP.md \
  --file review.md --file events.json --progress-file progress.json \
  --successor-actor-id worker-b --reviewer-actor-id reviewer-1

# On worker-b, under its own credential, inspect the order and pinned inputs.
python -m swarmarium get "$ORDER"
python -m swarmarium recover "$ORDER" --version 3 --output inspected

# Only after expiry, if authorized and version 3 is still current.
python -m swarmarium claim "$ORDER" --expected-version 3 --lease-seconds 300 --idempotency-key takeover-1
python -m swarmarium resume "$ORDER" --output resumed
```

- `POST /v1/work-orders/{id}/checkpoints` requires an operation key, read and submit grants, the active claim, its fence and the expected version. A successful save advances the version once and leaves the lease unchanged. Retry identical requests with the original key. Only the manifest digest goes into the audit event.
- `GET /v1/work-orders/{id}/checkpoints` reads the latest selection. Pin a version with `?version=3`. The author and any separately named successor and reviewer must retain their applicable grants. `recover` checks the file and manifest hashes. Omit `--output` for a summary. Restoring requires a new directory and never executes a file. For patches use exact Git blobs from the named base. A Windows checkout or archive may change line endings.
- `pull --available` reports lease availability. Check the assignment and authorized checkpoint separately before taking over. `resume` checks the latest checkpoint, worker identity, live lease and intervening versions. An unknown effect blocks continuation until reconciled. Never repeat a completed effect. Recheck version and fence on every protected write. No credential or spending authority moves with the files.
- Use forward-slash relative paths. The map counts toward 128 files, 512 KiB total original bytes and 768 KiB of canonical manifest JSON. For a larger artifact, list the approved retrieval route, length, digest and access requirements in a small file. The owner supplies those bytes separately. Stop if unavailable. For an included submission use a reference such as `checkpoint:5:demo.json`. Give the reviewer access to that exact snapshot and verify the bytes independently before deciding. A reference alone cannot prove retrieval.

### MCP and companion skill

For a protected worker, run `python -m pip install ".[peer,mcp]"` from this checkout. After [owner approval](docs/peer-onboarding.md#verify-approve-or-decline), follow the [stdio configuration](docs/native-codex.md#configure-native-pickup). Forward the exact paired `SWARMARIUM_URL` and absolute paths `SWARMARIUM_TOKEN_FILE` and `SWARMARIUM_WORKER_WRAP_FILE`. Keep the device credential and device wrapping key outside the harness. Check the active actor and exact permissions with `me` before `pickup`. Legacy plaintext credentials need only the `mcp` extra. Use one scoped actor per server. Connect the [companion skill](skills/swarmarium/SKILL.md) to the agent in its own harness. The base CLI and SQLite authority can run without MCP.

MCP exposes discovery, claims, checkpoint inspection and publication, file reads, resumption checks, submission, inbox receipts, evidence, independent review and audit through the same HTTP client. The server accepts manifest data and returns authorized bytes. The host controls local file access. Use the CLI for explicit packaging or extraction. Neither client wakes a sleeping agent, provisions accounts, reserves a provider quota or runs recovered code automatically. See the [recovery acceptance test](docs/swarmarium-v1.0.md#fresh-agent-acceptance-test).

## Running the Automated Test Suite

### Local SQLite + Postgres Dialect/Mock Tests

```bash
python -m pytest -v -rs
```

When `SWARMARIUM_TEST_PG_DSN` is unset (or no PostgreSQL driver is installed locally), the live PostgreSQL parametrized test cases skip cleanly with an explicit reason while all SQLite invariant tests, real localhost HTTP/CLI E2E restart tests, and local `PostgresStore` mock/dialect unit tests execute in full.

### Targeted Repeatable Verification Traces

Run individual invariant traces (against SQLite locally, or against both SQLite and live PostgreSQL when `SWARMARIUM_TEST_PG_DSN` is set):

```bash
# R1: Cross-order pending commit / commit-ordered audit cursor regression
python -m pytest -v -rs -k test_audit_cursor_never_skips_pending_cross_order_commit

# R2: Coherent multi-query read snapshot across concurrent submit & review
python -m pytest -v -rs -k test_get_work_order_snapshot_coherent_across_concurrent_submit_and_review

# Restart durability & idempotency replay across server stop/restart
python -m pytest -v -rs -k "restart_durability or idempotency_replay"

# Authorization, distinct-reviewer & live revoked-permission replay trace
python -m pytest -v -rs -k "revoked_replay or permission_side_effects"

# Local always-on PostgresStore dialect/mock unit suite (write lock + read snapshot + 23505 recovery)
python -m pytest -v -rs -k postgres_store
```

### Live PostgreSQL verification

Run the store invariants, commit-order and read-snapshot regressions and localhost HTTP/CLI suite against a disposable PostgreSQL 14+ instance. Verify the target Linux environment separately before deployment.

1. Install a PostgreSQL Python driver in your test environment:

```bash
pip install "psycopg[binary]>=3.1"
# or: pip install psycopg2-binary
```

2. Point `SWARMARIUM_TEST_PG_DSN` to a disposable PostgreSQL database (`postgresql://` or `postgres://` URI) where the user has `CREATE` privilege on the database:

```bash
export SWARMARIUM_TEST_PG_DSN="postgresql://user:password@127.0.0.1:5432/swarmarium_test"
python -m pytest -v -rs
```

Each PostgreSQL test creates an isolated disposable schema (`swarmarium_test_<uuid12>`), passes `?options=-csearch_path%3D<schema>` to both in-process `PostgresStore` instances and `python -m swarmarium` subprocesses (`seed-test-actors`, `serve`), and tears it down unconditionally with `DROP SCHEMA IF EXISTS "<schema>" CASCADE`.

## Current core scope and known gaps

- **Transport.** A managed SQLite project defaults to HTTP on loopback. It can use an owner-provided TLS certificate and key on loopback or a private IPv4 interface. Clients sending credentials require loopback or verified HTTPS. Public ingress, rate limiting and multi-tenant isolation remain outside this pilot.
- **Owner administration.** Only the local installation owner can authorize new pairings and revoke grants. The managed SQLite gateway accepts pending requests and approved device renewals. The approval and decline commands run only on the owner host. Existing unmanaged SQLite, PostgreSQL and SpacetimeDB installations retain their original actor provisioning.
- **SQLite vs. PostgreSQL Concurrency & Snapshots**:
  - SQLite runs in `WAL` mode with `BEGIN IMMEDIATE` write serialization and `BEGIN` snapshot reads suitable for single-host dogfooding.
  - PostgreSQL write transactions run under `SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE` and acquire a schema-scoped transaction advisory lock (`SELECT pg_advisory_xact_lock(<namespace>, hashtext(COALESCE(current_schema(), '')))`) before reading actors/idempotency/orders or allocating `BIGSERIAL` audit sequences (with `SELECT ... FOR UPDATE` defense-in-depth), guaranteeing commit-ordered audit cursors across work orders without leaking session lock state on pooled connections.
  - PostgreSQL read transactions (`get_work_order`, `list_work_orders`, `list_audit_events`, `authenticate`, `health_check`) run under `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY` for consistent MVCC snapshots across multi-query reads without acquiring or blocking on the write advisory lock.
- **Test coverage.** The merged Step 3 revision passed 173 tests on Windows with SQLite, PostgreSQL and SpacetimeDB enabled. See the [delivery pilot](docs/ROADMAP.md#2-deliver-messages-and-completions-reliably) for the separate Linux and MacBook checks.
