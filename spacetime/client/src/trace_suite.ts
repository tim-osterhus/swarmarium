import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { URL, fileURLToPath } from 'node:url';
import { parseCliArgs, getStringFlag, getIntFlag, getBoolFlag } from './args.js';
import { SecretRedactor, tokenFingerprint } from './redact.js';
import {
  SwarmariumHttpClient,
  StdbHttpAdminClient,
} from './http_client.js';
import { DEFAULT_TEST_ACTORS, SwarmariumAdminHelper } from './admin_helpers.js';
import {
  ManagedGatewayServer,
  ManagedStdbServer,
  assertPathOutsideRepo,
  defaultCliBin,
  defaultEngineBin,
  defaultPythonBin,
  defaultRunDir,
  resolveExecutablePath,
} from './managed_harness.js';
import { NativeSubscriber } from './subscriber.js';
import {
  DbConnection,
  type ErrorContext,
  type SubscriptionEventContext,
} from './module_bindings/index.js';
import {
  hrNowNs,
  nsToMs,
  roundMs,
  runSnapshotOnlyNegativeControl,
  validateCursorContinuity,
  type ObservedEventRecord,
} from './stats.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const CLIENT_DIR = path.resolve(__dirname, '..');
const REPO_ROOT = path.resolve(CLIENT_DIR, '..', '..');

const ARTIFACT_SHA_1 = 'a'.repeat(64);
const ARTIFACT_SHA_2 = 'b'.repeat(64);

const PRIVATE_MODULE_TABLES = [
  'actors',
  'audit_events',
  'idempotency_records',
  'identity_bindings',
  'owner_meta',
  'reader_grants',
  'reviews',
  'seq_counter',
  'submissions',
  'work_orders',
] as const;

interface HttpSqlProbeResult {
  status: number;
  rejected: boolean;
  rows_returned: number;
  error: string | null;
}

interface WsSubscribeProbeResult {
  rejected: boolean;
  rows_returned: number;
  error: string | null;
}

async function probeDirectHttpSql(params: {
  stdbUrl: string;
  stdbDb: string;
  token: string;
  sql: string;
  redactor: SecretRedactor;
  timeoutMs?: number;
}): Promise<HttpSqlProbeResult> {
  const base = params.stdbUrl.endsWith('/') ? params.stdbUrl : `${params.stdbUrl}/`;
  const url = new URL(`/v1/database/${encodeURIComponent(params.stdbDb)}/sql`, base);
  const bodyBuf = Buffer.from(params.sql, 'utf8');
  const timeoutMs = params.timeoutMs ?? 5_000;

  return await new Promise<HttpSqlProbeResult>((resolve, reject) => {
    const req = http.request(
      {
        protocol: url.protocol,
        hostname: url.hostname,
        port: url.port ? Number(url.port) : 80,
        path: `${url.pathname}${url.search}`,
        method: 'POST',
        headers: {
          Authorization: `Bearer ${params.token}`,
          'Content-Type': 'text/plain',
          Accept: 'application/json',
          Connection: 'close',
          'Content-Length': String(bodyBuf.byteLength),
        },
        agent: false,
        timeout: timeoutMs,
      },
      (res) => {
        const chunks: Buffer[] = [];
        res.on('data', (chunk: Buffer) => chunks.push(chunk));
        res.on('end', () => {
          const status = res.statusCode ?? 0;
          const text = Buffer.concat(chunks).toString('utf8').trim();
          if (status === 200) {
            let rowsReturned = 0;
            try {
              const parsed = JSON.parse(text) as unknown;
              if (Array.isArray(parsed)) {
                for (const rs of parsed) {
                  if (rs && typeof rs === 'object' && Array.isArray((rs as { rows?: unknown[] }).rows)) {
                    rowsReturned += (rs as { rows: unknown[] }).rows.length;
                  }
                }
              }
            } catch {
              resolve({
                status,
                rejected: false,
                rows_returned: 0,
                error: 'HTTP 200 non-JSON SQL response',
              });
              return;
            }
            resolve({
              status,
              rejected: false,
              rows_returned: rowsReturned,
              error: null,
            });
            return;
          }
          const snippet = params.redactor.redactText(text).replace(/\s+/g, ' ').slice(0, 160);
          resolve({
            status,
            rejected: true,
            rows_returned: 0,
            error: snippet || `HTTP ${status}`,
          });
        });
      },
    );
    req.on('timeout', () => {
      req.destroy(new Error(`HTTP SQL probe timed out after ${timeoutMs}ms`));
    });
    req.on('error', (err) => {
      reject(new Error(`HTTP SQL probe failed: ${params.redactor.sanitizeError(err)}`));
    });
    req.end(bodyBuf);
  });
}

async function probeDirectWsSubscribe(params: {
  stdbUrl: string;
  stdbDb: string;
  token: string;
  sql: string;
  redactor: SecretRedactor;
  timeoutMs?: number;
}): Promise<WsSubscribeProbeResult> {
  const timeoutMs = params.timeoutMs ?? 5_000;
  let conn: DbConnection | null = null;
  try {
    return await new Promise<WsSubscribeProbeResult>((resolve, reject) => {
      let settled = false;
      const finish = (res: WsSubscribeProbeResult) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          resolve(res);
        }
      };
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          reject(new Error(`WS subscribe probe timed out after ${timeoutMs}ms for query "${params.sql}"`));
        }
      }, timeoutMs);

      const formatErr = (ev: unknown): string => {
        const raw =
          ev instanceof Error
            ? ev.message
            : typeof ev === 'string'
              ? ev
              : ev && typeof ev === 'object' && 'message' in ev
                ? String((ev as { message: unknown }).message)
                : String(ev ?? 'SubscriptionError');
        return params.redactor.redactText(raw).replace(/\s+/g, ' ').slice(0, 160);
      };

      conn = DbConnection.builder()
        .withUri(params.stdbUrl)
        .withDatabaseName(params.stdbDb)
        .withToken(params.token)
        .withCompression('gzip')
        .withConfirmedReads(true)
        .onConnect((c: DbConnection) => {
          c.subscriptionBuilder()
            .onApplied((ctx: SubscriptionEventContext) => {
              let rows = 0;
              for (const _row of ctx.db.myEvents.iter()) {
                rows += 1;
              }
              finish({ rejected: false, rows_returned: rows, error: null });
            })
            .onError((ctx: ErrorContext) => {
              finish({ rejected: true, rows_returned: 0, error: formatErr(ctx.event) });
            })
            .subscribe([params.sql]);
        })
        .onConnectError((_ctx: ErrorContext, err: Error) => {
          finish({ rejected: true, rows_returned: 0, error: formatErr(err) });
        })
        .onDisconnect((_ctx: ErrorContext, err?: Error) => {
          if (!settled) {
            finish({
              rejected: true,
              rows_returned: 0,
              error: formatErr(err ?? 'disconnected_during_subscribe'),
            });
          }
        })
        .build();
    });
  } finally {
    if (conn) {
      try {
        (conn as DbConnection).disconnect();
      } catch {
        // Ignore teardown errors.
      }
    }
  }
}

const ACTOR_TOKENS = Object.fromEntries(DEFAULT_TEST_ACTORS.map((a) => [a.actor_id, a.token])) as Record<
  string,
  string
>;

interface RestartCheckpointFile {
  identity_hex: string;
  token: string;
  cursor_before_restart: number;
  expected_replay_seqs: number[];
  pre_restart_latest_seq: number;
  work_order_id: string;
  next_expected_version: number;
}

class TraceLogger {
  private readonly lines: string[] = [];

  constructor(private readonly redactor: SecretRedactor) {}

  log(message: string): void {
    const clean = this.redactor.redactText(`[${new Date().toISOString()}] ${message}`);
    this.lines.push(clean);
    process.stdout.write(`${clean}\n`);
  }

  getText(): string {
    return `${this.lines.join('\n')}\n`;
  }
}

function assertCondition(cond: boolean, message: string): void {
  if (!cond) {
    throw new Error(`ASSERTION FAILED: ${message}`);
  }
}

