import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { SwarmariumHttpClient } from './dist/http_client.js';
import {
  HttpAuditPullObserver,
  buildRetryStallCrossover,
  computeSteadyStatePacingDelayMs,
  executeNativeReconnectWithSharedBudget,
  parseAuditEventsResponse,
} from './dist/benchmark_runner.js';
import { assertPathOutsideRepo, resolveExecutablePath } from './dist/managed_harness.js';
import { NativeSubscriber } from './dist/subscriber.js';
import { computeFreshnessSummary, countDuplicateArrivalsAboveCursor } from './dist/stats.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const REPO_ROOT = path.resolve(__dirname, '..', '..');

function parseOutJsonArg(argv) {
  for (let i = 0; i < argv.length; i += 1) {
    if (argv[i] === '--out-json' && argv[i + 1]) {
      return argv[i + 1];
    }
    if (argv[i].startsWith('--out-json=')) {
      return argv[i].slice('--out-json='.length);
    }
  }
  return null;
}

function assertOutsideRepo(filePath, label) {
  const resolved = path.resolve(filePath);
  const rel = path.relative(REPO_ROOT, resolved);
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    throw new Error(`${label} must be strictly outside source repository (${REPO_ROOT}); got ${resolved}`);
  }
}

function assert(cond, msg) {
  if (!cond) {
    throw new Error(`ASSERTION FAILED: ${msg}`);
  }
}

