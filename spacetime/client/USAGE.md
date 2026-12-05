# Swarmarium Native SpacetimeDB v2.17.0 Client, Trace Suite & Comparative Benchmark

This package implements the native TypeScript SpacetimeDB subscriber client built strictly on generated typed bindings (`src/module_bindings/`), the **Native Subscription Trace & Security Suite**, and the **Comparative Push-vs-Pull Benchmark Runner** for Swarmarium.

## Toolchain & Exact Pinning

- **SpacetimeDB CLI / Standalone Engine**: pinned `2.17.0` (`spacetimedb-cli`, `spacetimedb-standalone`)
- **SpacetimeDB TypeScript SDK**: exact pin `"spacetimedb": "2.17.0"` in `package.json` with committed `package-lock.json`
- **TypeScript**: exact pin `"typescript": "5.9.3"`, `"@types/node": "24.19.4"`
- **Runtime verified on**: Node.js `v24.22.2`, npm `11.19.1` (matching `spacetimedb@2.17.0` `engines.node: "^22.23.4 || ^24.22.1 || >=26.12.1"` with zero `EBADENGINE` warning; uses Node 24's native `WebSocket` and `fetch`).

## Install & Build

```bash
cd spacetime/client
npm ci
npm run build
```

## Regenerating Typed Bindings (No Private Tables)

Typed bindings in `src/module_bindings/` are generated strictly **without** `--include-private` using an isolated CLI config (never default CLI account or Maincloud):

```powershell
# Windows PowerShell 5.1 (substitute path to pinned spacetimedb-cli on Linux/macOS)
& 'F:\swarmarium\spacetime-runtime\engine-2.17.0\spacetimedb-cli.exe' `
  --root-dir 'F:\swarmarium\spacetime-runtime\run-client\codegen-cli-root' `
  --config-path 'F:\swarmarium\spacetime-runtime\run-client\codegen-cli.toml' `
  generate --lang typescript --import-extension js `
  --module-path 'F:\swarmarium\spacetime\spacetime\module' `
  --out-dir 'F:\swarmarium\spacetime\spacetime\client\src\module_bindings' `
  --no-config --yes
```

Verify that `src/module_bindings/index.ts` exposes ONLY `myEvents` (`my_events` view) in `tablesSchema` and `gateway` in `proceduresSchema` (zero private tables).

## CLI Entrypoints

### 1. Ad-Hoc Native Subscriber (`npm run subscribe`)

Subscribes to `my_events` (optionally from cursor `--after-seq`) using the generated `DbConnection` bindings. Pass the subscriber token exclusively via environment variable `SWARMARIUM_SUBSCRIBER_TOKEN` (never CLI args).

```bash
SWARMARIUM_SUBSCRIBER_TOKEN="<token>" \
node dist/cli.js \
  --stdb-url http://127.0.0.1:3141 \
  --stdb-db swarmarium-client-eval \
  --after-seq 0 \
  --confirmed-reads true
```

### 2. Native Subscription Trace & Security Suite (`npm run trace`)

Proves against a live loopback `spacetimedb-standalone` + Swarmarium HTTP v1 gateway:
1. **Two-client native trace**: two distinct authorized subscriber identities receiving a live 4-step `create -> claim -> submit -> review` lifecycle on `my_events` with exact parity against `/v1/work-orders/{id}/audit`, zero loss, zero duplicates.
2. **Same-identity reconnect + explicit cursor + snapshot-only negative control**: disconnects subscriber at `last_seen_seq = S1`, executes 3 real intervening transitions (`S1+1..S2`), reconnects with the **same** identity token (`SELECT * FROM my_events WHERE seq > S1`), verifies exact cursor catch-up + live push `S3 > S2`, and asserts that a naive snapshot-only recheck **FAILS** cursor continuity validation.
3. **Identity authorization & live revocation matrix (connected AND post-reconnect)**:
   - Authorized bound identity -> receives scoped `my_events`.
   - Unbound/unregistered identity -> 0 rows connected & post-reconnect.
   - Mismatched actor identity (lacking `work:read`) -> 0 rows connected & post-reconnect.
   - Revoked identity -> observes pre-revoke live push, loses `work:read` while connected (documents v2.17 `onDelete` cache eviction), receives 0 post-revoke events while connected AND 0 rows / 0 events after same-identity reconnect.
4. **Full persistent engine restart replay**: disconnects subscriber at cursor `S_cursor`, commits durable transitions `S_cursor+1..S_pre`, stops and restarts `spacetimedb-standalone` on the **same persisted data directory** (zero destructive publish flags), reconnects same identity with cursor `S_cursor`, and verifies exact persisted replay + post-restart live push `S_post`.

#### Self-Managed Isolated Run (Standalone)

```bash
node dist/trace_suite.js \
  --managed true \
  --stdb-port 3141 \
  --gateway-port 3142 \
  --run-dir F:/swarmarium/spacetime-runtime/run-client/trace-run \
  --out-json F:/swarmarium/spacetime-runtime/evidence/client/native_trace.json \
  --out-log F:/swarmarium/spacetime-runtime/evidence/client/native_trace.log
```

#### External Live Fixture Run (Pytest / Integration Harness)

Pass the owner token ONLY via environment variable `SWARMARIUM_SPACETIME_TOKEN`.

- **Single-shot (with optional `--restart-cmd` hook)**:
  ```bash
  SWARMARIUM_SPACETIME_TOKEN="<owner-token>" \
  node dist/trace_suite.js \
    --managed false \
    --stdb-url http://127.0.0.1:3161 \
    --stdb-db swarmarium-test \
    --gateway-url http://127.0.0.1:3162 \
    --out-json F:/swarmarium/spacetime-runtime/evidence/integration/native_trace.json \
    --out-log F:/swarmarium/spacetime-runtime/evidence/integration/native_trace.log
  ```
- **Split pre-restart / post-restart phases** (when pytest manages `spacetimedb-standalone` stop/restart directly):
  ```bash
  # Phase 1: run suites 1-3 and prepare durable pre-restart cursor checkpoint (strictly outside repo)
  SWARMARIUM_SPACETIME_TOKEN="<owner-token>" \
  node dist/trace_suite.js \
    --managed false --phase pre-restart \
    --stdb-url http://127.0.0.1:3161 --stdb-db swarmarium-test --gateway-url http://127.0.0.1:3162 \
    --checkpoint-file F:/swarmarium/spacetime-runtime/run-integration/restart-checkpoint.json \
    --out-json F:/swarmarium/spacetime-runtime/evidence/integration/native_trace_pre.json

  # (Fixture stops and restarts spacetimedb-standalone on same persisted data dir + restarts gateway)

  # Phase 2: reconnect same identity, verify persisted cursor replay + live push, and scrub checkpoint file
  SWARMARIUM_SPACETIME_TOKEN="<owner-token>" \
  node dist/trace_suite.js \
    --managed false --phase post-restart \
    --stdb-url http://127.0.0.1:3161 --stdb-db swarmarium-test --gateway-url http://127.0.0.1:3162 \
    --checkpoint-file F:/swarmarium/spacetime-runtime/run-integration/restart-checkpoint.json \
    --out-json F:/swarmarium/spacetime-runtime/evidence/integration/native_trace_post.json
  ```

### 3. Comparative Benchmark Runner (`npm run bench`)

Runs the deterministic synthetic 4-transition work-order fixture (`create -> claim -> submit -> review(APPROVE)`, **zero LLM/inference time**) across both **two-client steady-state** (with reconnect-to-caught-up trials) and **bounded multi-worker burst** workloads.

Modes:
- `stdb-push`: confirmed SpacetimeDB command (`?confirmed=true` via gateway) + native WebSocket `my_events` push (`withConfirmedReads(true)`, `compression="gzip"`).
- `stdb-pull`: identical confirmed SpacetimeDB command + explicit HTTP `GET /v1/audit?after_seq=...` pull control at `--poll-interval-ms`.
- `pg-pull`: baseline PostgreSQL (`synchronous_commit=on`) + explicit HTTP pull control when `--pg-dsn` (or `SWARMARIUM_BENCH_PG_DSN` / `SWARMARIUM_TEST_PG_DSN`) and Python `psycopg`/`psycopg2` are available; cleanly records `status: "skipped"` with an explicit gap reason otherwise (never fabricates metrics).

```bash
node dist/benchmark_runner.js \
  --stdb-port 3145 \
  --gateway-port 3146 \
  --steady-warmup-orders 3 \
  --steady-orders 15 \
  --burst-workers 4 \
  --burst-warmup-orders-per-worker 1 \
  --burst-orders-per-worker 5 \
  --reconnect-trials 8 \
  --freshness-target-ms 50 \
  --poll-interval-ms 25 \
  --run-dir F:/swarmarium/spacetime-runtime/run-client/bench-run \
  --out-json F:/swarmarium/spacetime-runtime/evidence/client/benchmark_results.json \
  --out-log F:/swarmarium/spacetime-runtime/evidence/client/benchmark_results.log
```

To include the live PostgreSQL comparator (`synchronous_commit=on` enforced automatically via URI `options`):

```bash
node dist/benchmark_runner.js \
  --pg-dsn "postgresql://user:password@127.0.0.1:5432/swarmarium_bench" \
  --pg-gateway-port 3147 \
  --out-json F:/swarmarium/spacetime-runtime/evidence/client/benchmark_with_pg.json
```

## Security, Redaction & Measurement Boundaries

- **Zero credential persistence**: No tokens, JWTs, PEM keys, or runtime logs are written inside `F:/swarmarium/spacetime`. CLI flags `--run-dir`, `--out-json`, `--out-log`, and `--checkpoint-file` enforce paths strictly outside the source repo.
- **Strict secret redaction**: `SecretRedactor` masks all owner tokens, subscriber WS tokens, actor bearer tokens, Authorization headers, `?token=` query strings, and JWTs before emitting stdout/logs/JSON and asserts zero leakage before writing any output file.
- **Explicit byte/latency & counter-window boundaries**:
  - `command_to_visible_ms` measures from HTTP command request dispatch start until the visible update arrives on the observer, strictly excluding untimed `steady_state_pacing` pre-dispatch delays and including **only** any socket/transport stall occurring before visibility.
  - `command_rtt_ms` measures the full HTTP command round-trip from request dispatch start through final HTTP response end, **including all transport retries** (reported separately from `command_to_visible_ms` using `process.hrtime.bigint()`).
  - HTTP traffic uses start-window generation-scoped accounting (`attempts_started === requests + transport_retries + failed_attempts + pending_attempts`): every call and pull-observer poll captures its start window so completions, retries, terminal failures, `pending_attempts` (genuinely in-flight calls started in that window), poll classifications (`empty_polls`/`non_empty_polls`/`failed_active_polls`), and completed-exchange bytes (`req_body_bytes`/`res_body_bytes`/`tcp_bytes_written`/`tcp_bytes_read`, excluding partial failed or still-in-flight socket bytes) never leak across window resets.
  - **Severe-latency & retry co-occurrence interpretation**: Stall dominance (`retry_stall_crossover.timing_based_stall_dominated: true`) is flagged from explicit measured co-occurrence (`>= 50%` of measured `command_to_visible_ms` samples `>= 1000ms` coinciding with measured command/observer `transport_retries > 0`), where severe latency co-occurring with HTTP transport retries affects the inclusive median and achieved freshness. Co-occurrence alone does **not** establish root-cause attribution or separate host/loopback HTTP transport effects from database-engine latency. All-sample inclusive metrics remain primary. The secondary subset `without_command_or_delivery_retry_command_to_visible_ms` (`criterion: "command_transport_retries === 0 && delivering_poll_transport_retries === 0"`) filters strictly on command and delivering-poll retry tags; it does **not** prove causal absence of earlier stalled empty polls, and in `stdb-push` mode native WS visibility can precede a later command HTTP response retry.
  - WebSocket traffic reports compressed message payload bytes passing through `globalThis.WebSocket` (excluding 2-14B WS frame headers and TCP/IP headers; `/v1/identity/websocket-token` HTTP response bytes counted separately).
- **Reproducible synthetic transport, deadline & window-boundary proof** (zero credentials or live engine required): `node spacetime/client/test_synthetic_failures.mjs` (after `npm run build`).