function assertOutsideRepo(filePath: string, label: string): void {
  const resolved = path.resolve(filePath);
  const rel = path.relative(REPO_ROOT, resolved);
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    throw new Error(`${label} must be strictly outside source repository (${REPO_ROOT}); got ${resolved}`);
  }
}

async function getLatestAuditSeq(httpClient: SwarmariumHttpClient, afterSeq = 0): Promise<number> {
  let cursor = afterSeq;
  while (true) {
    const resp = await httpClient.listAuditEvents(ACTOR_TOKENS['reader-1']!, {
      afterSeq: cursor,
      limit: 1000,
    });
    const events = resp.body.events ?? [];
    if (events.length === 0) {
      return cursor;
    }
    const last = events[events.length - 1]!;
    cursor = Number(last.seq);
    if (events.length < 1000) {
      return cursor;
    }
  }
}

async function fetchAuditRange(
  httpClient: SwarmariumHttpClient,
  afterSeq: number,
): Promise<ObservedEventRecord[]> {
  const collected: ObservedEventRecord[] = [];
  let cursor = afterSeq;
  while (true) {
    const resp = await httpClient.listAuditEvents(ACTOR_TOKENS['reader-1']!, {
      afterSeq: cursor,
      limit: 1000,
    });
    const events = resp.body.events ?? [];
    if (events.length === 0) {
      break;
    }
    for (const ev of events) {
      collected.push({
        seq: Number(ev.seq),
        event_type: String(ev.event_type),
        work_order_id: String(ev.work_order_id),
        actor_id: String(ev.actor_id),
        version: Number(ev.version),
        fence_token: Number(ev.fence_token),
        payload_json: JSON.stringify(ev.payload ?? {}),
        created_at_ms: Number(ev.created_at_ms),
      });
    }
    cursor = Number(events[events.length - 1]!.seq);
    if (events.length < 1000) {
      break;
    }
  }
  return collected;
}

