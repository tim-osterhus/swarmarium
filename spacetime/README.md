# Swarmarium SpacetimeDB v2.17.0 Experiment

This directory contains the self-contained SpacetimeDB v2.17.0 backend, typed native TypeScript subscriber client, and comparative push-vs-pull benchmark harness for Swarmarium Core v1.0. Baseline SQLite and PostgreSQL behavior (`README.md`, `swarmarium/models.py`, `auth.py`, `http_api.py`, `cli.py`, `client.py`) remains intact.

## Architecture Summary

- **Authority Module (`spacetime/module/`)**: TypeScript SpacetimeDB v2.17.0 module (`"spacetimedb": "2.17.0"`, `"typescript": "5.6.2"`).
  - **Private state only**: All 12 operational tables (`owner_meta`, `seq_counter`, `actors`, `identity_bindings`, `reader_grants`, `work_orders`, `work_checkpoints`, `submissions`, `reviews`, `review_messages`, `audit_events`, `idempotency_records`) are private (`public: false`). Zero actor, order, audit, or receipt tables are exposed publicly.
  - **Owner-gated `gateway` procedure**: `init(ctx)` enrolls the publisher identity in `owner_meta`; every `gateway(op, token_hash, args_json) -> string` call enforces `tx.sender` ownership and executes inside a **single retry-safe `ctx.withTx`** transaction using module server time (`tx.timestamp.toMillis()`).
  - **Opaque JSON precision**: `payload_json` and `test_evidence_json` are stored, hashed, and replayed verbatim as canonical JSON strings so Python arbitrary-precision integers (e.g., `9007199254740993`) are never mangled by JS IEEE-754 floats.
  - **Identity-scoped `my_events` view**: Only public export; built with query-builder `rightSemijoin` over private `reader_grants` and `audit_events` synced atomically inside `withTx`.
- **Python Gateway Store (`swarmarium/spacetime_store.py`)**: Stdlib-only adapter lazily routed from `swarmarium.store.open_store("spacetimedb://127.0.0.1:<port>/<db>")`. Hashes actor tokens to SHA-256 locally (never transmits plaintext actor tokens to SpacetimeDB), sends owner bearer auth via `SWARMARIUM_SPACETIME_TOKEN`, invokes `POST /v1/database/<db>/call/gateway?confirmed=true`, and holds zero shadow authority.
- **Native Client & Evaluator (`spacetime/client/`)**: TypeScript package (`"spacetimedb": "2.17.0"`) built strictly on generated typed bindings (`src/module_bindings/`), implementing the Native Subscription Trace & Security Suite and Comparative Push-vs-Pull Benchmark Runner.

## Pinned Toolchain & Prerequisites

- **Python**: 3.11+ with `pytest>=8.0` (optional `psycopg[binary]>=3.1` or `psycopg2-binary` for live PostgreSQL comparator).
- **Node.js / npm**: Supported Node `v24.22.2` / npm `11.19.1` (matching `spacetimedb@2.17.0` `engines.node: "^22.23.4 || ^24.22.1 || >=26.12.1"` cleanly; exact `"spacetimedb": "2.17.0"` SDK pin unchanged).
- **Pinned SpacetimeDB v2.17.0 Binaries**: `spacetimedb-cli` and `spacetimedb-standalone` version `2.17.0` placed in a local directory **outside** the repository (for example `../spacetime-runtime/engine-2.17.0/`, or configured via `SWARMARIUM_STDB_BIN_DIR`).
- **Isolation Rule**: Never use the default global SpacetimeDB CLI config (`~/.config/spacetime` / `%LOCALAPPDATA%\SpacetimeDB`) or Maincloud. Keep ALL persisted data dirs, ephemeral JWT keypairs, isolated `cli.toml` configs, runtime checkpoints, and logs strictly **outside** the git repository. Never store raw tokens, JWTs, or `.pem` keys in the repo.

## Portable Setup (Linux & Windows)

### 1. Install TypeScript Dependencies (Exact Lockfiles)