function log(msg) {
  process.stdout.write(`[${new Date().toISOString()}] ${msg}\n`);
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function makeEvent(seq, wo = 'wo-syn') {
  return {
    seq,
    event_type: 'WORK_ORDER_CREATED',
    work_order_id: `${wo}-${seq}`,
    actor_id: 'creator-1',
    version: 1,
    fence_token: 0,
    payload: {},
    created_at_ms: 1700000000000 + seq,
  };
}

function sendPartialTruncatedResponse(req, res, declaredLen = 200, partialBody = '{"events":[{"seq":1') {
  res.writeHead(200, {
    'Content-Type': 'application/json',
    'Content-Length': String(declaredLen),
    Connection: 'close',
  });
  res.write(partialBody, () => {
    setTimeout(() => {
      if (!req.socket.destroyed) {
        req.socket.destroy();
      }
    }, 10);
  });
}

async function main() {
  const outJson = parseOutJsonArg(process.argv.slice(2));
  if (outJson) {
    assertOutsideRepo(outJson, '--out-json');
  }

  let handler = (_req, res) => {
    res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
    res.end(JSON.stringify({ events: [] }));
  };

  const server = http.createServer((req, res) => {
    handler(req, res);
  });

  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  assert(addr && typeof addr === 'object' && typeof addr.port === 'number', 'Failed to bind ephemeral loopback port');
  const baseUrl = `http://127.0.0.1:${addr.port}`;
  log(`Synthetic loopback server listening on ${baseUrl} (Node ${process.version})`);

  const results = {};

  try {
    // -------------------------------------------------------------------------
    // B1a: Exhausted retries on immediate socket destroy
    // -------------------------------------------------------------------------
    let b1aHits = 0;
    handler = (req) => {
      b1aHits += 1;
      req.socket.destroy();
    };
    const clientExhaust = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 1_000,
      maxIdempotentTransportRetries: 2,
    });
    let b1aErr = null;
    try {
      await clientExhaust.createWorkOrder('syn-token', {
        title: 'exhaust',
        idempotencyKey: 'syn-b1a-key',
      });
    } catch (err) {
      b1aErr = err instanceof Error ? err.message : String(err);
    }
    const b1aStats = clientExhaust.getStats();
    assert(b1aErr !== null, 'B1a expected exhausted retry error');
    assert(b1aHits === 3, `B1a expected 3 hits, got ${b1aHits}`);
    assert(b1aStats.attempts_started === 3, `B1a attempts_started=${b1aStats.attempts_started}`);
    assert(b1aStats.transport_retries === 2, `B1a transport_retries=${b1aStats.transport_retries}`);
    assert(b1aStats.failed_attempts === 1, `B1a failed_attempts=${b1aStats.failed_attempts}`);
    assert(b1aStats.requests === 0, `B1a requests=${b1aStats.requests}`);
    assert(b1aStats.req_body_bytes === 0 && b1aStats.res_body_bytes === 0, 'B1a failed attempts must not add body bytes');
    results.b1a_exhausted_retries = { passed: true, server_hits: b1aHits, stats: b1aStats, error: b1aErr };
    log(`B1a PASS: attempts=${b1aStats.attempts_started}, retries=${b1aStats.transport_retries}, failed=${b1aStats.failed_attempts}, requests=${b1aStats.requests}`);

    // -------------------------------------------------------------------------
    // B1b: Single transient stall followed by HTTP 200 recovery
    // -------------------------------------------------------------------------
    let b1bHits = 0;
    handler = (req, res) => {
      b1bHits += 1;
      if (b1bHits === 1) {
        req.socket.destroy();
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ work_order: { work_order_id: 'wo-b1b' } }));
    };
    const clientRecover = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 1_000,
      maxIdempotentTransportRetries: 2,
    });
    const b1bResp = await clientRecover.createWorkOrder('syn-token', {
      title: 'recover',
      idempotencyKey: 'syn-b1b-key',
    });
    const b1bStats = clientRecover.getStats();
    assert(b1bResp.retries === 1, `B1b retries=${b1bResp.retries}`);
    assert(b1bStats.attempts_started === 2 && b1bStats.transport_retries === 1 && b1bStats.failed_attempts === 0 && b1bStats.requests === 1, 'B1b stats mismatch');
    results.b1b_retry_recovery = { passed: true, server_hits: b1bHits, resp_retries: b1bResp.retries, stats: b1bStats };
    log(`B1b PASS: attempts=${b1bStats.attempts_started}, retries=${b1bStats.transport_retries}, failed=${b1bStats.failed_attempts}, requests=${b1bStats.requests}`);

    // -------------------------------------------------------------------------
    // B1c: HttpAuditPullObserver active HTTP 500 & HTTP 401 failure visibility
    // -------------------------------------------------------------------------
    const activeErrorCases = [];
    for (const statusCode of [500, 401]) {
      handler = (_req, res) => {
        res.writeHead(statusCode, { 'Content-Type': 'application/json', Connection: 'close' });
        res.end(JSON.stringify({ error: { code: `SYN_${statusCode}`, message: `Simulated HTTP ${statusCode}` } }));
      };
      const obs = new HttpAuditPullObserver({
        gatewayUrl: baseUrl,
        token: 'syn-token',
        pollIntervalMs: 20,
        timeoutMs: 1_000,
        maxIdempotentTransportRetries: 0,
      });
      await obs.start(0);
      let waitErr = null;
      try {
        await obs.waitForSeq(1, 2_000);
      } catch (err) {
        waitErr = err instanceof Error ? err.message : String(err);
      }
      await obs.stop();
      let throwErr = null;
      try {
        obs.throwIfFailed();
      } catch (err) {
        throwErr = err instanceof Error ? err.message : String(err);
      }
      const traffic = obs.getTraffic();
      assert(waitErr !== null && waitErr.includes(String(statusCode)), `B1c(${statusCode}) waiter did not fail visibly`);
      assert(throwErr !== null && throwErr.includes(String(statusCode)), `B1c(${statusCode}) throwIfFailed did not throw`);
      assert(traffic.failed_active_polls === 1, `B1c(${statusCode}) failed_active_polls=${traffic.failed_active_polls}`);
      activeErrorCases.push({ status_code: statusCode, wait_error: waitErr, throw_error: throwErr, traffic });
    }
    results.b1c_active_poll_errors = { passed: true, cases: activeErrorCases };
    log('B1c PASS: Active HTTP 500 & 401 observer errors failed visibly with failed_active_polls=1.');

    // -------------------------------------------------------------------------
    // B1d: HttpAuditPullObserver clean shutdown
    // -------------------------------------------------------------------------
    handler = (_req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [] }));
    };
    const cleanObs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 20,
      timeoutMs: 1_000,
    });
    await cleanObs.start(0);
    await sleep(80);
    await cleanObs.stop();
    cleanObs.throwIfFailed();
    const cleanTraffic = cleanObs.getTraffic();
    assert(cleanTraffic.failed_active_polls === 0 && cleanTraffic.empty_polls >= 1, 'B1d clean stop check failed');
    results.b1d_clean_shutdown = { passed: true, traffic: cleanTraffic };
    log(`B1d PASS: Clean stop succeeded (empty_polls=${cleanTraffic.empty_polls}, failed_active_polls=0).`);

    // -------------------------------------------------------------------------
    // B2a: Malformed/missing events payload rejection
    // -------------------------------------------------------------------------
    const malformedPayloads = [
      { label: 'missing_events', body: { ok: true } },
      { label: 'non_array_events', body: { events: 'not-an-array' } },
      { label: 'malformed_event_row', body: { events: [{ seq: 'NaN', event_type: '' }] } },
    ];
    const b2aOutcomes = [];
    for (const tc of malformedPayloads) {
      let parseErr = null;
      try {
        parseAuditEventsResponse(tc.body, tc.label);
      } catch (err) {
        parseErr = err instanceof Error ? err.message : String(err);
      }
      assert(parseErr !== null, `B2a parser failed to reject ${tc.label}`);

      handler = (_req, res) => {
        res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
        res.end(JSON.stringify(tc.body));
      };
      const obs = new HttpAuditPullObserver({
        gatewayUrl: baseUrl,
        token: 'syn-token',
        pollIntervalMs: 20,
        timeoutMs: 1_000,
      });
      await obs.start(0);
      let obsErr = null;
      try {
        await obs.waitForSeq(1, 2_000);
      } catch (err) {
        obsErr = err instanceof Error ? err.message : String(err);
      }
      await obs.stop();
      const traffic = obs.getTraffic();
      assert(obsErr !== null && obsErr.includes('Malformed audit response'), `B2a observer missed ${tc.label}`);
      assert(traffic.failed_active_polls === 1, `B2a failed_active_polls=${traffic.failed_active_polls}`);
      b2aOutcomes.push({ label: tc.label, parser_error: parseErr, observer_error: obsErr, failed_active_polls: traffic.failed_active_polls });
    }
    results.b2a_malformed_events_rejection = { passed: true, cases: b2aOutcomes };
    log('B2a PASS: Missing/non-array/malformed events payloads rejected explicitly.');

    // -------------------------------------------------------------------------
    // B2b: Empty-target HTTP reconnect catch-up deadline timeout
    // -------------------------------------------------------------------------
    handler = (_req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [] }));
    };
    const emptyTargetObs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 20,
      timeoutMs: 1_000,
    });
    const b2bStart = Date.now();
    let b2bErr = null;
    try {
      await emptyTargetObs.runReconnectCatchupTrial({
        cursorBefore: 5,
        targetSeq: 7,
        timeoutMs: 150,
        executeIntervening: async () => {},
      });
    } catch (err) {
      b2bErr = err instanceof Error ? err.message : String(err);
    }
    const b2bElapsed = Date.now() - b2bStart;
    assert(b2bErr !== null && b2bErr.includes('timed out after 150ms'), `B2b expected 150ms timeout, got: ${b2bErr}`);
    assert(b2bElapsed >= 120 && b2bElapsed < 1_000, `B2b elapsed out of range: ${b2bElapsed}ms`);
    results.b2b_empty_target_deadline = { passed: true, timeout_ms: 150, observed_elapsed_ms: b2bElapsed, error: b2bErr };
    log(`B2b PASS: Empty-target reconnect timed out cleanly in ${b2bElapsed}ms (deadline=150ms).`);

    // -------------------------------------------------------------------------
    // B4a & B4b: Duplicate seq > cursor counted, seq <= cursor excluded
    // -------------------------------------------------------------------------
    handler = (_req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [makeEvent(6), makeEvent(6), makeEvent(7)] }));
    };
    const dupSingleObs = new HttpAuditPullObserver({ gatewayUrl: baseUrl, token: 'syn-token', pollIntervalMs: 20 });
    const b4aSingle = await dupSingleObs.runReconnectCatchupTrial({
      cursorBefore: 5,
      targetSeq: 7,
      timeoutMs: 2_000,
      executeIntervening: async () => {},
    });
    assert(b4aSingle.duplicateCountAboveCursor === 1, `B4a single-poll dup=${b4aSingle.duplicateCountAboveCursor}`);

    let b4aPolls = 0;
    handler = (_req, res) => {
      b4aPolls += 1;
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: b4aPolls === 1 ? [makeEvent(6)] : [makeEvent(6), makeEvent(7)] }));
    };
    const dupMultiObs = new HttpAuditPullObserver({ gatewayUrl: baseUrl, token: 'syn-token', pollIntervalMs: 20 });
    const b4aMulti = await dupMultiObs.runReconnectCatchupTrial({
      cursorBefore: 5,
      targetSeq: 7,
      timeoutMs: 2_000,
      executeIntervening: async () => {},
    });
    assert(b4aMulti.duplicateCountAboveCursor === 1, `B4a multi-poll dup=${b4aMulti.duplicateCountAboveCursor}`);

    handler = (_req, res) => {
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [makeEvent(4), makeEvent(5), makeEvent(6), makeEvent(7)] }));
    };
    const snapObs = new HttpAuditPullObserver({ gatewayUrl: baseUrl, token: 'syn-token', pollIntervalMs: 20 });
    const b4bTrial = await snapObs.runReconnectCatchupTrial({
      cursorBefore: 5,
      targetSeq: 7,
      timeoutMs: 2_000,
      executeIntervening: async () => {},
    });
    const b4bBelow = countDuplicateArrivalsAboveCursor([makeEvent(4), makeEvent(4), makeEvent(5), makeEvent(6), makeEvent(7)], 5);
    const b4bMixed = countDuplicateArrivalsAboveCursor([makeEvent(4), makeEvent(4), makeEvent(5), makeEvent(6), makeEvent(6), makeEvent(7)], 5);
    assert(b4bTrial.duplicateCountAboveCursor === 0 && b4bTrial.replayedEvents.map((e) => e.seq).join(',') === '6,7', 'B4b trial failed');
    assert(b4bBelow.duplicate_count === 0 && b4bMixed.duplicate_count === 1 && b4bMixed.duplicate_seqs.join(',') === '6', 'B4b helper failed');
    results.b4_reconnect_duplicate_accounting = {
      passed: true,
      single_poll_above_cursor_dups: b4aSingle.duplicateCountAboveCursor,
      multi_poll_above_cursor_dups: b4aMulti.duplicateCountAboveCursor,
      snapshot_boundary_dups: b4bTrial.duplicateCountAboveCursor,
      snapshot_boundary_seqs: b4bTrial.replayedEvents.map((e) => e.seq),
      helper_below_only_dups: b4bBelow.duplicate_count,
      helper_mixed_dups: b4bMixed.duplicate_count,
    };
    log('B4 PASS: Duplicate arrivals strictly above cursor counted; seq <= cursor excluded.');

    // -------------------------------------------------------------------------
    // T1a: Genuine partial body (Content-Length > sent + socket.destroy()) -> prompt ECONNRESET exhaustion
    // -------------------------------------------------------------------------
    let t1aHits = 0;
    handler = (req, res) => {
      t1aHits += 1;
      sendPartialTruncatedResponse(req, res, 200, '{"events":[{"seq":1');
    };
    const t1aClient = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 2,
    });
    const t1aStart = Date.now();
    let t1aErr = null;
    let t1aCode = null;
    try {
      await t1aClient.listAuditEvents('syn-token', { afterSeq: 0, limit: 10 });
    } catch (err) {
      t1aErr = err instanceof Error ? err.message : String(err);
      t1aCode = err && typeof err === 'object' && 'code' in err ? err.code : null;
    }
    const t1aElapsed = Date.now() - t1aStart;
    const t1aStats = t1aClient.getStats();
    assert(t1aErr !== null && t1aErr.includes('ECONNRESET'), `T1a expected ECONNRESET error, got: ${t1aErr}`);
    assert(t1aCode === 'ECONNRESET', `T1a expected error.code='ECONNRESET', got: ${t1aCode}`);
    assert(t1aElapsed < 1_000, `T1a must reject promptly without waiting for 2000ms socket timeout (took ${t1aElapsed}ms)`);
    assert(t1aHits === 3, `T1a expected 3 hits, got ${t1aHits}`);
    assert(
      t1aStats.attempts_started === 3 &&
        t1aStats.transport_retries === 2 &&
        t1aStats.failed_attempts === 1 &&
        t1aStats.requests === 0 &&
        t1aStats.req_body_bytes === 0 &&
        t1aStats.res_body_bytes === 0 &&
        t1aStats.tcp_bytes_written === 0 &&
        t1aStats.tcp_bytes_read === 0,
      `T1a accounting mismatch: ${JSON.stringify(t1aStats)}`,
    );
    results.t1a_partial_body_exhaustion = {
      passed: true,
      elapsed_ms: t1aElapsed,
      server_hits: t1aHits,
      error_code: t1aCode,
      error: t1aErr,
      stats: t1aStats,
    };
    log(`T1a PASS: Partial body (Content-Length=200, 19B sent) exhausted 3 attempts promptly in ${t1aElapsed}ms with ECONNRESET and 0 completed bytes.`);

    // -------------------------------------------------------------------------
    // T1b: Partial body retry recovery on GET
    // -------------------------------------------------------------------------
    let t1bHits = 0;
    handler = (req, res) => {
      t1bHits += 1;
      if (t1bHits === 1) {
        sendPartialTruncatedResponse(req, res, 200, '{"events":[{"seq":1');
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [makeEvent(1)] }));
    };
    const t1bClient = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 2,
    });
    const t1bResp = await t1bClient.listAuditEvents('syn-token', { afterSeq: 0, limit: 10 });
    const t1bStats = t1bClient.getStats();
    assert(t1bResp.retries === 1 && t1bResp.body.events.length === 1, 'T1b recovery response mismatch');
    assert(
      t1bStats.attempts_started === 2 &&
        t1bStats.transport_retries === 1 &&
        t1bStats.failed_attempts === 0 &&
        t1bStats.requests === 1 &&
        t1bStats.res_body_bytes > 0 &&
        t1bStats.tcp_bytes_read > 0,
      `T1b stats mismatch: ${JSON.stringify(t1bStats)}`,
    );
    results.t1b_partial_body_get_recovery = { passed: true, server_hits: t1bHits, resp_retries: t1bResp.retries, stats: t1bStats };
    log(`T1b PASS: Partial body GET recovered on attempt 2 (attempts=2, retries=1, failed=0, requests=1, res_bytes=${t1bStats.res_body_bytes}).`);

    // -------------------------------------------------------------------------
    // T1c: Partial body retry recovery on idempotent POST (identical Idempotency-Key)
    // -------------------------------------------------------------------------
    let t1cHits = 0;
    const t1cKeys = [];
    handler = (req, res) => {
      t1cHits += 1;
      t1cKeys.push(String(req.headers['idempotency-key'] ?? ''));
      if (t1cHits === 1) {
        sendPartialTruncatedResponse(req, res, 180, '{"work_order":{"id"');
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ work_order: { work_order_id: 'wo-t1c' } }));
    };
    const t1cClient = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 2,
    });
    const t1cResp = await t1cClient.createWorkOrder('syn-token', {
      title: 't1c-idempotent',
      idempotencyKey: 'syn-t1c-idem-key',
    });
    const t1cStats = t1cClient.getStats();
    assert(t1cResp.retries === 1 && t1cResp.body.work_order.work_order_id === 'wo-t1c', 'T1c recovery response mismatch');
    assert(t1cKeys.length === 2 && t1cKeys[0] === 'syn-t1c-idem-key' && t1cKeys[1] === 'syn-t1c-idem-key', `T1c keys mismatch: ${t1cKeys}`);
    assert(
      t1cStats.attempts_started === 2 &&
        t1cStats.transport_retries === 1 &&
        t1cStats.failed_attempts === 0 &&
        t1cStats.requests === 1 &&
        t1cStats.req_body_bytes > 0 &&
        t1cStats.res_body_bytes > 0,
      `T1c stats mismatch: ${JSON.stringify(t1cStats)}`,
    );
    results.t1c_partial_body_idempotent_post_recovery = {
      passed: true,
      server_hits: t1cHits,
      idempotency_keys_seen: t1cKeys,
      resp_retries: t1cResp.retries,
      stats: t1cStats,
    };
    log('T1c PASS: Partial body idempotent POST retried with identical Idempotency-Key and recovered.');

    // -------------------------------------------------------------------------
    // T1d: NO retry on non-idempotent POST (missing Idempotency-Key) on partial body
    // -------------------------------------------------------------------------
    let t1dHits = 0;
    handler = (req, res) => {
      t1dHits += 1;
      sendPartialTruncatedResponse(req, res, 180, '{"work_order":{"id"');
    };
    const t1dClient = new SwarmariumHttpClient(baseUrl, {
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 2,
    });
    let t1dErr = null;
    let t1dCode = null;
    try {
      await t1dClient.createWorkOrder('syn-token', { title: 't1d-non-idempotent' });
    } catch (err) {
      t1dErr = err instanceof Error ? err.message : String(err);
      t1dCode = err && typeof err === 'object' && 'code' in err ? err.code : null;
    }
    const t1dStats = t1dClient.getStats();
    assert(t1dErr !== null && t1dCode === 'ECONNRESET', `T1d expected ECONNRESET without retry, got ${t1dCode}: ${t1dErr}`);
    assert(t1dHits === 1, `T1d MUST NOT retry non-idempotent POST (got ${t1dHits} hits)`);
    assert(
      t1dStats.attempts_started === 1 &&
        t1dStats.transport_retries === 0 &&
        t1dStats.failed_attempts === 1 &&
        t1dStats.requests === 0 &&
        t1dStats.req_body_bytes === 0 &&
        t1dStats.res_body_bytes === 0,
      `T1d stats mismatch: ${JSON.stringify(t1dStats)}`,
    );
    results.t1d_partial_body_non_idempotent_post_no_retry = {
      passed: true,
      server_hits: t1dHits,
      error_code: t1dCode,
      stats: t1dStats,
    };
    log('T1d PASS: Non-idempotent POST failed immediately on partial body with 0 retries (attempts=1, failed=1, requests=0).');

    // -------------------------------------------------------------------------
    // T2a: Delayed valid target (250ms) with 100ms deadline MUST reject promptly
    // -------------------------------------------------------------------------
    const pendingTimers = new Set();
    handler = (_req, res) => {
      const timer = setTimeout(() => {
        pendingTimers.delete(timer);
        if (!res.destroyed && !res.writableEnded) {
          res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
          res.end(JSON.stringify({ events: [makeEvent(6), makeEvent(7)] }));
        }
      }, 250);
      pendingTimers.add(timer);
    };
    const t2aObs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 20,
      timeoutMs: 2_500,
      maxIdempotentTransportRetries: 2,
    });
    const t2aStart = Date.now();
    let t2aErr = null;
    try {
      await t2aObs.runReconnectCatchupTrial({
        cursorBefore: 5,
        targetSeq: 7,
        timeoutMs: 100,
        executeIntervening: async () => {},
      });
    } catch (err) {
      t2aErr = err instanceof Error ? err.message : String(err);
    }
    const t2aElapsed = Date.now() - t2aStart;
    for (const timer of pendingTimers) {
      clearTimeout(timer);
    }
    pendingTimers.clear();
    assert(t2aErr !== null && t2aErr.includes('timed out after 100ms'), `T2a delayed target MUST reject with 100ms timeout, got: ${t2aErr}`);
    assert(t2aElapsed < 220, `T2a delayed target took ${t2aElapsed}ms (must abort promptly near 100ms before 250ms response)`);
    results.t2a_delayed_valid_target_rejected = {
      passed: true,
      server_delay_ms: 250,
      deadline_ms: 100,
      observed_elapsed_ms: t2aElapsed,
      error: t2aErr,
    };
    log(`T2a PASS: Delayed valid target (250ms) rejected promptly in ${t2aElapsed}ms against 100ms deadline.`);

    // -------------------------------------------------------------------------
    // T2b: Within-budget delayed valid target (30ms vs 300ms deadline) succeeds
    // -------------------------------------------------------------------------
    handler = (_req, res) => {
      setTimeout(() => {
        if (!res.destroyed && !res.writableEnded) {
          res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
          res.end(JSON.stringify({ events: [makeEvent(6), makeEvent(7)] }));
        }
      }, 30);
    };
    const t2bObs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 20,
      timeoutMs: 2_500,
    });
    const t2bRes = await t2bObs.runReconnectCatchupTrial({
      cursorBefore: 5,
      targetSeq: 7,
      timeoutMs: 300,
      executeIntervening: async () => {},
    });
    assert(
      t2bRes.duplicateCountAboveCursor === 0 &&
        t2bRes.replayedEvents.map((e) => e.seq).join(',') === '6,7' &&
        t2bRes.reconnectToCaughtUpMs < 300,
      `T2b within-budget catch-up mismatch: ${JSON.stringify(t2bRes)}`,
    );
    results.t2b_within_budget_catchup_succeeds = {
      passed: true,
      server_delay_ms: 30,
      deadline_ms: 300,
      reconnect_ms: Math.round(t2bRes.reconnectToCaughtUpMs * 1000) / 1000,
      replayed_seqs: t2bRes.replayedEvents.map((e) => e.seq),
      duplicate_count_above_cursor: t2bRes.duplicateCountAboveCursor,
    };
    log(`T2b PASS: Within-budget catch-up succeeded in ${Math.round(t2bRes.reconnectToCaughtUpMs)}ms (< 300ms).`);

    // -------------------------------------------------------------------------
    // T2c: Shared native push reconnect budget (connect + follow-on waitForSeq)
    // -------------------------------------------------------------------------
    assert(typeof NativeSubscriber === 'function', 'NativeSubscriber export check failed');

    // Case 1: connect takes 65ms (cursor still < target), waitForSeq receives remaining budget (<= 45ms) and rejects
    let receivedWaitTimeoutMs = null;
    const slowWaitSub = {
      initialIdentityHex: 'id-native-1',
      lastSeenSeq: 5,
      arrivalHistory: [],
      async disconnect() {},
      async reconnectSameIdentity() {
        await sleep(65);
        return { identityHex: 'id-native-1' };
      },
      async waitForSeq(_targetSeq, timeoutMs) {
        receivedWaitTimeoutMs = timeoutMs;
        await sleep(timeoutMs ?? 0);
        throw new Error(`Subscriber waitForSeq timed out after ${timeoutMs}ms`);
      },
    };
    const t2c1Start = Date.now();
    let t2c1Err = null;
    try {
      await executeNativeReconnectWithSharedBudget({
        sub: slowWaitSub,
        cursorBefore: 5,
        targetSeq: 7,
        timeoutMs: 100,
        executeIntervening: async () => {},
      });
    } catch (err) {
      t2c1Err = err instanceof Error ? err.message : String(err);
    }
    const t2c1Elapsed = Date.now() - t2c1Start;
    assert(t2c1Err !== null, 'T2c(1) expected shared-budget timeout error');
    assert(
      receivedWaitTimeoutMs !== null && receivedWaitTimeoutMs > 0 && receivedWaitTimeoutMs <= 50,
      `T2c(1) waitForSeq must receive clamped remaining budget (<=50ms), got ${receivedWaitTimeoutMs}ms`,
    );
    assert(t2c1Elapsed < 200, `T2c(1) total elapsed=${t2c1Elapsed}ms exceeded shared budget bound`);

    // Case 2: connect itself completes late (130ms > 100ms budget) even with target already applied -> MUST reject
    const lateApplySub = {
      initialIdentityHex: 'id-native-2',
      lastSeenSeq: 7,
      arrivalHistory: [{ event: makeEvent(6) }, { event: makeEvent(7) }],
      async disconnect() {},
      async reconnectSameIdentity() {
        await sleep(130);
        return { identityHex: 'id-native-2' };
      },
      async waitForSeq() {
        throw new Error('should not be called');
      },
    };
    let t2c2Err = null;
    try {
      await executeNativeReconnectWithSharedBudget({
        sub: lateApplySub,
        cursorBefore: 5,
        targetSeq: 7,
        timeoutMs: 100,
        executeIntervening: async () => {},
      });
    } catch (err) {
      t2c2Err = err instanceof Error ? err.message : String(err);
    }
    assert(t2c2Err !== null && t2c2Err.includes('timed out after 100ms'), `T2c(2) late apply must reject, got: ${t2c2Err}`);

    // Case 3: within budget + duplicate strictly above cursor detected while seq <= cursor excluded
    const okDupSub = {
      initialIdentityHex: 'id-native-3',
      lastSeenSeq: 5,
      arrivalHistory: [],
      async disconnect() {},
      async reconnectSameIdentity() {
        await sleep(15);
        this.arrivalHistory.push(
          { event: makeEvent(5) },
          { event: makeEvent(6) },
          { event: makeEvent(6) },
          { event: makeEvent(7) },
        );
        this.lastSeenSeq = 7;
        return { identityHex: 'id-native-3' };
      },
      async waitForSeq() {
        return { seq: 7, arrivalNs: 0n };
      },
    };
    const t2c3Res = await executeNativeReconnectWithSharedBudget({
      sub: okDupSub,
      cursorBefore: 5,
      targetSeq: 7,
      timeoutMs: 250,
      executeIntervening: async () => {},
    });
    assert(
      t2c3Res.sameIdentityVerified === true &&
        t2c3Res.duplicateCountAboveCursor === 1 &&
        t2c3Res.replayedEvents.map((e) => e.seq).join(',') === '6,6,7',
      `T2c(3) mismatch: ${JSON.stringify(t2c3Res)}`,
    );

    results.t2c_native_push_shared_budget = {
      passed: true,
      clamped_wait_case: {
        deadline_ms: 100,
        wait_timeout_passed_ms: receivedWaitTimeoutMs,
        elapsed_ms: t2c1Elapsed,
        error: t2c1Err,
      },
      late_apply_rejected_case: {
        deadline_ms: 100,
        error: t2c2Err,
      },
      within_budget_dup_case: {
        same_identity_verified: t2c3Res.sameIdentityVerified,
        replayed_seqs_above_cursor: t2c3Res.replayedEvents.map((e) => e.seq),
        duplicate_count_above_cursor: t2c3Res.duplicateCountAboveCursor,
      },
    };
    log(`T2c PASS: Native push shared budget clamped waitForSeq to ${receivedWaitTimeoutMs}ms, rejected late apply, and counted duplicate above cursor.`);

    // -------------------------------------------------------------------------
    // T3 & B5 helper checks: deterministic pacing sequence + freshness summary
    // -------------------------------------------------------------------------
    const pacingSeq = Array.from({ length: 8 }, (_, k) => computeSteadyStatePacingDelayMs(k, 25));
    assert(pacingSeq.join(',') === '0,9,18,3,12,21,6,15', `T3 pacing sequence mismatch: ${pacingSeq}`);
    const freshness = computeFreshnessSummary([10, 50, 50.001, 120], 50);
    assert(freshness.hit_count === 2 && freshness.total_count === 4 && freshness.hit_rate === 0.5, 'B5 freshness mismatch');
    results.t3_pacing_and_b5_freshness = { passed: true, pacing_sequence_25ms: pacingSeq, freshness_sample: freshness };
    log(`T3/B5 PASS: Pacing sequence=[${pacingSeq.join(', ')}]ms across 25ms poll interval; freshness helper exact.`);

    // -------------------------------------------------------------------------
    // W1: Deterministic slow-response-crossing-reset window isolation (client + pull observer)
    // -------------------------------------------------------------------------
    const assertWindowInvariant = (stats, label) => {
      const lhs = stats.attempts_started;
      const rhs = stats.requests + stats.transport_retries + stats.failed_attempts + stats.pending_attempts;
      assert(lhs === rhs, `${label} invariant violated: ${lhs} !== ${rhs} (${JSON.stringify(stats)})`);
    };

    // W1a: SwarmariumHttpClient slow request starts in Window 1, resetStats() opens Window 2 while in-flight
    let resolveWin1Received;
    const win1Received = new Promise((r) => {
      resolveWin1Received = r;
    });
    let releaseWin1Response;
    const win1Gate = new Promise((r) => {
      releaseWin1Response = r;
    });
    handler = (req, res) => {
      if (req.url && req.url.includes('after_seq=0')) {
        resolveWin1Received();
        win1Gate.then(() => {
          res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
          res.end(JSON.stringify({ events: [makeEvent(1, 'wo-w1-slow')] }));
        });
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: [makeEvent(11, 'wo-w2-fast')] }));
    };
    const w1Client = new SwarmariumHttpClient(baseUrl, { timeoutMs: 2_000, maxIdempotentTransportRetries: 0 });
    const pWin1 = w1Client.listAuditEvents('syn-token', { afterSeq: 0, limit: 10 });
    await win1Received;

    const win1Handle = w1Client.resetStats();
    const w1WhilePending = w1Client.getStats(win1Handle);
    const w2RightAfterReset = w1Client.getStats();
    assertWindowInvariant(w1WhilePending, 'W1a.win1.pending');
    assertWindowInvariant(w2RightAfterReset, 'W1a.win2.empty');
    assert(
      w1WhilePending.attempts_started === 1 &&
        w1WhilePending.pending_attempts === 1 &&
        w1WhilePending.requests === 0 &&
        w1WhilePending.res_body_bytes === 0,
      `W1a.win1 pending mismatch: ${JSON.stringify(w1WhilePending)}`,
    );
    assert(
      w2RightAfterReset.attempts_started === 0 &&
        w2RightAfterReset.pending_attempts === 0 &&
        w2RightAfterReset.requests === 0 &&
        w2RightAfterReset.res_body_bytes === 0,
      `W1a.win2 empty mismatch: ${JSON.stringify(w2RightAfterReset)}`,
    );

    // Execute Window 2 fast request while Window 1 is STILL in-flight.
    await w1Client.listAuditEvents('syn-token', { afterSeq: 10, limit: 10 });
    const w2BeforeWin1Done = w1Client.getStats();
    assertWindowInvariant(w2BeforeWin1Done, 'W1a.win2.beforeWin1Done');
    assert(w2BeforeWin1Done.attempts_started === 1 && w2BeforeWin1Done.requests === 1 && w2BeforeWin1Done.pending_attempts === 0, 'W1a.win2 fast call mismatch');

    // Now finish Window 1's slow response and verify zero leakage into Window 2.
    releaseWin1Response();
    await pWin1;
    const w1AfterDone = w1Client.getStats(win1Handle);
    const w2AfterDone = w1Client.getStats();
    assertWindowInvariant(w1AfterDone, 'W1a.win1.done');
    assertWindowInvariant(w2AfterDone, 'W1a.win2.done');
    assert(
      w1AfterDone.attempts_started === 1 &&
        w1AfterDone.requests === 1 &&
        w1AfterDone.pending_attempts === 0 &&
        w1AfterDone.res_body_bytes > 0 &&
        w1AfterDone.tcp_bytes_read > 0,
      `W1a.win1 done mismatch: ${JSON.stringify(w1AfterDone)}`,
    );
    assert(
      w2AfterDone.attempts_started === w2BeforeWin1Done.attempts_started &&
        w2AfterDone.requests === w2BeforeWin1Done.requests &&
        w2AfterDone.res_body_bytes === w2BeforeWin1Done.res_body_bytes &&
        w2AfterDone.tcp_bytes_read === w2BeforeWin1Done.tcp_bytes_read &&
        w2AfterDone.tcp_bytes_written === w2BeforeWin1Done.tcp_bytes_written,
      `W1a Window 1 completion leaked into Window 2: before=${JSON.stringify(w2BeforeWin1Done)}, after=${JSON.stringify(w2AfterDone)}`,
    );

    // W1b: HttpAuditPullObserver slow poll starts in Window 1, resetTraffic() opens Window 2 while in-flight
    let resolveObsPoll1Received;
    const obsPoll1Received = new Promise((r) => {
      resolveObsPoll1Received = r;
    });
    let releaseObsPoll1;
    const obsPoll1Gate = new Promise((r) => {
      releaseObsPoll1 = r;
    });
    let obsPollCount = 0;
    handler = (_req, res) => {
      obsPollCount += 1;
      if (obsPollCount === 1) {
        resolveObsPoll1Received();
        obsPoll1Gate.then(() => {
          res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
          res.end(JSON.stringify({ events: [makeEvent(1, 'wo-obs-w1')] }));
        });
        return;
      }
      if (obsPollCount === 2) {
        res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
        res.end(JSON.stringify({ events: [] }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json', Connection: 'close' });
      res.end(JSON.stringify({ events: obsPollCount === 3 ? [makeEvent(2, 'wo-obs-w2')] : [] }));
    };
    const w1Obs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 15,
      timeoutMs: 2_000,
    });
    await w1Obs.start(0);
    await obsPoll1Received;
    const obsWin1Handle = w1Obs.resetTraffic();

    const obsW1Pending = w1Obs.getTraffic(obsWin1Handle);
    const obsW2Empty = w1Obs.getTraffic();
    assertWindowInvariant(obsW1Pending, 'W1b.obs.win1.pending');
    assertWindowInvariant(obsW2Empty, 'W1b.obs.win2.empty');
    assert(
      obsW1Pending.attempts_started === 1 &&
        obsW1Pending.pending_attempts === 1 &&
        obsW1Pending.requests === 0 &&
        obsW1Pending.non_empty_polls === 0 &&
        obsW1Pending.empty_polls === 0,
      `W1b.obs.win1 pending mismatch: ${JSON.stringify(obsW1Pending)}`,
    );
    assert(
      obsW2Empty.attempts_started === 0 &&
        obsW2Empty.pending_attempts === 0 &&
        obsW2Empty.requests === 0 &&
        obsW2Empty.non_empty_polls === 0 &&
        obsW2Empty.empty_polls === 0,
      `W1b.obs.win2 empty mismatch: ${JSON.stringify(obsW2Empty)}`,
    );

    releaseObsPoll1();
    await w1Obs.waitForSeq(2, 2_000);
    await w1Obs.stop();
    w1Obs.throwIfFailed();

    const obsW1Done = w1Obs.getTraffic(obsWin1Handle);
    const obsW2Done = w1Obs.getTraffic();
    assertWindowInvariant(obsW1Done, 'W1b.obs.win1.done');
    assertWindowInvariant(obsW2Done, 'W1b.obs.win2.done');
    assert(
      obsW1Done.attempts_started === 1 &&
        obsW1Done.requests === 1 &&
        obsW1Done.pending_attempts === 0 &&
        obsW1Done.non_empty_polls === 1 &&
        obsW1Done.empty_polls === 0 &&
        obsW1Done.failed_active_polls === 0 &&
        obsW1Done.res_body_bytes > 0,
      `W1b.obs.win1 done mismatch: ${JSON.stringify(obsW1Done)}`,
    );
    assert(
      obsW2Done.pending_attempts === 0 &&
        obsW2Done.non_empty_polls === 1 &&
        obsW2Done.empty_polls >= 1 &&
        obsW2Done.failed_active_polls === 0 &&
        obsW2Done.requests === obsW2Done.non_empty_polls + obsW2Done.empty_polls &&
        obsW2Done.attempts_started === obsW2Done.requests,
      `W1b.obs.win2 leaked Window 1 completion: ${JSON.stringify(obsW2Done)}`,
    );

    // W1c: HttpAuditPullObserver slow failing poll (HTTP 500) crossing resetTraffic() attributes failed_active_polls strictly to Window 1
    let resolveFailPollReceived;
    const failPollReceived = new Promise((r) => {
      resolveFailPollReceived = r;
    });
    let releaseFailPoll;
    const failPollGate = new Promise((r) => {
      releaseFailPoll = r;
    });
    handler = (_req, res) => {
      resolveFailPollReceived();
      failPollGate.then(() => {
        res.writeHead(500, { 'Content-Type': 'application/json', Connection: 'close' });
        res.end(JSON.stringify({ error: { code: 'SYN_500_W1', message: 'Slow W1 failure' } }));
      });
    };
    const w1FailObs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 15,
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 0,
    });
    await w1FailObs.start(0);
    await failPollReceived;
    const failWin1Handle = w1FailObs.resetTraffic();
    releaseFailPoll();
    let w1cErr = null;
    try {
      await w1FailObs.waitForSeq(1, 2_000);
    } catch (err) {
      w1cErr = err instanceof Error ? err.message : String(err);
    }
    await w1FailObs.stop();
    const failW1Done = w1FailObs.getTraffic(failWin1Handle);
    const failW2Done = w1FailObs.getTraffic();
    assert(w1cErr !== null && w1cErr.includes('500'), `W1c expected visible 500 error, got: ${w1cErr}`);
    assertWindowInvariant(failW1Done, 'W1c.fail.win1');
    assertWindowInvariant(failW2Done, 'W1c.fail.win2');
    assert(
      failW1Done.attempts_started === 1 &&
        failW1Done.requests === 1 &&
        failW1Done.pending_attempts === 0 &&
        failW1Done.failed_active_polls === 1,
      `W1c.fail.win1 mismatch: ${JSON.stringify(failW1Done)}`,
    );
    assert(
      failW2Done.attempts_started === 0 &&
        failW2Done.requests === 0 &&
        failW2Done.pending_attempts === 0 &&
        failW2Done.failed_active_polls === 0,
      `W1c.fail.win2 leaked Window 1 failure: ${JSON.stringify(failW2Done)}`,
    );

    results.w1_window_boundary_isolation = {
      passed: true,
      http_client_crossing_reset: {
        win1_while_pending: w1WhilePending,
        win1_after_done: w1AfterDone,
        win2_before_win1_done: w2BeforeWin1Done,
        win2_after_win1_done: w2AfterDone,
      },
      pull_observer_crossing_reset: {
        win1_while_pending: obsW1Pending,
        win1_after_done: obsW1Done,
        win2_after_done: obsW2Done,
      },
      pull_observer_failure_crossing_reset: {
        win1_after_fail: failW1Done,
        win2_after_fail: failW2Done,
      },
    };
    log('W1 PASS: Slow HTTP calls/polls crossing window reset stay strictly on Window 1 (pending_attempts exact, 0 leak of requests/bytes/polls/failures into Window 2).');

    // -------------------------------------------------------------------------
    // SH2: Deterministic stop-during-poll socket reset (must NOT suppress uncancelled failure)
    // -------------------------------------------------------------------------
    let resolveStopPollArrived;
    const stopPollArrived = new Promise((r) => {
      resolveStopPollArrived = r;
    });
    let releaseStopPollDestroy;
    const stopPollGate = new Promise((r) => {
      releaseStopPollDestroy = r;
    });
    let sh2Hits = 0;
    handler = (req) => {
      sh2Hits += 1;
      if (sh2Hits === 1) {
        resolveStopPollArrived();
        stopPollGate.then(() => {
          if (!req.socket.destroyed) {
            req.socket.destroy();
          }
        });
        return;
      }
      req.socket.destroy();
    };
    const sh2Obs = new HttpAuditPullObserver({
      gatewayUrl: baseUrl,
      token: 'syn-token',
      pollIntervalMs: 25,
      timeoutMs: 2_000,
      maxIdempotentTransportRetries: 1,
    });
    await sh2Obs.start(0);
    await stopPollArrived;
    const sh2StopPromise = sh2Obs.stop();
    releaseStopPollDestroy();
    await sh2StopPromise;

    let sh2SurfacedErr = null;
    try {
      sh2Obs.throwIfFailed();
    } catch (err) {
      sh2SurfacedErr = err instanceof Error ? err.message : String(err);
    }
    const sh2Traffic = sh2Obs.getTraffic();
    assertWindowInvariant(sh2Traffic, 'SH2.stopDuringPollReset');
    assert(sh2Hits === 2, `SH2 expected 2 server hits (1 initial + 1 retry), got ${sh2Hits}`);
    assert(
      sh2SurfacedErr !== null && /ECONNRESET|socket hang up/i.test(sh2SurfacedErr),
      `SH2 expected uncancelled stop-during-poll socket reset to surface visibly, got: ${sh2SurfacedErr}`,
    );
    assert(
      sh2Traffic.failed_active_polls === 1 &&
        sh2Traffic.failed_attempts === 1 &&
        sh2Traffic.transport_retries === 1 &&
        sh2Traffic.attempts_started === 2 &&
        sh2Traffic.requests === 0 &&
        sh2Traffic.pending_attempts === 0,
      `SH2 traffic accounting mismatch: ${JSON.stringify(sh2Traffic)}`,
    );
    results.sh2_stop_during_poll_socket_reset = {
      passed: true,
      server_hits: sh2Hits,
      surfaced_error: sh2SurfacedErr,
      traffic: sh2Traffic,
    };
    log('SH2 PASS: In-flight poll socket reset during stop() was NOT suppressed (failed_active_polls=1, failed_attempts=1, failure surfaced via throwIfFailed()).');

    // -------------------------------------------------------------------------
    // SH3a: Relative outside-repo runDir resolves cleanly to absolute; relative in-repo rejected
    // -------------------------------------------------------------------------
    const relOutside = path.join('..', 'spacetime-runtime', 'run-client', 'sh3-rel-synth-check');
    const resolvedOutside = assertPathOutsideRepo(relOutside, '--run-dir', REPO_ROOT);
    assert(
      path.isAbsolute(resolvedOutside) && !resolvedOutside.includes('..'),
      `SH3a outside runDir must resolve to clean absolute path, got ${resolvedOutside}`,
    );
    let inRepoErr = null;
    try {
      assertPathOutsideRepo(path.join(REPO_ROOT, 'spacetime', 'client', 'illegal-in-repo'), '--run-dir', REPO_ROOT);
    } catch (err) {
      inRepoErr = err instanceof Error ? err.message : String(err);
    }
    assert(inRepoErr !== null && inRepoErr.includes('strictly outside source repository'), `SH3a in-repo path must be rejected, got: ${inRepoErr}`);
    const relInRepoFromRepoRoot = path.relative(process.cwd(), path.join(REPO_ROOT, 'spacetime', 'tmp-run'));
    let relInRepoErr = null;
    try {
      assertPathOutsideRepo(relInRepoFromRepoRoot, '--run-dir', REPO_ROOT);
    } catch (err) {
      relInRepoErr = err instanceof Error ? err.message : String(err);
    }
    assert(relInRepoErr !== null && relInRepoErr.includes('strictly outside source repository'), `SH3a relative in-repo path must be rejected, got: ${relInRepoErr}`);
    assert(resolveExecutablePath('python3') === 'python3', 'SH3a bare PATH executable name must stay unchanged');
    assert(path.isAbsolute(resolveExecutablePath('./bin/spacetimedb-cli')), 'SH3a relative executable path must resolve to absolute');

    // -------------------------------------------------------------------------
    // SH3b: buildRetryStallCrossover severe-latency/retry co-occurrence wording is platform-neutral
    // -------------------------------------------------------------------------
    const fakeSevereSamples = [
      ...Array.from({ length: 60 }, () => 2550),
      ...Array.from({ length: 20 }, () => 25),
    ];
    const fakeUntaggedSamples = Array.from({ length: 20 }, () => 25);
    const crossover = buildRetryStallCrossover({
      modeName: 'pg-pull',
      workloadLabel: 'bounded_multi_worker_burst',
      cmdTraffic: {
        attempts_started: 80,
        failed_attempts: 0,
        pending_attempts: 0,
        requests: 80,
        transport_retries: 0,
        req_body_bytes: 0,
        res_body_bytes: 0,
        tcp_bytes_written: 0,
        tcp_bytes_read: 0,
        measurement_boundary: 'test',
      },
      obsTraffic: { transport_retries: 1, failed_active_polls: 0 },
      transitionsWithCmdRetry: 0,
      transitionsWithObsRetry: 60,
      allCmdToVisibleMs: fakeSevereSamples,
      unaffectedCmdToVisibleMs: fakeUntaggedSamples,
    });
    const note = String(crossover.interpretation_note ?? '');
    assert(crossover.timing_based_stall_dominated === true, 'SH3b expected timing_based_stall_dominated=true for 60/80 >= 1000ms with retry');
    assert(crossover.samples_at_or_above_1000ms === 60 && crossover.samples_at_or_above_1000ms_fraction === 0.75, 'SH3b severe sample counts mismatch');
    assert(!/windows/i.test(note), `SH3b interpretation_note must be platform-neutral (no hardcoded Windows claim): ${note}`);
    assert(
      /co-occur/i.test(note) && /root-cause attribution/i.test(note),
      `SH3b interpretation_note must state co-occurrence limitation explicitly: ${note}`,
    );

    results.sh3_relative_paths_and_neutral_wording = {
      passed: true,
      resolved_outside_path_is_absolute: path.isAbsolute(resolvedOutside),
      in_repo_rejected: true,
      relative_in_repo_rejected: true,
      bare_path_bin_preserved: true,
      timing_based_stall_dominated: crossover.timing_based_stall_dominated,
      interpretation_note_platform_neutral: !/windows/i.test(note),
      interpretation_note: note,
    };
    log('SH3 PASS: Relative outside/in-repo runDir containment and platform-neutral co-occurrence wording verified.');

    const report = {
      suite: 'swarmarium_client_synthetic_failures',
      timestamp_utc: new Date().toISOString(),
      node_version: process.version,
      loopback_url: baseUrl,
      passed: true,
      checks: results,
    };

    if (outJson) {
      fs.mkdirSync(path.dirname(outJson), { recursive: true });
      fs.writeFileSync(outJson, `${JSON.stringify(report, null, 2)}\n`, 'utf8');
      log(`Wrote synthetic proof report to ${outJson}`);
    }
    log('ALL SYNTHETIC FAILURE, DEADLINE, WINDOW & PATH CHECKS (B1/B2/B4/T1/T2/T3/W1/SH2/SH3) PASSED.');
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

main().catch((err) => {
  process.stderr.write(`SYNTHETIC PROOF FAILED: ${err instanceof Error ? err.message : String(err)}\n`);
  process.exitCode = 1;
});