async function runCoreSuites(params: {
  stdbUrl: string;
  stdbDb: string;
  gatewayUrl: string;
  admin: StdbHttpAdminClient;
  adminHelper: SwarmariumAdminHelper;
  httpClient: SwarmariumHttpClient;
  redactor: SecretRedactor;
  logger: TraceLogger;
  runTag: string;
}): Promise<{
  results: Record<string, unknown>;
  reconnectSub: NativeSubscriber;
  latestSeq: number;
  openWorkOrderId: string;
  openWorkOrderVersion: number;
}> {
  const { stdbUrl, stdbDb, admin, adminHelper, httpClient, redactor, logger, runTag } = params;

  // Ensure default actors exist and seed dedicated disposable trace actors.
  await adminHelper.seedDefaultActors(false);

  const revokableActorId = `trace-revokable-${runTag}`;
  const revokableActorToken = `swarm-trace-revokable-${runTag}`;
  redactor.register(revokableActorToken, 'trace_revokable_actor_token');
  await adminHelper.upsertActor({
    actorId: revokableActorId,
    displayName: 'Trace Revokable Reader',
    rawToken: revokableActorToken,
    permissions: ['work:read'],
    active: true,
  });

  const noReadActorId = `trace-noread-${runTag}`;
  const noReadActorToken = `swarm-trace-noread-${runTag}`;
  redactor.register(noReadActorToken, 'trace_noread_actor_token');
  await adminHelper.upsertActor({
    actorId: noReadActorId,
    displayName: 'Trace Creator Without Read',
    rawToken: noReadActorToken,
    permissions: ['work:create'],
    active: true,
  });

  // Mint distinct native SpacetimeDB subscriber identities.
  const idClient1 = await admin.mintIdentity('sub_client_1');
  const idClient2 = await admin.mintIdentity('sub_client_2');
  const idReconnect = await admin.mintIdentity('sub_reconnect');
  const idUnbound = await admin.mintIdentity('sub_unbound');
  const idNoRead = await admin.mintIdentity('sub_no_read');
  const idRevokable = await admin.mintIdentity('sub_revokable');

  await adminHelper.bindIdentity(idClient1.identity, 'reader-1');
  await adminHelper.bindIdentity(idClient2.identity, 'worker-a');
  await adminHelper.bindIdentity(idReconnect.identity, 'reader-1');
  await adminHelper.bindIdentity(idNoRead.identity, noReadActorId);
  await adminHelper.bindIdentity(idRevokable.identity, revokableActorId);
  // idUnbound intentionally left unbound!

  const sub1 = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idClient1.token,
    confirmedReads: true,
    label: 'client-1',
    redactor,
  });
  const sub2 = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idClient2.token,
    confirmedReads: true,
    label: 'client-2',
    redactor,
  });
  const subReconnect = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idReconnect.token,
    confirmedReads: true,
    label: 'reconnect-sub',
    redactor,
  });
  const subUnbound = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idUnbound.token,
    confirmedReads: true,
    label: 'unbound-sub',
    redactor,
  });
  const subNoRead = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idNoRead.token,
    confirmedReads: true,
    label: 'no-read-sub',
    redactor,
  });
  const subRevokable = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: idRevokable.token,
    confirmedReads: true,
    label: 'revokable-sub',
    redactor,
  });

  try {
    // =========================================================================
    // SUITE 1: Two-Client Native Subscription Trace (full 4-step lifecycle)
    // =========================================================================
    logger.log('Suite 1: Starting two-client native subscription trace...');
    const seqBeforeSuite1 = await getLatestAuditSeq(httpClient);
    const apply1 = await sub1.connectAndSubscribe({ afterSeq: seqBeforeSuite1 });
    const apply2 = await sub2.connectAndSubscribe({ afterSeq: seqBeforeSuite1 });
    assertCondition(
      apply1.identityHex !== apply2.identityHex,
      'Two-client trace requires two distinct SpacetimeDB subscriber identities',
    );
    assertCondition(apply1.cacheMatchesApplied && apply2.cacheMatchesApplied, 'Initial cache must match applied rows');

    const c1 = await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Two-client trace WO ${runTag}`,
      description: 'Full lifecycle native push verification',
      payload: { trace: runTag, step: 'suite1' },
      idempotencyKey: `trace-s1-create-${runTag}`,
    });
    const wo1Id = String(c1.body.work_order.work_order_id);

    const cl1 = await httpClient.claimWorkOrder(ACTOR_TOKENS['worker-a']!, wo1Id, {
      expectedVersion: 1,
      leaseSeconds: 300,
      idempotencyKey: `trace-s1-claim-${runTag}`,
    });
    const fence1 = Number(cl1.body.work_order.fence_token);

    await httpClient.submitWorkOrder(ACTOR_TOKENS['worker-a']!, wo1Id, {
      expectedVersion: 2,
      fenceToken: fence1,
      artifactRef: `git://trace/${runTag}/rev1`,
      artifactSha256: ARTIFACT_SHA_1,
      testEvidence: { suite: 'two-client', passed: true, count: 4 },
      idempotencyKey: `trace-s1-submit-${runTag}`,
    });

    await httpClient.reviewWorkOrder(ACTOR_TOKENS['reviewer-1']!, wo1Id, {
      expectedVersion: 3,
      submissionRevision: 1,
      artifactSha256: ARTIFACT_SHA_1,
      verdict: 'APPROVE',
      notes: 'Approved in native two-client trace',
      idempotencyKey: `trace-s1-review-${runTag}`,
    });

    const suite1ExpectedSeqs = [
      seqBeforeSuite1 + 1,
      seqBeforeSuite1 + 2,
      seqBeforeSuite1 + 3,
      seqBeforeSuite1 + 4,
    ];
    for (const targetSeq of suite1ExpectedSeqs) {
      await sub1.waitForSeq(targetSeq, 10_000);
      await sub2.waitForSeq(targetSeq, 10_000);
    }

    const s1Audit = await httpClient.listAuditEvents(ACTOR_TOKENS['reader-1']!, {
      workOrderId: wo1Id,
      afterSeq: 0,
      limit: 100,
    });
    const s1AuditEvents = s1Audit.body.events ?? [];
    assertCondition(s1AuditEvents.length === 4, `Expected 4 audit events for ${wo1Id}, got ${s1AuditEvents.length}`);

    const sub1Events = suite1ExpectedSeqs.map((s) => sub1.getObservedEvent(s)!);
    const sub2Events = suite1ExpectedSeqs.map((s) => sub2.getObservedEvent(s)!);
    const sub1Continuity = validateCursorContinuity({
      cursorBefore: seqBeforeSuite1,
      expectedThroughSeq: seqBeforeSuite1 + 4,
      observedEvents: sub1Events,
    });
    const sub2Continuity = validateCursorContinuity({
      cursorBefore: seqBeforeSuite1,
      expectedThroughSeq: seqBeforeSuite1 + 4,
      observedEvents: sub2Events,
    });
    assertCondition(sub1Continuity.passed, `Client-1 continuity failed: ${sub1Continuity.reasons.join('; ')}`);
    assertCondition(sub2Continuity.passed, `Client-2 continuity failed: ${sub2Continuity.reasons.join('; ')}`);
    assertCondition(sub1.duplicateCount === 0, `Client-1 observed duplicates: ${sub1.duplicateCount}`);
    assertCondition(sub2.duplicateCount === 0, `Client-2 observed duplicates: ${sub2.duplicateCount}`);

    // Verify exact field parity with HTTP /v1/work-orders/{id}/audit
    const expectedTypes = [
      'WORK_ORDER_CREATED',
      'WORK_ORDER_CLAIMED',
      'WORK_ORDER_SUBMITTED',
      'WORK_ORDER_REVIEWED',
    ];
    for (let i = 0; i < 4; i += 1) {
      const a = s1AuditEvents[i]!;
      const e1 = sub1Events[i]!;
      const e2 = sub2Events[i]!;
      assertCondition(e1.event_type === expectedTypes[i], `Unexpected event_type ${e1.event_type}`);
      assertCondition(
        e1.seq === Number(a.seq) &&
          e2.seq === Number(a.seq) &&
          e1.work_order_id === String(a.work_order_id) &&
          e2.work_order_id === String(a.work_order_id) &&
          e1.actor_id === String(a.actor_id) &&
          e1.version === Number(a.version) &&
          e1.fence_token === Number(a.fence_token),
        `Native my_events row mismatch against gateway audit at seq=${e1.seq}`,
      );
    }

    const suite1Summary = {
      passed: true,
      client1_identity: apply1.identityHex,
      client2_identity: apply2.identityHex,
      work_order_id: wo1Id,
      observed_seqs: suite1ExpectedSeqs,
      event_types: expectedTypes,
      client1_duplicates: sub1.duplicateCount,
      client2_duplicates: sub2.duplicateCount,
      client1_continuity: sub1Continuity,
      client2_continuity: sub2Continuity,
    };
    logger.log(`Suite 1 PASS: Both clients observed seqs [${suite1ExpectedSeqs.join(', ')}] with 0 loss / 0 dup.`);

    // =========================================================================
    // SUITE 2: Same-Identity Reconnect + Intervening Transitions + Negative Control
    // =========================================================================
    logger.log('Suite 2: Starting same-identity reconnect + intervening transitions + negative control...');
    const recInitApply = await subReconnect.connectAndSubscribe({ afterSeq: 0 });
    const initialReconnectIdentity = recInitApply.identityHex;

    const c2 = await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Reconnect trace WO ${runTag}`,
      description: 'Intervening transition cursor catch-up test',
      payload: { trace: runTag, step: 'suite2' },
      idempotencyKey: `trace-s2-create-${runTag}`,
    });
    const wo2Id = String(c2.body.work_order.work_order_id);
    const seqBeforeDisconnect = seqBeforeSuite1 + 5;
    await subReconnect.waitForSeq(seqBeforeDisconnect, 10_000);
    assertCondition(
      subReconnect.lastSeenSeq === seqBeforeDisconnect,
      `Expected lastSeenSeq=${seqBeforeDisconnect} before disconnect, got ${subReconnect.lastSeenSeq}`,
    );

    // Cleanly disconnect subscriber (awaits onDisconnect).
    await subReconnect.disconnect();
    assertCondition(!subReconnect.isConnected, 'subReconnect should be disconnected');

    // Execute 3 ACTUAL intervening transitions via gateway while disconnected!
    const cl2 = await httpClient.claimWorkOrder(ACTOR_TOKENS['worker-a']!, wo2Id, {
      expectedVersion: 1,
      leaseSeconds: 300,
      idempotencyKey: `trace-s2-claim1-${runTag}`,
    });
    const fence2 = Number(cl2.body.work_order.fence_token);

    await httpClient.submitWorkOrder(ACTOR_TOKENS['worker-a']!, wo2Id, {
      expectedVersion: 2,
      fenceToken: fence2,
      artifactRef: `git://trace/${runTag}/s2-rev1`,
      artifactSha256: ARTIFACT_SHA_1,
      testEvidence: { suite: 'reconnect', rev: 1 },
      idempotencyKey: `trace-s2-submit1-${runTag}`,
    });

    await httpClient.reviewWorkOrder(ACTOR_TOKENS['reviewer-1']!, wo2Id, {
      expectedVersion: 3,
      submissionRevision: 1,
      artifactSha256: ARTIFACT_SHA_1,
      verdict: 'REQUEST_CHANGES',
      notes: 'Intervening review requesting changes while subscriber disconnected',
      idempotencyKey: `trace-s2-review1-${runTag}`,
    });

    const seqAfterIntervening = seqBeforeDisconnect + 3;

    // Reconnect with the EXACT SAME identity token and explicit application cursor!
    const reconnectStartNs = hrNowNs();
    const recApply = await subReconnect.reconnectSameIdentity({ afterSeq: seqBeforeDisconnect });
    const reconnectCaughtUpMs = nsToMs(hrNowNs() - reconnectStartNs);

    assertCondition(
      recApply.identityHex === initialReconnectIdentity,
      `Identity changed across reconnect: ${initialReconnectIdentity} -> ${recApply.identityHex}`,
    );
    assertCondition(
      recApply.sqlQuery === `SELECT * FROM my_events WHERE seq > ${seqBeforeDisconnect}`,
      `Unexpected cursor SQL: ${recApply.sqlQuery}`,
    );
    assertCondition(recApply.cacheMatchesApplied, 'Reconnected cache must match applied rows');

    const reconnectContinuity = validateCursorContinuity({
      cursorBefore: seqBeforeDisconnect,
      expectedThroughSeq: seqAfterIntervening,
      observedEvents: recApply.appliedEvents,
    });
    assertCondition(
      reconnectContinuity.passed,
      `Same-identity cursor catch-up failed: ${reconnectContinuity.reasons.join('; ')}`,
    );
    assertCondition(
      subReconnect.duplicateCount === 0,
      `Expected 0 duplicates across cursor reconnect, got ${subReconnect.duplicateCount}`,
    );
    assertCondition(
      subReconnect.lastSeenSeq === seqAfterIntervening,
      `Expected cursor caught up to ${seqAfterIntervening}, got ${subReconnect.lastSeenSeq}`,
    );

    // Mandatory Snapshot-Only Negative Control (MUST FAIL cursor continuity validation!).
    const wo2Detail = await httpClient.getWorkOrder(ACTOR_TOKENS['reader-1']!, wo2Id);
    const snapshotNegativeControl = runSnapshotOnlyNegativeControl({
      cursorBefore: seqBeforeDisconnect,
      actualInterveningEvents: recApply.appliedEvents,
      latestSnapshotWorkOrder: {
        work_order_id: String(wo2Detail.body.work_order.work_order_id),
        status: String(wo2Detail.body.work_order.status),
        version: Number(wo2Detail.body.work_order.version),
      },
    });
    assertCondition(
      snapshotNegativeControl.passed_negative_control,
      'Snapshot-only negative control MUST fail cursor continuity validation',
    );
    assertCondition(
      !snapshotNegativeControl.validator_result.passed,
      'Naive snapshot-only check erroneously passed validator',
    );

    // Post-reconnect live push verification (S3 > S2).
    await httpClient.claimWorkOrder(ACTOR_TOKENS['worker-b']!, wo2Id, {
      expectedVersion: 4,
      leaseSeconds: 300,
      idempotencyKey: `trace-s2-claim2-${runTag}`,
    });
    const seqPostReconnectLive = seqAfterIntervening + 1;
    await subReconnect.waitForSeq(seqPostReconnectLive, 10_000);
    const livePostEvent = subReconnect.getObservedEvent(seqPostReconnectLive);
    assertCondition(
      livePostEvent !== undefined &&
        livePostEvent.event_type === 'WORK_ORDER_CLAIMED' &&
        livePostEvent.actor_id === 'worker-b',
      `Post-reconnect live push mismatch at seq=${seqPostReconnectLive}`,
    );
    assertCondition(subReconnect.duplicateCount === 0, 'Unexpected duplicate on post-reconnect live push');

    const suite2Summary = {
      passed: true,
      initial_identity: initialReconnectIdentity,
      reconnected_identity: recApply.identityHex,
      same_identity_verified: recApply.identityHex === initialReconnectIdentity,
      cursor_before_disconnect: seqBeforeDisconnect,
      cursor_sql: recApply.sqlQuery,
      intervening_expected_through_seq: seqAfterIntervening,
      intervening_replayed_seqs: recApply.appliedEvents.map((e) => e.seq),
      reconnect_to_caught_up_ms: roundMs(reconnectCaughtUpMs),
      cursor_continuity: reconnectContinuity,
      snapshot_only_negative_control: snapshotNegativeControl,
      post_reconnect_live_push_seq: seqPostReconnectLive,
      duplicates: subReconnect.duplicateCount,
    };
    logger.log(
      `Suite 2 PASS: Same-identity reconnect (${roundMs(reconnectCaughtUpMs)}ms) caught up [${recApply.appliedEvents.map((e) => e.seq).join(', ')}], snapshot-only negative control FAILED as required (missed [${snapshotNegativeControl.validator_result.missing_seqs.join(', ')}]), live push seq=${seqPostReconnectLive} received.`,
    );

    // =========================================================================
    // SUITE 3: Identity Authorization & Live Revocation Matrix (connected + post-reconnect)
    // =========================================================================
    logger.log('Suite 3: Starting identity authorization & live revocation matrix...');
    let currentSeq = seqPostReconnectLive;

    // 3A: Unbound / unregistered identity -> 0 rows connected & post-reconnect.
    const unboundApply1 = await subUnbound.connectAndSubscribe({ afterSeq: 0 });
    assertCondition(
      unboundApply1.appliedRowsCount === 0,
      `Unbound identity received ${unboundApply1.appliedRowsCount} rows on initial subscribe`,
    );

    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix unbound check ${runTag}`,
      idempotencyKey: `trace-s3-unbound-1-${runTag}`,
    });
    currentSeq += 1;
    await sub1.waitForSeq(currentSeq, 10_000); // Positive control confirms event committed & pushed.
    const unboundQuiet1 = await subUnbound.waitForQuiet(400);
    assertCondition(
      unboundQuiet1.newInsertsDuringQuiet === 0 && subUnbound.arrivalHistory.length === 0,
      `Unbound identity received ${unboundQuiet1.newInsertsDuringQuiet} live inserts while connected`,
    );

    await subUnbound.disconnect();
    const unboundApply2 = await subUnbound.reconnectSameIdentity({ afterSeq: 0 });
    assertCondition(
      unboundApply2.appliedRowsCount === 0,
      `Unbound identity received ${unboundApply2.appliedRowsCount} rows after reconnect`,
    );
    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix unbound reconnect check ${runTag}`,
      idempotencyKey: `trace-s3-unbound-2-${runTag}`,
    });
    currentSeq += 1;
    await sub1.waitForSeq(currentSeq, 10_000);
    const unboundQuiet2 = await subUnbound.waitForQuiet(400);
    assertCondition(
      unboundQuiet2.newInsertsDuringQuiet === 0 && subUnbound.arrivalHistory.length === 0,
      `Unbound identity received live inserts after reconnect`,
    );

    // 3B: Mismatched actor identity (bound to actor WITHOUT work:read) -> 0 rows connected & post-reconnect.
    const noReadApply1 = await subNoRead.connectAndSubscribe({ afterSeq: 0 });
    assertCondition(
      noReadApply1.appliedRowsCount === 0,
      `Non-read actor identity received ${noReadApply1.appliedRowsCount} rows on initial subscribe`,
    );
    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix no-read check ${runTag}`,
      idempotencyKey: `trace-s3-noread-1-${runTag}`,
    });
    currentSeq += 1;
    await sub1.waitForSeq(currentSeq, 10_000);
    const noReadQuiet1 = await subNoRead.waitForQuiet(400);
    assertCondition(
      noReadQuiet1.newInsertsDuringQuiet === 0 && subNoRead.arrivalHistory.length === 0,
      `Non-read actor identity received live inserts while connected`,
    );

    await subNoRead.disconnect();
    const noReadApply2 = await subNoRead.reconnectSameIdentity({ afterSeq: 0 });
    assertCondition(
      noReadApply2.appliedRowsCount === 0,
      `Non-read actor identity received ${noReadApply2.appliedRowsCount} rows after reconnect`,
    );
    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix no-read reconnect check ${runTag}`,
      idempotencyKey: `trace-s3-noread-2-${runTag}`,
    });
    currentSeq += 1;
    await sub1.waitForSeq(currentSeq, 10_000);
    const noReadQuiet2 = await subNoRead.waitForQuiet(400);
    assertCondition(
      noReadQuiet2.newInsertsDuringQuiet === 0 && subNoRead.arrivalHistory.length === 0,
      `Non-read actor identity received live inserts after reconnect`,
    );

    // 3C: Revoked identity -> receives pre-revoke live event, then 0 new events connected & post-reconnect.
    const revApply1 = await subRevokable.connectAndSubscribe({ afterSeq: 0 });
    const revInitialIdentity = revApply1.identityHex;
    assertCondition(
      revApply1.appliedRowsCount >= currentSeq,
      `Authorized revokable subscriber expected >= ${currentSeq} initial rows, got ${revApply1.appliedRowsCount}`,
    );

    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix pre-revoke check ${runTag}`,
      idempotencyKey: `trace-s3-prerevoke-${runTag}`,
    });
    currentSeq += 1;
    const preRevokeSeq = currentSeq;
    await subRevokable.waitForSeq(preRevokeSeq, 10_000);
    await sub1.waitForSeq(preRevokeSeq, 10_000);
    const cacheCountBeforeRevoke = subRevokable.getCurrentCacheEventsSorted().length;
    assertCondition(
      cacheCountBeforeRevoke > 0,
      `Expected > 0 cached rows before live revocation, got ${cacheCountBeforeRevoke}`,
    );
    const connectedBeforeRevoke = subRevokable.isConnected;
    assertCondition(
      connectedBeforeRevoke === true,
      'REVOCATION PROOF INVALID: revokable subscriber was not connected before live revocation',
    );

    // Revoke work:read grant WHILE subRevokable REMAINS CONNECTED!
    await adminHelper.revokeActorPermission(revokableActorId, 'work:read');
    const deletesObservedOnRevoke = await subRevokable.waitForAtLeastDeletes(cacheCountBeforeRevoke, 3_000);
    const cacheCountAfterRevokeConnected = subRevokable.getCurrentCacheEventsSorted().length;
    assertCondition(
      deletesObservedOnRevoke === cacheCountBeforeRevoke,
      `REVOCATION EVICTION MISMATCH: expected ${cacheCountBeforeRevoke} onDelete events on live revoke, observed ${deletesObservedOnRevoke}`,
    );
    assertCondition(
      cacheCountAfterRevokeConnected === 0,
      `REVOCATION CACHE BREACH: expected 0 cached rows after live revoke while connected, got ${cacheCountAfterRevokeConnected}`,
    );
    const connectedAfterEviction = subRevokable.isConnected;
    assertCondition(
      connectedAfterEviction === true,
      'REVOCATION PROOF INVALID: revokable subscriber disconnected during live eviction (empty cache must not be disconnect-induced)',
    );

    // Trigger a new transition while revoked subscriber is STILL connected.
    await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix post-revoke connected check ${runTag}`,
      idempotencyKey: `trace-s3-postrevoke-conn-${runTag}`,
    });
    currentSeq += 1;
    const postRevokeConnectedSeq = currentSeq;
    await sub1.waitForSeq(postRevokeConnectedSeq, 10_000); // Positive control observes event live!
    const revQuietConnected = await subRevokable.waitForQuiet(500);
    const connectedAfterPostRevokeQuietWindow = subRevokable.isConnected;
    assertCondition(
      connectedAfterPostRevokeQuietWindow === true,
      'REVOCATION PROOF INVALID: revokable subscriber disconnected during post-revoke connected quiet window',
    );
    assertCondition(
      revQuietConnected.newInsertsDuringQuiet === 0 &&
        subRevokable.getObservedEvent(postRevokeConnectedSeq) === undefined,
      `REVOCATION BREACH: revoked subscriber received seq=${postRevokeConnectedSeq} while connected!`,
    );

    // Disconnect and reconnect revoked subscriber with the SAME identity token.
    await subRevokable.disconnect();
    const revApply2 = await subRevokable.reconnectSameIdentity({ afterSeq: 0 });
    const connectedAfterReconnect = subRevokable.isConnected;
    assertCondition(
      connectedAfterReconnect === true,
      'REVOCATION PROOF INVALID: revokable subscriber was not connected immediately after same-identity reconnect',
    );
    assertCondition(
      revApply2.identityHex === revInitialIdentity,
      'Revoked reconnect must preserve same identity',
    );
    assertCondition(
      revApply2.appliedRowsCount === 0,
      `REVOCATION BREACH: revoked subscriber received ${revApply2.appliedRowsCount} rows on reconnect!`,
    );

    // Trigger another transition after revoked subscriber reconnected.
    const woForRestartPrep = await httpClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Auth matrix post-revoke reconnect & restart seed ${runTag}`,
      idempotencyKey: `trace-s3-postrevoke-reconn-${runTag}`,
    });
    const restartWoId = String(woForRestartPrep.body.work_order.work_order_id);
    currentSeq += 1;
    const postRevokeReconnectSeq = currentSeq;
    await sub1.waitForSeq(postRevokeReconnectSeq, 10_000);
    await subReconnect.waitForSeq(postRevokeReconnectSeq, 10_000);
    const revQuietReconnected = await subRevokable.waitForQuiet(500);
    const connectedAfterPostReconnectQuietWindow = subRevokable.isConnected;
    assertCondition(
      connectedAfterPostReconnectQuietWindow === true,
      'REVOCATION PROOF INVALID: revokable subscriber disconnected during post-reconnect quiet window',
    );
    assertCondition(
      revQuietReconnected.newInsertsDuringQuiet === 0 &&
        subRevokable.getObservedEvent(postRevokeReconnectSeq) === undefined &&
        subRevokable.getCurrentCacheEventsSorted().length === 0,
      `REVOCATION BREACH: revoked subscriber received seq=${postRevokeReconnectSeq} after reconnect!`,
    );

    // 3D: Negative private-table coverage for a genuine authorized non-owner reader (idClient1 -> reader-1).
    logger.log('Suite 3D: Verifying authorized non-owner reader positive my_events control + private table denial...');
    const positiveHttpSql = await probeDirectHttpSql({
      stdbUrl,
      stdbDb,
      token: idClient1.token,
      sql: 'SELECT * FROM my_events',
      redactor,
    });
    assertCondition(
      positiveHttpSql.status === 200 && !positiveHttpSql.rejected && positiveHttpSql.rows_returned >= 1,
      `Authorized non-owner HTTP SQL positive control on my_events failed: status=${positiveHttpSql.status}, rows=${positiveHttpSql.rows_returned}, error=${positiveHttpSql.error}`,
    );

    const positiveWsSub = await probeDirectWsSubscribe({
      stdbUrl,
      stdbDb,
      token: idClient1.token,
      sql: 'SELECT * FROM my_events',
      redactor,
    });
    assertCondition(
      !positiveWsSub.rejected && positiveWsSub.rows_returned >= 1,
      `Authorized non-owner WS subscribe positive control on my_events failed: rejected=${positiveWsSub.rejected}, rows=${positiveWsSub.rows_returned}, error=${positiveWsSub.error}`,
    );

    const privateTableOutcomes: Record<
      string,
      { http_sql: HttpSqlProbeResult; ws_subscribe: WsSubscribeProbeResult }
    > = {};
    let totalPrivateRowsReturned = 0;

    for (const tableName of PRIVATE_MODULE_TABLES) {
      const sql = `SELECT * FROM ${tableName}`;
      const httpProbe = await probeDirectHttpSql({
        stdbUrl,
        stdbDb,
        token: idClient1.token,
        sql,
        redactor,
      });
      const wsProbe = await probeDirectWsSubscribe({
        stdbUrl,
        stdbDb,
        token: idClient1.token,
        sql,
        redactor,
      });
      totalPrivateRowsReturned += httpProbe.rows_returned + wsProbe.rows_returned;
      privateTableOutcomes[tableName] = {
        http_sql: httpProbe,
        ws_subscribe: wsProbe,
      };
      assertCondition(
        httpProbe.rejected && httpProbe.rows_returned === 0,
        `PRIVATE TABLE BREACH (HTTP SQL): non-owner authorized reader accessed ${tableName} (status=${httpProbe.status}, rows=${httpProbe.rows_returned})`,
      );
      assertCondition(
        wsProbe.rejected && wsProbe.rows_returned === 0,
        `PRIVATE TABLE BREACH (WS subscribe): non-owner authorized reader subscribed to ${tableName} (rows=${wsProbe.rows_returned})`,
      );
    }

    const suite3Summary = {
      passed: true,
      authorized_positive_control: {
        identity: apply1.identityHex,
        observed_through_seq: sub1.lastSeenSeq,
        duplicates: sub1.duplicateCount,
      },
      unbound_identity: {
        identity: unboundApply1.identityHex,
        initial_applied_rows: unboundApply1.appliedRowsCount,
        connected_live_inserts: unboundQuiet1.newInsertsDuringQuiet,
        reconnected_applied_rows: unboundApply2.appliedRowsCount,
        reconnected_live_inserts: unboundQuiet2.newInsertsDuringQuiet,
        total_events_ever_received: subUnbound.arrivalHistory.length,
      },
      mismatched_non_read_actor_identity: {
        identity: noReadApply1.identityHex,
        actor_id: noReadActorId,
        actor_permissions: ['work:create'],
        initial_applied_rows: noReadApply1.appliedRowsCount,
        connected_live_inserts: noReadQuiet1.newInsertsDuringQuiet,
        reconnected_applied_rows: noReadApply2.appliedRowsCount,
        reconnected_live_inserts: noReadQuiet2.newInsertsDuringQuiet,
        total_events_ever_received: subNoRead.arrivalHistory.length,
      },
      revoked_identity: {
        identity: revInitialIdentity,
        actor_id: revokableActorId,
        pre_revoke_applied_rows: revApply1.appliedRowsCount,
        pre_revoke_live_seq_observed: preRevokeSeq,
        cache_rows_before_revoke: cacheCountBeforeRevoke,
        connected_before_revoke: connectedBeforeRevoke,
        v2_17_on_delete_events_on_live_revoke: deletesObservedOnRevoke,
        cache_rows_after_revoke_connected: cacheCountAfterRevokeConnected,
        connected_after_eviction: connectedAfterEviction,
        post_revoke_connected_seq_missed_by_revoked: postRevokeConnectedSeq,
        post_revoke_connected_new_inserts: revQuietConnected.newInsertsDuringQuiet,
        connected_after_post_revoke_quiet_window: connectedAfterPostRevokeQuietWindow,
        post_revoke_reconnected_applied_rows: revApply2.appliedRowsCount,
        connected_after_reconnect: connectedAfterReconnect,
        post_revoke_reconnected_seq_missed_by_revoked: postRevokeReconnectSeq,
        post_revoke_reconnected_new_inserts: revQuietReconnected.newInsertsDuringQuiet,
        connected_after_post_reconnect_quiet_window: connectedAfterPostReconnectQuietWindow,
        v2_17_revocation_semantics_note:
          `Observed runtime semantics (SpacetimeDB v2.17 query-builder rightSemijoin view reader_grants -> audit_events): ` +
          `pre-revoke cache had ${cacheCountBeforeRevoke} rows; atomic reader_grants deletion emitted ${deletesObservedOnRevoke} ` +
          `onDelete events and left ${cacheCountAfterRevokeConnected} cached rows while connected; ` +
          `post-revoke connected transition delivered ${revQuietConnected.newInsertsDuringQuiet} inserts; ` +
          `reconnect applied ${revApply2.appliedRowsCount} rows and post-reconnect transition delivered ${revQuietReconnected.newInsertsDuringQuiet} inserts.`,
      },
      private_table_access_denial: {
        passed: true,
        authorized_non_owner_identity: idClient1.identity,
        authorized_actor_id: 'reader-1',
        positive_my_events_control: {
          http_sql: positiveHttpSql,
          ws_subscribe: positiveWsSub,
        },
        private_tables_tested: PRIVATE_MODULE_TABLES.length,
        all_http_sql_rejected: true,
        all_ws_subscribe_rejected: true,
        total_private_rows_returned: totalPrivateRowsReturned,
        tables: privateTableOutcomes,
      },
    };
    logger.log(
      `Suite 3 PASS: Unbound=0/0, Non-Read=0/0, Revoked(pre=${preRevokeSeq}, onDelete=${deletesObservedOnRevoke}/${cacheCountBeforeRevoke}, cacheAfter=${cacheCountAfterRevokeConnected}, post-conn=0, post-reconn=0), PrivateTables(${PRIVATE_MODULE_TABLES.length}/${PRIVATE_MODULE_TABLES.length} HTTP+WS rejected, positive my_events HTTP=${positiveHttpSql.rows_returned}/WS=${positiveWsSub.rows_returned}).`,
    );

    return {
      results: {
        two_client_native_trace: suite1Summary,
        same_identity_reconnect_with_cursor: suite2Summary,
        identity_auth_and_revocation_matrix: suite3Summary,
      },
      reconnectSub: subReconnect,
      latestSeq: currentSeq,
      openWorkOrderId: restartWoId,
      openWorkOrderVersion: 1,
    };
  } finally {
    await Promise.all([
      sub1.disconnect(),
      sub2.disconnect(),
      subUnbound.disconnect(),
      subNoRead.disconnect(),
      subRevokable.disconnect(),
    ]);
  }
}

async function preparePreRestartState(params: {
  reconnectSub: NativeSubscriber;
  httpClient: SwarmariumHttpClient;
  workOrderId: string;
  currentVersion: number;
  latestSeq: number;
  runTag: string;
  logger: TraceLogger;
}): Promise<RestartCheckpointFile> {
  const { reconnectSub, httpClient, workOrderId, currentVersion, latestSeq, runTag, logger } = params;

  assertCondition(
    reconnectSub.lastSeenSeq === latestSeq,
    `Pre-restart subscriber cursor expected ${latestSeq}, got ${reconnectSub.lastSeenSeq}`,
  );
  const checkpoint = reconnectSub.exportReconnectCheckpoint();
  await reconnectSub.disconnect();

  // Execute 2 durable transitions BEFORE stopping spacetimedb-standalone.exe so they persist on disk.
  const cl = await httpClient.claimWorkOrder(ACTOR_TOKENS['worker-a']!, workOrderId, {
    expectedVersion: currentVersion,
    leaseSeconds: 300,
    idempotencyKey: `trace-s4-prerestart-claim-${runTag}`,
  });
  const fence = Number(cl.body.work_order.fence_token);

  await httpClient.submitWorkOrder(ACTOR_TOKENS['worker-a']!, workOrderId, {
    expectedVersion: currentVersion + 1,
    fenceToken: fence,
    artifactRef: `git://trace/${runTag}/prerestart-rev1`,
    artifactSha256: ARTIFACT_SHA_2,
    testEvidence: { suite: 'restart-replay', durable: true },
    idempotencyKey: `trace-s4-prerestart-submit-${runTag}`,
  });

  const expectedReplaySeqs = [latestSeq + 1, latestSeq + 2];
  logger.log(
    `Suite 4 (pre-restart): Disconnected at cursor=${latestSeq}; committed durable seqs [${expectedReplaySeqs.join(', ')}] prior to engine shutdown.`,
  );

  return {
    identity_hex: checkpoint.identityHex,
    token: checkpoint.token,
    cursor_before_restart: latestSeq,
    expected_replay_seqs: expectedReplaySeqs,
    pre_restart_latest_seq: latestSeq + 2,
    work_order_id: workOrderId,
    next_expected_version: currentVersion + 2,
  };
}