```bash
# Linux / macOS Bash (from repository root)
(cd spacetime/module && npm ci)
(cd spacetime/client && npm ci && npm run build)
```

```powershell
# Windows PowerShell 5.1 (from repository root)
Push-Location spacetime\module; npm ci; Pop-Location
Push-Location spacetime\client; npm ci; npm run build; Pop-Location
```

### 2. Generate Ephemeral ES256 P-256 JWT Keys & Start Isolated Standalone Engine

SpacetimeDB v2.17.0 `spacetimedb-standalone start` requires `--jwt-priv-key-path` and `--jwt-pub-key-path` when no global config is used. Generate a disposable P-256 keypair in an external runtime directory (reused across restarts of that instance so minted identities remain valid):

```bash
# Linux / macOS Bash
export STDB_BIN_DIR="$(cd ../spacetime-runtime/engine-2.17.0 && pwd)"
export STDB_RUN_DIR="$(cd .. && pwd)/spacetime-runtime/local-manual"
mkdir -p "$STDB_RUN_DIR/data" "$STDB_RUN_DIR/keys" "$STDB_RUN_DIR/cli-root"

node -e 'const fs=require("fs"),c=require("crypto");const {privateKey,publicKey}=c.generateKeyPairSync("ec",{namedCurve:"prime256v1",publicKeyEncoding:{type:"spki",format:"pem"},privateKeyEncoding:{type:"pkcs8",format:"pem"}});fs.writeFileSync(process.argv[1],privateKey,{mode:0o600});fs.writeFileSync(process.argv[2],publicKey,{mode:0o644});' \
  "$STDB_RUN_DIR/keys/jwt-private.pem" "$STDB_RUN_DIR/keys/jwt-public.pem"

"$STDB_BIN_DIR/spacetimedb-standalone" start \
  --listen-addr 127.0.0.1:3161 \
  --data-dir "$STDB_RUN_DIR/data" \
  --non-interactive \
  --jwt-priv-key-path "$STDB_RUN_DIR/keys/jwt-private.pem" \
  --jwt-pub-key-path "$STDB_RUN_DIR/keys/jwt-public.pem"
```

```powershell
# Windows PowerShell 5.1
$STDB_BIN_DIR = "F:\swarmarium\spacetime-runtime\engine-2.17.0"
$STDB_RUN_DIR = "F:\swarmarium\spacetime-runtime\local-manual"
New-Item -ItemType Directory -Force -Path "$STDB_RUN_DIR\data", "$STDB_RUN_DIR\keys", "$STDB_RUN_DIR\cli-root" | Out-Null

node -e "const fs=require('fs'),c=require('crypto');const {privateKey,publicKey}=c.generateKeyPairSync('ec',{namedCurve:'prime256v1',publicKeyEncoding:{type:'spki',format:'pem'},privateKeyEncoding:{type:'pkcs8',format:'pem'}});fs.writeFileSync(process.argv[1],privateKey);fs.writeFileSync(process.argv[2],publicKey);" `
  "$STDB_RUN_DIR\keys\jwt-private.pem" "$STDB_RUN_DIR\keys\jwt-public.pem"

& "$STDB_BIN_DIR\spacetimedb-standalone.exe" start `
  --listen-addr 127.0.0.1:3161 `
  --data-dir "$STDB_RUN_DIR\data" `
  --non-interactive `
  --jwt-priv-key-path "$STDB_RUN_DIR\keys\jwt-private.pem" `
  --jwt-pub-key-path "$STDB_RUN_DIR\keys\jwt-public.pem"
```

### 3. Mint Disposable Owner Identity into Isolated CLI Config, Build & Publish

In a second shell (keep tokens in memory/environment only — never echo raw tokens to logs or files inside the repo):

