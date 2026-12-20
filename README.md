# Swarmarium Core v1.0

Swarmarium Core is an authoritative, transactional work-order control plane for multi-agent execution. It uses **Python 3.11+ stdlib only** for local SQLite operation and supports **PostgreSQL 14+** via an optional `psycopg` (v3) or `psycopg2` (v2) driver.

This README covers the current work-order core. The [product v1.0 specification](docs/swarmarium-v1.0.md) includes future release targets. See the [North Star](docs/swarmarium-north-star.txt), [architecture](docs/architecture-decision.md), [roadmap](docs/ROADMAP.md) and [research index](docs/README.md). The [SpacetimeDB experiment](spacetime/README.md) documents the additional backend used in the three-machine pilot.

## Core Guarantees

- **Authoritative Lifecycle**: Strictly enforced transitions (`OPEN -> CLAIMED -> SUBMITTED -> APPROVED | CHANGES_REQUESTED`) backed by transactional storage.
- **Individual Actor Authentication & Authorization**: Bearer tokens are stored exclusively as SHA-256 hashes (verified with `hmac.compare_digest`), and actor permissions are read fresh from the database on every request with zero permission side effects.
- **Lease Fencing & Optimistic Concurrency**: Monotonic `version` and `fence_token` enforcement with server-time lease expiration and safe takeover.
- **Immutable Audit & Artifact Integrity**: Append-only `submissions`, `reviews`, and ordered `audit_events`; reviews bind strictly to exact `submission_revision` and lowercase 64-hex `artifact_sha256`, and submitters cannot review their own submissions.
- **Atomic Idempotency**: Mutating endpoints (`create`, `claim`, `submit`, `review`) support `Idempotency-Key` with canonical payload + target hashing. Replays return the exact original permitted receipt after fresh authentication and permission checks; mismatched payloads/targets fail with `409 Conflict`. All mutation retries must reuse the same `Idempotency-Key` to receive replay protection; keyless calls do not receive replay protection (explicit-key contract, no automatic retries).
- **Strict JSON Input**: Request bodies and CLI JSON flags reject duplicate object keys, non-finite or unroundtrippable JSON number literals, and lone UTF-16 surrogates; pass precise measurements or evidence values as JSON strings.

## Requirements

- Python **3.11+** (no third-party runtime dependencies for SQLite)
- SQLite **3.35+** (bundled with Python 3.11+; required for SQLite `RETURNING` support)
- `pytest>=8.0` for running the test suite
- Optional for PostgreSQL: `psycopg[binary]>=3.1` (or `psycopg2-binary`)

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
- **Receipts.** `POST /v1/inbox/{message_id}/receipt` accepts `{"stage":"OBSERVED"}` or `{"stage":"ACKNOWLEDGED"}` from the recipient. Acknowledgment includes observation. Repeats preserve the first timestamps, keyed by recipient, message and stage. Omit `Idempotency-Key` for this operation. A receipt reports what the client attests to. It leaves the work order and its audit version unchanged.
- **Act safely.** Only act on a `PENDING` request after rechecking the current submission. Older messages can be `COMPLETED` or `SUPERSEDED`. A context reference is private to the request's participants. Ordinary work-order readers can still see submission evidence and the artifact reference. Keep credentials out of both. Retain and transfer the actual bytes separately.

SQLite and PostgreSQL initialize the additional table on normal schema setup. Rebuild and publish the current [SpacetimeDB module](spacetime/README.md) before using addressed delivery. Restarting an existing database alone does not update its module. Existing submissions have no retroactive messages.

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

- **Localhost HTTP Transport**: The built-in server speaks plain HTTP (`ThreadingHTTPServer`) intended for localhost dogfooding or placement behind a TLS-terminating reverse proxy. TLS, rate limiting, and multi-tenant network isolation are outside the current local server.
- **Out-of-Band Actor Provisioning**: There is intentionally no HTTP endpoint to create, modify, or revoke actors/permissions; actor lifecycle management is store-level / CLI-seeded only.
- **SQLite vs. PostgreSQL Concurrency & Snapshots**:
  - SQLite runs in `WAL` mode with `BEGIN IMMEDIATE` write serialization and `BEGIN` snapshot reads suitable for single-host dogfooding.
  - PostgreSQL write transactions run under `SET TRANSACTION ISOLATION LEVEL READ COMMITTED READ WRITE` and acquire a schema-scoped transaction advisory lock (`SELECT pg_advisory_xact_lock(<namespace>, hashtext(COALESCE(current_schema(), '')))`) before reading actors/idempotency/orders or allocating `BIGSERIAL` audit sequences (with `SELECT ... FOR UPDATE` defense-in-depth), guaranteeing commit-ordered audit cursors across work orders without leaking session lock state on pooled connections.
  - PostgreSQL read transactions (`get_work_order`, `list_work_orders`, `list_audit_events`, `authenticate`, `health_check`) run under `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY` for consistent MVCC snapshots across multi-query reads without acquiring or blocking on the write advisory lock.
- **Test coverage.** The review inbox passed 87 tests on Windows with SQLite, PostgreSQL and SpacetimeDB enabled. See the [delivery pilot](docs/ROADMAP.md#2-deliver-messages-and-completions-reliably) for the separate Linux and MacBook checks.