async function verifyPostRestartReplay(params: {
  stdbUrl: string;
  stdbDb: string;
  httpClient: SwarmariumHttpClient;
  checkpoint: RestartCheckpointFile;
  redactor: SecretRedactor;
  runTag: string;
  logger: TraceLogger;
}): Promise<Record<string, unknown>> {
  const { stdbUrl, stdbDb, httpClient, checkpoint, redactor, runTag, logger } = params;
  redactor.register(checkpoint.token, 'restart_sub_token');

  const subAfterRestart = new NativeSubscriber({
    stdbUrl,
    dbName: stdbDb,
    token: checkpoint.token,
    confirmedReads: true,
    label: 'restart-sub',
    redactor,
  });

  try {
    const startNs = hrNowNs();
    const applyRes = await subAfterRestart.connectAndSubscribe({
      afterSeq: checkpoint.cursor_before_restart,
    });
    const restartCatchupMs = nsToMs(hrNowNs() - startNs);

    assertCondition(
      applyRes.identityHex === checkpoint.identity_hex,
      `Identity mismatch after engine restart: expected ${checkpoint.identity_hex}, got ${applyRes.identityHex}`,
    );
    assertCondition(applyRes.cacheMatchesApplied, 'Post-restart cache must match applied rows');

    const replayContinuity = validateCursorContinuity({
      cursorBefore: checkpoint.cursor_before_restart,
      expectedThroughSeq: checkpoint.pre_restart_latest_seq,
      observedEvents: applyRes.appliedEvents,
      expectedSeqs: checkpoint.expected_replay_seqs,
    });
    assertCondition(
      replayContinuity.passed,
      `Post-restart cursor replay failed: ${replayContinuity.reasons.join('; ')}`,
    );
    assertCondition(
      subAfterRestart.duplicateCount === 0,
      `Post-restart subscriber saw duplicates: ${subAfterRestart.duplicateCount}`,
    );

    // Cross-check complete durable audit history via gateway HTTP API.
    const fullAudit = await fetchAuditRange(httpClient, 0);
    const fullSeqs = fullAudit.map((e) => e.seq);
    assertCondition(
      fullSeqs.length >= checkpoint.pre_restart_latest_seq &&
        fullSeqs[fullSeqs.length - 1] === checkpoint.pre_restart_latest_seq,
      `Gateway audit after restart did not preserve expected seq=${checkpoint.pre_restart_latest_seq}`,
    );

    // Execute a fresh live transition AFTER restart and verify live push!
    await httpClient.reviewWorkOrder(ACTOR_TOKENS['reviewer-1']!, checkpoint.work_order_id, {
      expectedVersion: checkpoint.next_expected_version,
      submissionRevision: 1,
      artifactSha256: ARTIFACT_SHA_2,
      verdict: 'APPROVE',
      notes: 'Post-restart live push verification',
      idempotencyKey: `trace-s4-postrestart-review-${runTag}`,
    });

    const expectedPostRestartSeq = checkpoint.pre_restart_latest_seq + 1;
    await subAfterRestart.waitForSeq(expectedPostRestartSeq, 10_000);
    const liveEvent = subAfterRestart.getObservedEvent(expectedPostRestartSeq);
    assertCondition(
      liveEvent !== undefined &&
        liveEvent.event_type === 'WORK_ORDER_REVIEWED' &&
        liveEvent.work_order_id === checkpoint.work_order_id,
      `Post-restart live push mismatch at seq=${expectedPostRestartSeq}`,
    );
    assertCondition(subAfterRestart.duplicateCount === 0, 'Duplicate observed on post-restart live push');

    logger.log(
      `Suite 4 PASS: Persistent restart replayed [${applyRes.appliedEvents.map((e) => e.seq).join(', ')}] (${roundMs(restartCatchupMs)}ms) and delivered post-restart live push seq=${expectedPostRestartSeq}.`,
    );

    return {
      passed: true,
      identity: applyRes.identityHex,
      same_identity_verified: applyRes.identityHex === checkpoint.identity_hex,
      destructive_publish_flags_used: false,
      cursor_before_restart: checkpoint.cursor_before_restart,
      cursor_sql: applyRes.sqlQuery,
      replayed_seqs: applyRes.appliedEvents.map((e) => e.seq),
      restart_reconnect_to_caught_up_ms: roundMs(restartCatchupMs),
      replay_continuity: replayContinuity,
      total_durable_audit_events_after_restart: fullSeqs.length,
      post_restart_live_push_seq: expectedPostRestartSeq,
      duplicates: subAfterRestart.duplicateCount,
    };
  } finally {
    await subAfterRestart.disconnect();
  }
}