```bash
# Linux / macOS Bash (second terminal — self-contained env vars matching terminal 1)
export STDB_BIN_DIR="$(cd ../spacetime-runtime/engine-2.17.0 && pwd)"
export STDB_RUN_DIR="$(cd .. && pwd)/spacetime-runtime/local-manual"
export SWARMARIUM_SPACETIME_TOKEN="$(curl -sf -X POST http://127.0.0.1:3161/v1/identity | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')"

"$STDB_BIN_DIR/spacetimedb-cli" \
  --config-path "$STDB_RUN_DIR/cli.toml" \
  --root-dir "$STDB_RUN_DIR/cli-root" \
  login --token "$SWARMARIUM_SPACETIME_TOKEN" --no-browser

"$STDB_BIN_DIR/spacetimedb-cli" \
  --config-path "$STDB_RUN_DIR/cli.toml" \
  --root-dir "$STDB_RUN_DIR/cli-root" \
  build --module-path ./spacetime/module

# Publish WITHOUT destructive flags (NEVER pass --delete-data / -c / --clear-database!)
"$STDB_BIN_DIR/spacetimedb-cli" \
  --config-path "$STDB_RUN_DIR/cli.toml" \
  --root-dir "$STDB_RUN_DIR/cli-root" \
  publish swarmarium-local \
  --module-path ./spacetime/module \
  --server http://127.0.0.1:3161 \
  --no-config --yes=skip-login,remote
```

```powershell
# Windows PowerShell 5.1 (second terminal — self-contained env vars matching terminal 1)
$STDB_BIN_DIR = "F:\swarmarium\spacetime-runtime\engine-2.17.0"
$STDB_RUN_DIR = "F:\swarmarium\spacetime-runtime\local-manual"
$idObj = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:3161/v1/identity"
$env:SWARMARIUM_SPACETIME_TOKEN = $idObj.token

& "$STDB_BIN_DIR\spacetimedb-cli.exe" `
  --config-path "$STDB_RUN_DIR\cli.toml" `
  --root-dir "$STDB_RUN_DIR\cli-root" `
  login --token $env:SWARMARIUM_SPACETIME_TOKEN --no-browser

& "$STDB_BIN_DIR\spacetimedb-cli.exe" `
  --config-path "$STDB_RUN_DIR\cli.toml" `
  --root-dir "$STDB_RUN_DIR\cli-root" `
  build --module-path .\spacetime\module

# Publish WITHOUT destructive flags (NEVER pass --delete-data / -c / --clear-database!)
& "$STDB_BIN_DIR\spacetimedb-cli.exe" `
  --config-path "$STDB_RUN_DIR\cli.toml" `
  --root-dir "$STDB_RUN_DIR\cli-root" `
  publish swarmarium-local `
  --module-path .\spacetime\module `
  --server http://127.0.0.1:3161 `
  --no-config --yes=skip-login,remote
```

### 4. Seed Test Actors & Start HTTP v1 Gateway

```bash
# Linux / macOS Bash (SWARMARIUM_SPACETIME_TOKEN set in env)
python3 -m swarmarium seed-test-actors --dsn spacetimedb://127.0.0.1:3161/swarmarium-local
python3 -m swarmarium serve --dsn spacetimedb://127.0.0.1:3161/swarmarium-local --host 127.0.0.1 --port 8000
```

```powershell
# Windows PowerShell 5.1 ($env:SWARMARIUM_SPACETIME_TOKEN set in env)
python -m swarmarium seed-test-actors --dsn spacetimedb://127.0.0.1:3161/swarmarium-local
python -m swarmarium serve --dsn spacetimedb://127.0.0.1:3161/swarmarium-local --host 127.0.0.1 --port 8000
```

## Regenerating Typed TypeScript Bindings

Shipped typed bindings live in `spacetime/client/src/module_bindings/` and are generated **without** `--include-private` (verifying zero private tables leak; only `my_events` and `gateway` are emitted):

```bash
# Linux / macOS Bash
"$STDB_BIN_DIR/spacetimedb-cli" \
  --root-dir "$STDB_RUN_DIR/codegen-cli-root" \
  --config-path "$STDB_RUN_DIR/codegen-cli.toml" \
  generate --lang typescript --import-extension js \
  --module-path ./spacetime/module \
  --out-dir ./spacetime/client/src/module_bindings \
  --no-config --yes
```

```powershell
# Windows PowerShell 5.1
& "$STDB_BIN_DIR\spacetimedb-cli.exe" `
  --root-dir "$STDB_RUN_DIR\codegen-cli-root" `
  --config-path "$STDB_RUN_DIR\codegen-cli.toml" `
  generate --lang typescript --import-extension js `
  --module-path .\spacetime\module `
  --out-dir .\spacetime\client\src\module_bindings `
  --no-config --yes
```

## Persistent Engine & Gateway Restart (Zero Destructive Flags)

To restart cleanly while preserving all persisted work orders, audit sequences, actor grants/revocations, and idempotency receipts:

1. Stop `python -m swarmarium serve` cleanly (`SIGTERM` on Linux / `Ctrl+C` or `CTRL_BREAK_EVENT` on Windows).
2. Stop `spacetimedb-standalone` cleanly.
3. Restart `spacetimedb-standalone start` pointing at the **exact same** `--data-dir`, `--jwt-priv-key-path`, and `--jwt-pub-key-path`. **Do NOT re-publish with `--delete-data` / `-c` / `--clear-database` (no publish is required to reload persisted state).**
4. Restart `python -m swarmarium serve --dsn spacetimedb://127.0.0.1:3161/swarmarium-local` with the same `SWARMARIUM_SPACETIME_TOKEN` in the environment.

## Running Automated Verification Suites & Benchmarks

### 1. Full Pytest Parity, Contract, Concurrency, Restart/Backup & Native-Sub Suite

```bash
# Full suite: SQLite + live SpacetimeDB (plus live PG when SWARMARIUM_TEST_PG_DSN is set)
# Override binary/runtime locations if not at ../spacetime-runtime/:
#   SWARMARIUM_STDB_BIN_DIR=/path/to/engine-2.17.0
#   SWARMARIUM_STDB_RUNTIME_DIR=/tmp/swarmarium-stdb-run
python -m pytest -v -rs

# SQLite + PG mock/dialect tests only (skip live SpacetimeDB)
SWARMARIUM_TEST_STDB=0 python -m pytest -v -rs

# Include live PostgreSQL 14+ comparator (requires psycopg or psycopg2)
SWARMARIUM_TEST_PG_DSN="postgresql://user:password@127.0.0.1:5432/swarmarium_test" \
python -m pytest -v -rs
```

On Windows PowerShell 5.1, set `$env:SWARMARIUM_TEST_STDB = "0"` or `$env:SWARMARIUM_TEST_PG_DSN = "..."` before running `python -m pytest -v -rs`.

### 2. Native Subscription Trace & Security Suite (Standalone CLI)

```bash
# Linux / macOS Bash — self-managed isolated run (uses generated bindings in spacetime/client/src/module_bindings/;
# pass --engine-bin, --cli-bin, and --python explicitly on Linux since CLI defaults target Windows .exe binaries)
export STDB_BIN_DIR="$(cd ../spacetime-runtime/engine-2.17.0 && pwd)"
node spacetime/client/dist/trace_suite.js \
  --managed true \
  --engine-bin "$STDB_BIN_DIR/spacetimedb-standalone" \
  --cli-bin "$STDB_BIN_DIR/spacetimedb-cli" \
  --python python3 \
  --stdb-port 3165 \
  --gateway-port 3166 \
  --run-dir ../spacetime-runtime/run-integration/trace-cli \
  --out-json ../spacetime-runtime/evidence/integration/native_trace_standalone.json \
  --out-log ../spacetime-runtime/evidence/integration/native_trace_standalone.log

# Linux / macOS Bash — external live-fixture mode (define SWARMARIUM_SPACETIME_TOKEN in env only, never CLI args)
SWARMARIUM_SPACETIME_TOKEN="<owner-token>" \
node spacetime/client/dist/trace_suite.js \
  --managed false \
  --stdb-url http://127.0.0.1:3161 \
  --stdb-db swarmarium-local \
  --gateway-url http://127.0.0.1:8000 \
  --out-json ../spacetime-runtime/evidence/integration/native_trace_external.json \
  --out-log ../spacetime-runtime/evidence/integration/native_trace_external.log
```