function writeRedactedOutputs(params: {
  outJson?: string;
  outLog?: string;
  report: Record<string, unknown>;
  logger: TraceLogger;
  redactor: SecretRedactor;
}): void {
  const sanitizedReport = params.redactor.redactValue(params.report);
  const jsonText = `${JSON.stringify(sanitizedReport, null, 2)}\n`;
  const logText = params.redactor.redactText(params.logger.getText());
  params.redactor.assertClean(jsonText);
  params.redactor.assertClean(logText);

  if (params.outJson) {
    assertOutsideRepo(params.outJson, '--out-json');
    fs.mkdirSync(path.dirname(params.outJson), { recursive: true });
    fs.writeFileSync(params.outJson, jsonText, 'utf8');
  }
  if (params.outLog) {
    assertOutsideRepo(params.outLog, '--out-log');
    fs.mkdirSync(path.dirname(params.outLog), { recursive: true });
    fs.writeFileSync(params.outLog, logText, 'utf8');
  }
}

async function main(): Promise<void> {
  const args = parseCliArgs(process.argv.slice(2));
  const managed = getBoolFlag(args, 'managed', !getStringFlag(args, 'stdb-url'));
  const phase = getStringFlag(args, 'phase', 'all')!; // all | pre-restart | post-restart
  const outJson = getStringFlag(args, 'out-json');
  const outLog = getStringFlag(args, 'out-log');
  const checkpointFile = getStringFlag(args, 'checkpoint-file');
  const restartCmd = getStringFlag(args, 'restart-cmd');
  const runTag = getStringFlag(args, 'run-tag', `${Date.now().toString(36)}`)!;

  const redactor = new SecretRedactor();
  for (const actor of DEFAULT_TEST_ACTORS) {
    redactor.register(actor.token, `actor_${actor.actor_id}`);
  }
  const logger = new TraceLogger(redactor);

  if (!['all', 'pre-restart', 'post-restart'].includes(phase)) {
    throw new Error(`Invalid --phase ${phase}; expected one of: all, pre-restart, post-restart`);
  }

  // ---------------------------------------------------------------------------
  // Mode 1: Self-managed isolated loopback standalone + gateway (Packet 3 run)
  // ---------------------------------------------------------------------------
  if (managed) {
    const stdbPort = getIntFlag(args, 'stdb-port', 3141);
    const gwPort = getIntFlag(args, 'gateway-port', 3142);
    const dbName = getStringFlag(args, 'stdb-db', `swarmarium-trace-${runTag.toLowerCase().replace(/[^a-z0-9]/g, '')}`)!;
    const engineBin = resolveExecutablePath(getStringFlag(args, 'engine-bin', defaultEngineBin(REPO_ROOT))!);
    const cliBin = resolveExecutablePath(getStringFlag(args, 'cli-bin', defaultCliBin(REPO_ROOT))!);
    const modulePath = path.resolve(getStringFlag(args, 'module-path', path.join(REPO_ROOT, 'spacetime', 'module'))!);
    const rawRunDir = getStringFlag(args, 'run-dir', defaultRunDir(`trace-${runTag}`, REPO_ROOT))!;
    const runDir = assertPathOutsideRepo(path.resolve(rawRunDir), '--run-dir', REPO_ROOT);
    const pythonBin = resolveExecutablePath(getStringFlag(args, 'python', defaultPythonBin())!);

    const stdb = new ManagedStdbServer({
      engineBin,
      cliBin,
      modulePath,
      runDir,
      port: stdbPort,
      dbName,
      redactor,
    });
    let gw: ManagedGatewayServer | null = null;

    try {
      logger.log(`Managed mode: Starting isolated spacetimedb-standalone on 127.0.0.1:${stdbPort}, db=${dbName}...`);
      const pub = await stdb.bootstrapAndPublish();
      logger.log(`Module published (non-destructive). Owner identity=${stdb.ownerIdentity}`);
      if (pub.publishStdoutRedacted) {
        logger.log(`Publish output: ${pub.publishStdoutRedacted.replace(/\r?\n/g, ' | ')}`);
      }

      gw = new ManagedGatewayServer({
        repoRoot: REPO_ROOT,
        pythonBin,
        dsn: stdb.stdbDsn,
        port: gwPort,
        ownerToken: stdb.ownerToken,
        seedTestActors: true,
        redactor,
        logPath: path.join(runDir, 'gateway.log'),
      });
      const gwReady = await gw.start();
      logger.log(`Gateway ready at ${gwReady.url} (backend=${gwReady.backend}).`);

      const admin = stdb.createAdminClient();
      const adminHelper = new SwarmariumAdminHelper(admin);
      const httpClient = new SwarmariumHttpClient(gwReady.url, {
        timeoutMs: 2_500,
        maxIdempotentTransportRetries: 2,
        redactor,
      });

      const core = await runCoreSuites({
        stdbUrl: stdb.stdbUrl,
        stdbDb: dbName,
        gatewayUrl: gwReady.url,
        admin,
        adminHelper,
        httpClient,
        redactor,
        logger,
        runTag,
      });

      const checkpoint = await preparePreRestartState({
        reconnectSub: core.reconnectSub,
        httpClient,
        workOrderId: core.openWorkOrderId,
        currentVersion: core.openWorkOrderVersion,
        latestSeq: core.latestSeq,
        runTag,
        logger,
      });

      logger.log('Suite 4: Stopping gateway and spacetimedb-standalone for persistent restart (zero destructive flags)...');
      await gw.stop();
      await stdb.restartPersistentEngine();
      logger.log(`Suite 4: Restarted spacetimedb-standalone on same persisted data dir (${stdb.persistedDataDir}).`);

      gw = new ManagedGatewayServer({
        repoRoot: REPO_ROOT,
        pythonBin,
        dsn: stdb.stdbDsn,
        port: gwPort,
        ownerToken: stdb.ownerToken,
        seedTestActors: false,
        redactor,
        logPath: path.join(runDir, 'gateway.log'),
      });
      const gwReady2 = await gw.start();
      logger.log(`Suite 4: Restarted gateway at ${gwReady2.url} (backend=${gwReady2.backend}).`);

      const httpClient2 = new SwarmariumHttpClient(gwReady2.url, {
        timeoutMs: 2_500,
        maxIdempotentTransportRetries: 2,
        redactor,
      });
      const restartSummary = await verifyPostRestartReplay({
        stdbUrl: stdb.stdbUrl,
        stdbDb: dbName,
        httpClient: httpClient2,
        checkpoint,
        redactor,
        runTag,
        logger,
      });

      const report: Record<string, unknown> = {
        suite: 'swarmarium_native_subscription_trace_and_security',
        timestamp_utc: new Date().toISOString(),
        mode: 'managed_isolated_loopback',
        passed: true,
        environment: {
          node_version: process.version,
          spacetimedb_sdk_version: '2.17.0',
          stdb_url: stdb.stdbUrl,
          stdb_db: dbName,
          gateway_url: gwReady2.url,
          gateway_backend: gwReady2.backend,
          owner_identity: stdb.ownerIdentity,
          owner_token_fingerprint: tokenFingerprint(stdb.ownerToken),
          persisted_data_dir: stdb.persistedDataDir,
        },
        suites: {
          ...core.results,
          persistent_engine_restart_replay: restartSummary,
        },
      };

      writeRedactedOutputs({ outJson, outLog, report, logger, redactor });
      logger.log('ALL NATIVE SUBSCRIPTION TRACE & SECURITY SUITES PASSED.');
      return;
    } finally {
      if (gw) {
        await gw.stop();
      }
      await stdb.stopEngine();
      logger.log('Stopped managed gateway and spacetimedb-standalone cleanly.');
    }
  }

  // ---------------------------------------------------------------------------
  // Mode 2: External live fixture mode (for pytest / integration-impl)
  // ---------------------------------------------------------------------------
  const stdbUrl = getStringFlag(args, 'stdb-url')!;
  const stdbDb = getStringFlag(args, 'stdb-db')!;
  const gatewayUrl = getStringFlag(args, 'gateway-url')!;
  const ownerToken = process.env.SWARMARIUM_SPACETIME_TOKEN ?? '';
  if (!stdbUrl || !stdbDb || !gatewayUrl) {
    throw new Error('External mode requires --stdb-url, --stdb-db, and --gateway-url');
  }
  if (!ownerToken) {
    throw new Error('External mode requires SWARMARIUM_SPACETIME_TOKEN in environment (never CLI args)');
  }
  redactor.register(ownerToken, 'owner_token');

  const admin = new StdbHttpAdminClient({ stdbUrl, dbName: stdbDb, ownerToken, redactor });
  const adminHelper = new SwarmariumAdminHelper(admin);
  const httpClient = new SwarmariumHttpClient(gatewayUrl, {
    timeoutMs: 2_500,
    maxIdempotentTransportRetries: 2,
    redactor,
  });

  if (phase === 'post-restart') {
    if (!checkpointFile) {
      throw new Error('--phase post-restart requires --checkpoint-file');
    }
    assertOutsideRepo(checkpointFile, '--checkpoint-file');
    const checkpoint = JSON.parse(fs.readFileSync(checkpointFile, 'utf8')) as RestartCheckpointFile;
    redactor.register(checkpoint.token, 'restart_sub_token');

    try {
      const restartSummary = await verifyPostRestartReplay({
        stdbUrl,
        stdbDb,
        httpClient,
        checkpoint,
        redactor,
        runTag,
        logger,
      });
      const report: Record<string, unknown> = {
        suite: 'swarmarium_native_subscription_trace_and_security',
        timestamp_utc: new Date().toISOString(),
        mode: 'external_post_restart',
        passed: true,
        environment: {
          node_version: process.version,
          spacetimedb_sdk_version: '2.17.0',
          stdb_url: stdbUrl,
          stdb_db: stdbDb,
          gateway_url: gatewayUrl,
          owner_token_fingerprint: tokenFingerprint(ownerToken),
        },
        suites: {
          persistent_engine_restart_replay: restartSummary,
        },
      };
      writeRedactedOutputs({ outJson, outLog, report, logger, redactor });
      logger.log('POST-RESTART REPLAY VERIFICATION PASSED.');
    } finally {
      // Always scrub temporary checkpoint token file after post-restart verification.
      try {
        fs.unlinkSync(checkpointFile);
      } catch {
        // Ignore if already removed.
      }
    }
    return;
  }

  // phase === 'all' or 'pre-restart'
  const core = await runCoreSuites({
    stdbUrl,
    stdbDb,
    gatewayUrl,
    admin,
    adminHelper,
    httpClient,
    redactor,
    logger,
    runTag,
  });

  if (phase === 'pre-restart') {
    if (!checkpointFile) {
      throw new Error('--phase pre-restart requires --checkpoint-file');
    }
    assertOutsideRepo(checkpointFile, '--checkpoint-file');
    const checkpoint = await preparePreRestartState({
      reconnectSub: core.reconnectSub,
      httpClient,
      workOrderId: core.openWorkOrderId,
      currentVersion: core.openWorkOrderVersion,
      latestSeq: core.latestSeq,
      runTag,
      logger,
    });
    fs.mkdirSync(path.dirname(checkpointFile), { recursive: true });
    fs.writeFileSync(checkpointFile, JSON.stringify(checkpoint), { encoding: 'utf8', mode: 0o600 });

    const report: Record<string, unknown> = {
      suite: 'swarmarium_native_subscription_trace_and_security',
      timestamp_utc: new Date().toISOString(),
      mode: 'external_pre_restart',
      passed: true,
      environment: {
        node_version: process.version,
        spacetimedb_sdk_version: '2.17.0',
        stdb_url: stdbUrl,
        stdb_db: stdbDb,
        gateway_url: gatewayUrl,
        owner_token_fingerprint: tokenFingerprint(ownerToken),
      },
      suites: core.results,
      pre_restart_ready: {
        cursor_before_restart: checkpoint.cursor_before_restart,
        expected_replay_seqs: checkpoint.expected_replay_seqs,
      },
    };
    writeRedactedOutputs({ outJson, outLog, report, logger, redactor });
    logger.log('PRE-RESTART SUITES PASSED; READY FOR EXTERNAL ENGINE RESTART.');
    return;
  }

  // phase === 'all' in external mode
  let restartResult: Record<string, unknown>;
  if (restartCmd) {
    const checkpoint = await preparePreRestartState({
      reconnectSub: core.reconnectSub,
      httpClient,
      workOrderId: core.openWorkOrderId,
      currentVersion: core.openWorkOrderVersion,
      latestSeq: core.latestSeq,
      runTag,
      logger,
    });
    logger.log(`Executing external --restart-cmd hook...`);
    const hookRes = spawnSync(restartCmd, { shell: true, encoding: 'utf8', timeout: 60_000 });
    if (hookRes.status !== 0) {
      throw new Error(
        `External --restart-cmd failed (rc=${hookRes.status}): ${redactor.redactText(hookRes.stderr || hookRes.stdout || '')}`,
      );
    }
    restartResult = await verifyPostRestartReplay({
      stdbUrl,
      stdbDb,
      httpClient,
      checkpoint,
      redactor,
      runTag,
      logger,
    });
  } else {
    await core.reconnectSub.disconnect();
    restartResult = {
      status: 'skipped',
      reason: 'External mode invoked without --restart-cmd or --phase pre-restart/post-restart split.',
    };
  }

  const report: Record<string, unknown> = {
    suite: 'swarmarium_native_subscription_trace_and_security',
    timestamp_utc: new Date().toISOString(),
    mode: 'external_all',
    passed: true,
    environment: {
      node_version: process.version,
      spacetimedb_sdk_version: '2.17.0',
      stdb_url: stdbUrl,
      stdb_db: stdbDb,
      gateway_url: gatewayUrl,
      owner_token_fingerprint: tokenFingerprint(ownerToken),
    },
    suites: {
      ...core.results,
      persistent_engine_restart_replay: restartResult,
    },
  };
  writeRedactedOutputs({ outJson, outLog, report, logger, redactor });
  logger.log('EXTERNAL NATIVE SUBSCRIPTION TRACE SUITE PASSED.');
}

main().catch((err) => {
  process.stderr.write(`TRACE SUITE FAILED: ${err instanceof Error ? err.message : String(err)}\n`);
  process.exitCode = 1;
});