The pytest integration test (`tests/test_spacetime_native_subscriptions.py`) additionally drives `trace_suite.js` in `--managed false --phase pre-restart` / `--phase post-restart` mode around an external standalone + gateway restart managed directly by the pytest fixture.

### 3. Comparative Push-vs-Pull Benchmark Runner

```bash
# Linux / macOS Bash — runs stdb-push + stdb-pull attribution control (records pg-pull skipped when PG DSN is absent;
# pass --engine-bin, --cli-bin, and --python explicitly on Linux since CLI defaults target Windows .exe binaries)
export STDB_BIN_DIR="$(cd ../spacetime-runtime/engine-2.17.0 && pwd)"
node spacetime/client/dist/benchmark_runner.js \
  --engine-bin "$STDB_BIN_DIR/spacetimedb-standalone" \
  --cli-bin "$STDB_BIN_DIR/spacetimedb-cli" \
  --python python3 \
  --stdb-port 3167 \
  --gateway-port 3168 \
  --steady-warmup-orders 3 \
  --steady-orders 15 \
  --burst-workers 4 \
  --burst-warmup-orders-per-worker 1 \
  --burst-orders-per-worker 5 \
  --reconnect-trials 8 \
  --freshness-target-ms 50 \
  --poll-interval-ms 25 \
  --run-dir ../spacetime-runtime/run-integration/bench-run \
  --out-json ../spacetime-runtime/evidence/integration/benchmark_results.json \
  --out-log ../spacetime-runtime/evidence/integration/benchmark_results.log

# Linux / macOS Bash — optional live PostgreSQL 14+ comparator (synchronous_commit=on enforced & verified live;
# pass PGPASSFILE in env to keep DB credentials out of CLI args/URI, and point --python to an env with psycopg)
export STDB_BIN_DIR="$(cd ../spacetime-runtime/engine-2.17.0 && pwd)"
PGPASSFILE=/path/to/pgpass.conf \
node spacetime/client/dist/benchmark_runner.js \
  --engine-bin "$STDB_BIN_DIR/spacetimedb-standalone" \
  --cli-bin "$STDB_BIN_DIR/spacetimedb-cli" \
  --python /path/to/venv/bin/python3 \
  --stdb-port 3167 \
  --gateway-port 3168 \
  --pg-dsn "postgresql://swarmarium_test@127.0.0.1:5432/swarmarium_bench?sslmode=disable" \
  --pg-gateway-port 3169 \
  --run-dir ../spacetime-runtime/run-integration/bench-pg-run \
  --out-json ../spacetime-runtime/evidence/integration/benchmark_with_pg.json \
  --out-log ../spacetime-runtime/evidence/integration/benchmark_with_pg.log
```

See `spacetime/client/USAGE.md` for full CLI flag and metric measurement boundary documentation. In `two_client_steady_state`, `benchmark_runner.js` applies a deterministic untimed pre-dispatch pacing delay (`Math.floor((((stepIndex * 3) % 8) * pollIntervalMs) / 8)`, e.g. `[0, 9, 18, 3, 12, 21, 6, 15]` ms at `--poll-interval-ms 25`) identically across `stdb-push`, `stdb-pull`, and `pg-pull` strictly outside per-transition timers to prevent poll phase-locking, and reports actual achieved freshness per workload via `freshness_slo` (`command_to_visible_ms <= freshness_target_ms` hit count and hit rate).

### 4. Synthetic Transport, Deadline & Duplicate Proof (No Engine or Credentials Required)

After building `spacetime/client/` (`npm ci && npm run build` with supported Node `v24.22.2`), run the self-contained loopback proof script (`spacetime/client/test_synthetic_failures.mjs`) directly from the repository root — requires no SpacetimeDB engine, PostgreSQL server, or credentials, binds ephemeral `127.0.0.1:0` stubs, and writes zero files inside the repo:

```bash
# Linux / macOS Bash (Node v24.22.2)
node spacetime/client/test_synthetic_failures.mjs

# Optional: save structured JSON report strictly outside the repository
node spacetime/client/test_synthetic_failures.mjs \
  --out-json ../spacetime-runtime/synthetic_failures.json
```

```powershell
# Windows PowerShell 5.1 (Node v24.22.2)
node spacetime\client\test_synthetic_failures.mjs

# Optional: save structured JSON report strictly outside the repository
node spacetime\client\test_synthetic_failures.mjs `
  --out-json ..\spacetime-runtime\synthetic_failures.json
```

## Cold Backup/Restore Scope & Custody/Recovery Gaps

`tests/test_spacetime_restart_and_backup.py::test_spacetime_cold_backup_and_restore_probe` verifies a **local offline stopped-engine cold backup and restore** procedure:

1. Commits a complete `create -> claim -> submit -> review(APPROVE)` lifecycle (each with an explicit `idempotency_key`) **before** stopping the engine.
2. Stops `spacetimedb-standalone` via `ManagedSpacetimeServer.stop()`, which records honest shutdown evidence (`StopResult`: `platform`, `method`, `escalated_to_kill`, `returncode`, `process_stopped`). On POSIX, `stop()` sends `SIGTERM` first and escalates to `SIGKILL` (`escalated_to_kill=True`) only on signaling failure or timeout; on Windows, `stop()` sends `CTRL_BREAK_EVENT` to the child process group (`CREATE_NEW_PROCESS_GROUP`, where `spacetimedb-standalone.exe` exits immediately with `0xC000013A` / `STATUS_CONTROL_C_EXIT` without forced-kill escalation) and escalates to Win32 `TerminateProcess` (`method="terminate_process"`, `escalated_to_kill=True`) only on signaling failure or timeout. The test asserts `process_stopped=True` and `escalated_to_kill=False` before copying files.
3. Copies the persisted `data/` directory and matching JWT `keys/` directory strictly outside the repository (confirming zero raw owner-token export), restores into a new directory on a fresh loopback port with **zero publish calls**, and asserts that the pre-copy work order, submission, completed `APPROVE` review, `WORK_ORDER_REVIEWED` audit event, exact pre-copy idempotent receipt replay across all 4 mutations (`replayed=True`, identical status/body including `review`, zero duplicate audit rows), and new post-restore state transitions (`create` + `claim`) advancing the global monotonic audit sequence all succeed intact.

**Remaining Operational Custody & Recovery Gaps (NOT proved by the local cold-copy probe):**

- **No online/hot snapshot or PITR**: The cold-copy probe stops the engine before copying files. It does not prove crash-safe hot snapshots, continuous WAL shipping, or point-in-time recovery (PITR) under live write load.
- **No abrupt crash-consistency proof**: While the probe confirms a stopped-engine copy without forced-kill escalation (`SIGTERM` on POSIX; `CTRL_BREAK_EVENT` on Windows, which exits via `STATUS_CONTROL_C_EXIT` without an engine drain log), recovery after abrupt `SIGKILL`/`TerminateProcess` mid-write, host power loss, or partial filesystem flush is not tested here.
- **JWT key & owner-identity custody**: Because `spacetimedb-standalone` validates owner and subscriber JWTs against `--jwt-pub-key-path`, backups must maintain secure out-of-band custody of the ES256 signing keypair (or implement coordinated key rotation/KMS/HSM integration). Losing the signing key invalidates previously issued tokens unless identities are re-enrolled.
- **No encryption at rest, signed backup integrity, or HA failover**: At-rest encryption, tamper-evident backup checksums/KMS envelopes, multi-node consensus replication, and automated disaster-recovery failover are outside the scope of this single-node standalone experiment.

## Honest Evidence Boundaries & Known Scope Limits

- **Localhost standalone scope & prior cloud probe boundary**: All verification in this repository runs strictly against pinned local loopback `spacetimedb-standalone` v2.17.0 with isolated per-run CLI configs. Any prior external/cloud probes are outside this repository's reproducible local evidence; Maincloud and default CLI accounts are intentionally excluded from all tests and scripts.
- **`my_events` v2.17.0 unrevocation boundary**: Revoking `work:read` or setting `active=false` atomically deletes the actor's private `reader_grants` row inside `withTx`, immediately evicting cached view rows (`onDelete`) and blocking all subsequent events while connected and after reconnect. Re-granting `work:read` re-inserts `reader_grants` and re-materializes the append-only `audit_events` history (including events committed while revoked). If post-unrevoke history suppression is required in production, an explicit grant-epoch filter or per-delivery tombstone must be added to the view schema.
- **PostgreSQL comparator status**: On hosts without a live PostgreSQL 14+ DSN (`SWARMARIUM_TEST_PG_DSN` / `--pg-dsn`) and Python driver (`psycopg`/`psycopg2`), live PostgreSQL pytest cases and `pg-pull` benchmark mode skip cleanly with explicit reasons (while local `PostgresStore` dialect/mock unit tests still run). No PostgreSQL metrics are fabricated, and no cross-engine performance advantage over PostgreSQL is claimed without matched live evidence.
- **Benchmark exchange-shape, connection-reuse, metric & counter-window boundaries**: `stdb-push` (confirmed HTTP gateway write + persistent gzip WebSocket BSATN `my_events` push) and `stdb-pull` (identical confirmed HTTP gateway write + `Connection: close` JSON `GET /v1/audit?after_seq=...` polling) have intentionally different observer transport shapes. In addition, baseline `PostgresStore` opens and closes a database connection per transaction (`swarmarium/store.py`) while `SpacetimeStore` reuses an idle pool of up to 16 loopback HTTP connections (`swarmarium/spacetime_store.py`), so comparative benchmark timings measure the complete application path rather than equalized storage-driver connection pooling. `command_to_visible_ms` measures from command dispatch start until the visible observer update (strictly excluding untimed `steady_state_pacing` pre-dispatch delays and including **only** socket/transport stalls occurring before visibility), whereas `command_rtt_ms` measures the full HTTP round-trip through final response **including all transport retries**. HTTP traffic uses start-window generation-scoped accounting (`attempts_started === requests + transport_retries + failed_attempts + pending_attempts`) where completed-exchange bytes are attributed strictly to their start window (excluding partial failed or still-in-flight socket bytes) and `pending_attempts` counts genuinely in-flight calls started in that window. Post-workload populated HTTP pull authorization probes (`200` authorized rows / `401` invalid token / `403` valid active actor without `work:read`) run strictly after measured windows finish so they add zero samples or bytes to benchmark metrics.
- **Severe-latency & retry co-occurrence interpretation & retry-tag scope**: Stall dominance (`retry_stall_crossover.timing_based_stall_dominated: true`) is flagged strictly from explicit measured co-occurrence (`samples_at_or_above_1000ms_fraction >= 0.5 && (command_transport_retries + observer_transport_retries) > 0`, i.e., `>= 50%` of measured `command_to_visible_ms` samples `>= 1000ms` coinciding with measured command/observer `transport_retries > 0`), where severe latency co-occurring with HTTP transport retries affects the inclusive median and achieved freshness. Co-occurrence alone does **not** establish root-cause attribution or separate host/loopback HTTP transport effects from database-engine latency. Inclusive all-sample `command_to_visible_ms` percentiles remain primary alongside the clearly labeled retry-tag subset `without_command_or_delivery_retry_command_to_visible_ms` (`criterion: "command_transport_retries === 0 && delivering_poll_transport_retries === 0"`, accompanied by `command_or_delivery_retry_tagged_transitions` and `command_or_delivery_retry_tagged_fraction`), which inspects command and delivering-poll retry tags only — it does **not** prove causal absence of earlier stalled empty polls, and in `stdb-push` mode native WS visibility can precede a later command HTTP response retry.
