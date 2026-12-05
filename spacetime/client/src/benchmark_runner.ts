import fs from 'node:fs';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { parseCliArgs, getStringFlag, getIntFlag, getBoolFlag } from './args.js';
import { SecretRedactor, tokenFingerprint } from './redact.js';
import {
  SwarmariumHttpClient,
  SwarmariumHttpError,
  type HttpTrafficStats,
  type HttpWindowStats,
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
import { WsTrafficMeter, type WsTrafficSnapshot } from './ws_meter.js';
import {
  computeFreshnessSummary,
  computeLatencyStats,
  countDuplicateArrivalsAboveCursor,
  hrNowNs,
  nsToMs,
  roundMs,
  validateCursorContinuity,
  type LatencyStats,
  type ObservedEventRecord,
} from './stats.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const CLIENT_DIR = path.resolve(__dirname, '..');
const REPO_ROOT = path.resolve(CLIENT_DIR, '..', '..');

const ARTIFACT_SHA = 'c'.repeat(64);
const ACTOR_TOKENS = Object.fromEntries(DEFAULT_TEST_ACTORS.map((a) => [a.actor_id, a.token])) as Record<
  string,
  string
>;

interface BenchmarkConfig {
  steadyWarmupOrders: number;
  steadyMeasuredOrders: number;
  burstWorkers: number;
  burstWarmupOrdersPerWorker: number;
  burstOrdersPerWorker: number;
  reconnectTrials: number;
  reconnectInterveningCount: number;
  freshnessTargetMs: number;
  pollIntervalMs: number;
  wsCompression: 'gzip' | 'brotli' | 'none';
  wsConfirmedReads: boolean;
}

interface TransitionMeasurement {
  eventKey: string;
  dispatchStartNs: bigint;
  commitReturnNs: bigint;
  commandRttMs: number;
  commandRetries: number;
}

interface ObservedHit {
  seq: number;
  observedAtNs: bigint;
  observerDeliveryRetries: number;
}

interface EventObserver {
  start(afterSeq: number): Promise<void>;
  stop(): Promise<void>;
  throwIfFailed(): void;
  waitForEventKey(eventKey: string, timeoutMs?: number): Promise<ObservedHit>;
  waitForSeq(targetSeq: number, timeoutMs?: number): Promise<ObservedHit>;
  getObservedInRange(afterSeq: number, throughSeq: number): ObservedEventRecord[];
  getDuplicateCount(): number;
  resetTraffic(): unknown;
  getTraffic(): Record<string, unknown>;
  runReconnectCatchupTrial(params: {
    cursorBefore: number;
    targetSeq: number;
    timeoutMs?: number;
    executeIntervening: () => Promise<void>;
  }): Promise<{
    reconnectToCaughtUpMs: number;
    replayedEvents: ObservedEventRecord[];
    duplicateCountAboveCursor: number;
    sameIdentityVerified: boolean | null;
  }>;
}

export function parseAuditEventsResponse(body: unknown, context: string): ObservedEventRecord[] {
  if (body === null || typeof body !== 'object' || !Array.isArray((body as Record<string, unknown>).events)) {
    throw new Error(`Malformed audit response (${context}): missing or non-array 'events' field`);
  }
  const rawEvents = (body as { events: unknown[] }).events;
  const parsed: ObservedEventRecord[] = [];
  for (let i = 0; i < rawEvents.length; i += 1) {
    const item = rawEvents[i];
    if (item === null || typeof item !== 'object') {
      throw new Error(`Malformed audit response (${context}): event[${i}] is not an object`);
    }
    const raw = item as Record<string, unknown>;
    const seq = Number(raw.seq);
    const version = Number(raw.version);
    const fenceToken = Number(raw.fence_token);
    const createdAtMs = Number(raw.created_at_ms);
    if (
      !Number.isInteger(seq) ||
      seq < 1 ||
      typeof raw.event_type !== 'string' ||
      !raw.event_type ||
      typeof raw.work_order_id !== 'string' ||
      !raw.work_order_id ||
      typeof raw.actor_id !== 'string' ||
      !raw.actor_id ||
      !Number.isInteger(version) ||
      !Number.isInteger(fenceToken) ||
      !Number.isFinite(createdAtMs)
    ) {
      throw new Error(`Malformed audit response (${context}): event[${i}] has invalid required fields`);
    }
    parsed.push({
      seq,
      event_type: raw.event_type,
      work_order_id: raw.work_order_id,
      actor_id: raw.actor_id,
      version,
      fence_token: fenceToken,
      payload_json: JSON.stringify(raw.payload ?? {}),
      created_at_ms: createdAtMs,
    });
  }
  return parsed;
}

function eventKeyOf(workOrderId: string, eventType: string, version: number): string {
  return `${workOrderId}:${eventType}:${version}`;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function assertOutsideRepo(filePath: string, label: string): void {
  const resolved = path.resolve(filePath);
  const rel = path.relative(REPO_ROOT, resolved);
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    throw new Error(`${label} must be strictly outside source repository (${REPO_ROOT}); got ${resolved}`);
  }
}

class BenchLogger {
  private readonly lines: string[] = [];

  constructor(private readonly redactor: SecretRedactor) {}

  log(msg: string): void {
    const clean = this.redactor.redactText(`[${new Date().toISOString()}] ${msg}`);
    this.lines.push(clean);
    process.stdout.write(`${clean}\n`);
  }

  getText(): string {
    return `${this.lines.join('\n')}\n`;
  }
}

export interface NativeReconnectSubLike {
  readonly initialIdentityHex: string | null;
  readonly lastSeenSeq: number;
  readonly arrivalHistory: ReadonlyArray<{ event: ObservedEventRecord }>;
  disconnect(timeoutMs?: number): Promise<void>;
  reconnectSameIdentity(options?: {
    afterSeq?: number;
    timeoutMs?: number;
  }): Promise<{ identityHex: string }>;
  waitForSeq(targetSeq: number, timeoutMs?: number): Promise<{ seq: number; arrivalNs: bigint }>;
}

/**
 * Shared single monotonic deadline budget for native push reconnect catch-up
 * (shared across connect/subscribe and any follow-on waitForSeq).
 */
export async function executeNativeReconnectWithSharedBudget(params: {
  sub: NativeReconnectSubLike;
  cursorBefore: number;
  targetSeq: number;
  timeoutMs?: number;
  executeIntervening: () => Promise<void>;
}): Promise<{
  reconnectToCaughtUpMs: number;
  replayedEvents: ObservedEventRecord[];
  duplicateCountAboveCursor: number;
  sameIdentityVerified: boolean | null;
}> {
  const { sub, cursorBefore, targetSeq, executeIntervening } = params;
  const prevIdentity = sub.initialIdentityHex;
  await sub.disconnect();
  await executeIntervening();
  const arrivalStartIdx = sub.arrivalHistory.length;
  const deadlineMs = params.timeoutMs ?? 15_000;
  const startNs = hrNowNs();
  const deadlineNs = startNs + BigInt(deadlineMs) * 1_000_000n;
  const remainingMs = () => Math.floor(nsToMs(deadlineNs - hrNowNs()));

  const connectTimeoutMs = remainingMs();
  if (connectTimeoutMs <= 0) {
    throw new Error(
      `Native push reconnect catch-up timed out after ${deadlineMs}ms before connect: cursor=${cursorBefore}, targetSeq=${targetSeq}`,
    );
  }
  const applied = await sub.reconnectSameIdentity({
    afterSeq: cursorBefore,
    timeoutMs: connectTimeoutMs,
  });
  if (hrNowNs() > deadlineNs) {
    throw new Error(
      `Native push reconnect catch-up timed out after ${deadlineMs}ms (exceeded budget after connect/subscribe): cursor=${sub.lastSeenSeq}, targetSeq=${targetSeq}`,
    );
  }
  if (sub.lastSeenSeq < targetSeq) {
    const waitTimeoutMs = remainingMs();
    if (waitTimeoutMs <= 0) {
      throw new Error(
        `Native push reconnect catch-up timed out after ${deadlineMs}ms (0ms remaining for waitForSeq): cursor=${sub.lastSeenSeq}, targetSeq=${targetSeq}`,
      );
    }
    await sub.waitForSeq(targetSeq, waitTimeoutMs);
  }
  if (hrNowNs() > deadlineNs) {
    throw new Error(
      `Native push reconnect catch-up timed out after ${deadlineMs}ms (exceeded budget upon arrival): cursor=${sub.lastSeenSeq}, targetSeq=${targetSeq}`,
    );
  }
  const elapsedMs = nsToMs(hrNowNs() - startNs);
  const rawReplayed = sub.arrivalHistory.slice(arrivalStartIdx).map((r) => r.event);
  const dupCheck = countDuplicateArrivalsAboveCursor(rawReplayed, cursorBefore);
  return {
    reconnectToCaughtUpMs: elapsedMs,
    replayedEvents: dupCheck.events_above_cursor,
    duplicateCountAboveCursor: dupCheck.duplicate_count,
    sameIdentityVerified: prevIdentity !== null && applied.identityHex === prevIdentity,
  };
}

/**
 * Deterministic untimed per-command pre-dispatch delay varying across one poll interval
 * (8-bucket coprime stride across [0, pollIntervalMs)), shared identically across all modes
 * to prevent steady-state poll phase-locking.
 */
export function computeSteadyStatePacingDelayMs(stepIndex: number, pollIntervalMs: number): number {
  if (pollIntervalMs <= 1) {
    return 0;
  }
  const buckets = 8;
  const bucket = (stepIndex * 3) % buckets;
  return Math.floor((bucket * pollIntervalMs) / buckets);
}

/**
 * Native SpacetimeDB WebSocket Push Observer (built on real generated typed bindings).
 */
export class StdbNativePushObserver implements EventObserver {
  private readonly sub: NativeSubscriber;
  private readonly wsMeter: WsTrafficMeter;
  private readonly byKey = new Map<string, ObservedHit>();
  private readonly keyWaiters = new Map<string, Array<(hit: ObservedHit) => void>>();

  constructor(params: {
    stdbUrl: string;
    dbName: string;
    token: string;
    wsMeter: WsTrafficMeter;
    compression: 'gzip' | 'brotli' | 'none';
    confirmedReads: boolean;
    redactor: SecretRedactor;
  }) {
    this.wsMeter = params.wsMeter;
    this.sub = new NativeSubscriber({
      stdbUrl: params.stdbUrl,
      dbName: params.dbName,
      token: params.token,
      compression: params.compression,
      confirmedReads: params.confirmedReads,
      label: 'bench-push-observer',
      redactor: params.redactor,
    });
    this.sub.onEventInsert((rec) => {
      const key = eventKeyOf(rec.event.work_order_id, rec.event.event_type, rec.event.version);
      const hit: ObservedHit = { seq: rec.event.seq, observedAtNs: rec.receivedAtNs, observerDeliveryRetries: 0 };
      if (!this.byKey.has(key)) {
        this.byKey.set(key, hit);
      }
      const waiters = this.keyWaiters.get(key);
      if (waiters) {
        this.keyWaiters.delete(key);
        for (const fn of waiters) {
          fn(hit);
        }
      }
    });
  }

  async start(afterSeq: number): Promise<void> {
    this.byKey.clear();
    this.keyWaiters.clear();
    this.sub.resetObservedCounters(afterSeq);
    await this.sub.connectAndSubscribe({ afterSeq });
  }

  async stop(): Promise<void> {
    await this.sub.disconnect();
  }

  throwIfFailed(): void {
    // Native WS subscriber rejects connect/wait promises directly on error.
  }

  async waitForEventKey(eventKey: string, timeoutMs = 15_000): Promise<ObservedHit> {
    const existing = this.byKey.get(eventKey);
    if (existing) {
      return existing;
    }
    return await new Promise<ObservedHit>((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`Push observer timed out after ${timeoutMs}ms waiting for ${eventKey}`));
      }, timeoutMs);
      const list = this.keyWaiters.get(eventKey) ?? [];
      list.push((hit) => {
        clearTimeout(timer);
        resolve(hit);
      });
      this.keyWaiters.set(eventKey, list);
    });
  }

  async waitForSeq(targetSeq: number, timeoutMs = 15_000): Promise<ObservedHit> {
    const res = await this.sub.waitForSeq(targetSeq, timeoutMs);
    return { seq: res.seq, observedAtNs: res.arrivalNs, observerDeliveryRetries: 0 };
  }

  getObservedInRange(afterSeq: number, throughSeq: number): ObservedEventRecord[] {
    return this.sub
      .getAllObservedEventsSorted()
      .filter((ev) => ev.seq > afterSeq && ev.seq <= throughSeq);
  }

  getDuplicateCount(): number {
    return this.sub.duplicateCount;
  }

  resetTraffic(): void {
    this.wsMeter.reset();
  }

  getTraffic(): Record<string, unknown> {
    const snap: WsTrafficSnapshot = this.wsMeter.snapshot();
    return {
      transport: 'spacetimedb_native_websocket',
      persistent_socket_opened_before_measured_window: snap.connections_opened === 0,
      ...snap,
    };
  }

  async runReconnectCatchupTrial(params: {
    cursorBefore: number;
    targetSeq: number;
    timeoutMs?: number;
    executeIntervening: () => Promise<void>;
  }): Promise<{
    reconnectToCaughtUpMs: number;
    replayedEvents: ObservedEventRecord[];
    duplicateCountAboveCursor: number;
    sameIdentityVerified: boolean | null;
  }> {
    return await executeNativeReconnectWithSharedBudget({
      sub: this.sub,
      cursorBefore: params.cursorBefore,
      targetSeq: params.targetSeq,
      timeoutMs: params.timeoutMs,
      executeIntervening: params.executeIntervening,
    });
  }
}

export interface PullObserverWindow {
  httpWindow: HttpWindowStats;
  empty_polls: number;
  non_empty_polls: number;
  failed_active_polls: number;
}

/**
 * Explicit HTTP Pull Observer polling GET /v1/audit?after_seq=<cursor>&limit=1000
 * at a configured poll interval. Used identically for both stdb-pull and pg-pull.
 */
export class HttpAuditPullObserver implements EventObserver {
  private readonly httpClient: SwarmariumHttpClient;
  private readonly token: string;
  private readonly pollIntervalMs: number;

  private running = false;
  private loopPromise: Promise<void> | null = null;
  private sleepCancel: (() => void) | null = null;
  private cursor = 0;
  private obsWindow: PullObserverWindow;
  private duplicates = 0;
  private fatalError: Error | null = null;

  private readonly eventsBySeq = new Map<number, ObservedEventRecord>();
  private readonly byKey = new Map<string, ObservedHit>();
  private readonly arrivalBySeq = new Map<number, ObservedHit>();
  private readonly keyWaiters = new Map<string, Array<{ resolve: (hit: ObservedHit) => void; reject: (err: Error) => void }>>();
  private readonly seqWaiters = new Map<number, Array<{ resolve: (hit: ObservedHit) => void; reject: (err: Error) => void }>>();

  constructor(params: {
    gatewayUrl: string;
    token: string;
    pollIntervalMs: number;
    timeoutMs?: number;
    maxIdempotentTransportRetries?: number;
    redactor?: SecretRedactor;
  }) {
    this.httpClient = new SwarmariumHttpClient(params.gatewayUrl, {
      timeoutMs: params.timeoutMs ?? 2_500,
      maxIdempotentTransportRetries: params.maxIdempotentTransportRetries ?? 2,
      redactor: params.redactor,
    });
    this.token = params.token;
    this.pollIntervalMs = params.pollIntervalMs;
    this.obsWindow = {
      httpWindow: this.httpClient.getCurrentWindow(),
      empty_polls: 0,
      non_empty_polls: 0,
      failed_active_polls: 0,
    };
  }

  private rejectAllWaiters(err: Error): void {
    for (const waiters of this.keyWaiters.values()) {
      for (const w of waiters) {
        w.reject(err);
      }
    }
    this.keyWaiters.clear();
    for (const waiters of this.seqWaiters.values()) {
      for (const w of waiters) {
        w.reject(err);
      }
    }
    this.seqWaiters.clear();
  }

  private ingestEvents(events: readonly ObservedEventRecord[], observedAtNs: bigint, deliveryRetries: number): void {
    for (const ev of events) {
      if (this.eventsBySeq.has(ev.seq)) {
        this.duplicates += 1;
        continue;
      }
      this.eventsBySeq.set(ev.seq, ev);
      const hit: ObservedHit = { seq: ev.seq, observedAtNs, observerDeliveryRetries: deliveryRetries };
      this.arrivalBySeq.set(ev.seq, hit);
      if (ev.seq > this.cursor) {
        this.cursor = ev.seq;
      }

      const key = eventKeyOf(ev.work_order_id, ev.event_type, ev.version);
      this.byKey.set(key, hit);

      const kw = this.keyWaiters.get(key);
      if (kw) {
        this.keyWaiters.delete(key);
        for (const w of kw) {
          w.resolve(hit);
        }
      }
      const sw = this.seqWaiters.get(ev.seq);
      if (sw) {
        this.seqWaiters.delete(ev.seq);
        for (const w of sw) {
          w.resolve(hit);
        }
      }
    }
  }

  private async pollOnce(
    deadlineNs?: bigint,
    win: PullObserverWindow = this.obsWindow,
  ): Promise<ObservedEventRecord[]> {
    const resp = await this.httpClient.listAuditEvents(this.token, {
      afterSeq: this.cursor,
      limit: 1000,
      deadlineNs,
      window: win.httpWindow,
    });
    const observedAtNs = hrNowNs();
    const events = parseAuditEventsResponse(resp.body, 'HttpAuditPullObserver.pollOnce');
    if (events.length === 0) {
      win.empty_polls += 1;
    } else {
      win.non_empty_polls += 1;
      this.ingestEvents(events, observedAtNs, resp.retries);
    }
    return events;
  }

  private sleepInterruptible(ms: number): Promise<void> {
    return new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        this.sleepCancel = null;
        resolve();
      }, ms);
      this.sleepCancel = () => {
        clearTimeout(timer);
        this.sleepCancel = null;
        resolve();
      };
    });
  }

  async start(afterSeq: number): Promise<void> {
    if (this.running) {
      await this.stop();
    }
    this.cursor = afterSeq;
    this.eventsBySeq.clear();
    this.byKey.clear();
    this.arrivalBySeq.clear();
    this.keyWaiters.clear();
    this.seqWaiters.clear();
    this.duplicates = 0;
    this.fatalError = null;
    this.running = true;

    this.loopPromise = (async () => {
      while (this.running) {
        const iterStart = Date.now();
        const pollWin = this.obsWindow;
        try {
          const events = await this.pollOnce(undefined, pollWin);
          // Drain immediately if full page returned; otherwise sleep remaining poll interval.
          if (events.length >= 1000 && this.running) {
            continue;
          }
        } catch (err) {
          // stop() cancels only the idle poll sleep and never initiates HTTP request cancellation;
          // any real in-flight poll failure (including server-side socket reset during stop())
          // MUST be counted and surfaced rather than suppressed.
          const msg = err instanceof Error ? err.message : String(err);
          pollWin.failed_active_polls += 1;
          const failure = err instanceof Error ? err : new Error(msg);
          this.fatalError = failure;
          this.running = false;
          this.rejectAllWaiters(failure);
          break;
        }
        if (!this.running) {
          break;
        }
        const elapsed = Date.now() - iterStart;
        const waitMs = Math.max(1, this.pollIntervalMs - elapsed);
        await this.sleepInterruptible(waitMs);
      }
    })();
  }

  async stop(): Promise<void> {
    this.running = false;
    if (this.sleepCancel) {
      this.sleepCancel();
    }
    if (this.loopPromise) {
      await this.loopPromise;
      this.loopPromise = null;
    }
  }

  throwIfFailed(): void {
    if (this.fatalError) {
      throw this.fatalError;
    }
  }

  async waitForEventKey(eventKey: string, timeoutMs = 15_000): Promise<ObservedHit> {
    if (this.fatalError) {
      throw this.fatalError;
    }
    const existing = this.byKey.get(eventKey);
    if (existing) {
      return existing;
    }
    return await new Promise<ObservedHit>((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`HTTP pull observer timed out after ${timeoutMs}ms waiting for ${eventKey}`));
      }, timeoutMs);
      const list = this.keyWaiters.get(eventKey) ?? [];
      list.push({
        resolve: (hit) => {
          clearTimeout(timer);
          resolve(hit);
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });
      this.keyWaiters.set(eventKey, list);
    });
  }

  async waitForSeq(targetSeq: number, timeoutMs = 15_000): Promise<ObservedHit> {
    if (this.fatalError) {
      throw this.fatalError;
    }
    const existing = this.arrivalBySeq.get(targetSeq);
    if (existing !== undefined) {
      return existing;
    }
    return await new Promise<ObservedHit>((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`HTTP pull observer timed out after ${timeoutMs}ms waiting for seq=${targetSeq}`));
      }, timeoutMs);
      const list = this.seqWaiters.get(targetSeq) ?? [];
      list.push({
        resolve: (hit) => {
          clearTimeout(timer);
          resolve(hit);
        },
        reject: (err) => {
          clearTimeout(timer);
          reject(err);
        },
      });
      this.seqWaiters.set(targetSeq, list);
    });
  }

  getObservedInRange(afterSeq: number, throughSeq: number): ObservedEventRecord[] {
    return [...this.eventsBySeq.values()]
      .filter((ev) => ev.seq > afterSeq && ev.seq <= throughSeq)
      .sort((a, b) => a.seq - b.seq);
  }

  getDuplicateCount(): number {
    return this.duplicates;
  }

  resetTraffic(): PullObserverWindow {
    const prev = this.obsWindow;
    this.httpClient.resetStats();
    this.obsWindow = {
      httpWindow: this.httpClient.getCurrentWindow(),
      empty_polls: 0,
      non_empty_polls: 0,
      failed_active_polls: 0,
    };
    return prev;
  }

  getTraffic(win: PullObserverWindow = this.obsWindow): Record<string, unknown> {
    const stats: HttpTrafficStats = this.httpClient.getStats(win.httpWindow);
    return {
      transport: 'http_v1_audit_pull',
      poll_interval_ms: this.pollIntervalMs,
      empty_polls: win.empty_polls,
      non_empty_polls: win.non_empty_polls,
      failed_active_polls: win.failed_active_polls,
      ...stats,
    };
  }

  async runReconnectCatchupTrial(params: {
    cursorBefore: number;
    targetSeq: number;
    timeoutMs?: number;
    executeIntervening: () => Promise<void>;
  }): Promise<{
    reconnectToCaughtUpMs: number;
    replayedEvents: ObservedEventRecord[];
    duplicateCountAboveCursor: number;
    sameIdentityVerified: boolean | null;
  }> {
    await this.stop();
    await params.executeIntervening();
    this.cursor = params.cursorBefore;
    const deadlineMs = params.timeoutMs ?? 15_000;
    const startNs = hrNowNs();
    const deadlineNs = startNs + BigInt(deadlineMs) * 1_000_000n;
    const rawReplayed: ObservedEventRecord[] = [];
    const assertWithinBudget = (stage: string) => {
      if (hrNowNs() > deadlineNs) {
        throw new Error(
          `HTTP reconnect catch-up timed out after ${deadlineMs}ms (${stage}): cursor=${this.cursor}, targetSeq=${params.targetSeq}`,
        );
      }
    };
    while (this.cursor < params.targetSeq) {
      assertWithinBudget('pre-poll');
      let events: ObservedEventRecord[];
      try {
        events = await this.pollOnce(deadlineNs);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        if (hrNowNs() >= deadlineNs || msg.includes('timed out') || msg.includes('ETIMEDOUT')) {
          throw new Error(
            `HTTP reconnect catch-up timed out after ${deadlineMs}ms (during poll): cursor=${this.cursor}, targetSeq=${params.targetSeq} (${msg})`,
          );
        }
        throw err;
      }
      assertWithinBudget('post-poll');
      rawReplayed.push(...events);
      if (this.cursor >= params.targetSeq) {
        break;
      }
      if (events.length === 0) {
        const remMs = nsToMs(deadlineNs - hrNowNs());
        if (remMs <= 0) {
          throw new Error(
            `HTTP reconnect catch-up timed out after ${deadlineMs}ms (before sleep): cursor=${this.cursor}, targetSeq=${params.targetSeq}`,
          );
        }
        await sleep(Math.min(this.pollIntervalMs, Math.max(1, Math.floor(remMs))));
        assertWithinBudget('post-sleep');
      }
    }
    assertWithinBudget('final');
    const elapsedMs = nsToMs(hrNowNs() - startNs);
    const dupCheck = countDuplicateArrivalsAboveCursor(rawReplayed, params.cursorBefore);
    return {
      reconnectToCaughtUpMs: elapsedMs,
      replayedEvents: dupCheck.events_above_cursor,
      duplicateCountAboveCursor: dupCheck.duplicate_count,
      sameIdentityVerified: null,
    };
  }
}

async function getLatestAuditSeq(httpClient: SwarmariumHttpClient): Promise<number> {
  let cursor = 0;
  while (true) {
    const resp = await httpClient.listAuditEvents(ACTOR_TOKENS['reader-1']!, {
      afterSeq: cursor,
      limit: 1000,
    });
    const events = parseAuditEventsResponse(resp.body, 'getLatestAuditSeq');
    if (events.length === 0) {
      return cursor;
    }
    cursor = events[events.length - 1]!.seq;
    if (events.length < 1000) {
      return cursor;
    }
  }
}

/**
 * Executes ONE deterministic 4-transition work-order lifecycle (create -> claim -> submit -> review)
 * using synthetic payloads (zero LLM/inference time) and returns per-transition timing measurements.
 */
async function executeSyntheticLifecycle(params: {
  writer: SwarmariumHttpClient;
  workerActorId: 'worker-a' | 'worker-b';
  keyPrefix: string;
  orderIndex: number;
  observer?: EventObserver;
  waitEachStep?: boolean;
  preDispatchDelayMs?: (stepInOrder: number) => number;
}): Promise<{
  workOrderId: string;
  transitions: TransitionMeasurement[];
  commandToVisibleMs: number[];
  commitReturnToVisibleMs: number[];
  observerDeliveryRetries: number[];
  totalPacingDelayMs: number;
}> {
  const { writer, workerActorId, keyPrefix, orderIndex, observer, waitEachStep, preDispatchDelayMs } = params;
  const workerToken = ACTOR_TOKENS[workerActorId]!;
  const transitions: TransitionMeasurement[] = [];
  const commandToVisibleMs: number[] = [];
  const commitReturnToVisibleMs: number[] = [];
  const observerDeliveryRetries: number[] = [];
  let totalPacingDelayMs = 0;

  const applyUntimedPacing = async (stepInOrder: number): Promise<void> => {
    const delayMs = preDispatchDelayMs ? preDispatchDelayMs(stepInOrder) : 0;
    if (delayMs > 0) {
      const pStart = hrNowNs();
      await sleep(delayMs);
      totalPacingDelayMs += nsToMs(hrNowNs() - pStart);
    }
  };

  // 1. CREATE (version 1)
  await applyUntimedPacing(0);
  const t1Start = hrNowNs();
  const cResp = await writer.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
    title: `Bench WO ${keyPrefix}-${orderIndex}`,
    description: 'Deterministic synthetic benchmark work order (zero LLM/inference)',
    payload: { fixture: keyPrefix, order_index: orderIndex, priority: 'normal' },
    idempotencyKey: `${keyPrefix}-c-${orderIndex}`,
  });
  const t1End = hrNowNs();
  const woId = String(cResp.body.work_order.work_order_id);
  const k1 = eventKeyOf(woId, 'WORK_ORDER_CREATED', 1);
  transitions.push({
    eventKey: k1,
    dispatchStartNs: t1Start,
    commitReturnNs: t1End,
    commandRttMs: cResp.rttMs,
    commandRetries: cResp.retries,
  });
  if (waitEachStep && observer) {
    const hit = await observer.waitForEventKey(k1);
    commandToVisibleMs.push(nsToMs(hit.observedAtNs - t1Start));
    commitReturnToVisibleMs.push(nsToMs(hit.observedAtNs - t1End));
    observerDeliveryRetries.push(hit.observerDeliveryRetries);
  }

  // 2. CLAIM (version 2)
  await applyUntimedPacing(1);
  const t2Start = hrNowNs();
  const clResp = await writer.claimWorkOrder(workerToken, woId, {
    expectedVersion: 1,
    leaseSeconds: 300,
    idempotencyKey: `${keyPrefix}-cl-${orderIndex}`,
  });
  const t2End = hrNowNs();
  const fence = Number(clResp.body.work_order.fence_token);
  const k2 = eventKeyOf(woId, 'WORK_ORDER_CLAIMED', 2);
  transitions.push({
    eventKey: k2,
    dispatchStartNs: t2Start,
    commitReturnNs: t2End,
    commandRttMs: clResp.rttMs,
    commandRetries: clResp.retries,
  });
  if (waitEachStep && observer) {
    const hit = await observer.waitForEventKey(k2);
    commandToVisibleMs.push(nsToMs(hit.observedAtNs - t2Start));
    commitReturnToVisibleMs.push(nsToMs(hit.observedAtNs - t2End));
    observerDeliveryRetries.push(hit.observerDeliveryRetries);
  }

  // 3. SUBMIT (version 3)
  await applyUntimedPacing(2);
  const t3Start = hrNowNs();
  const sResp = await writer.submitWorkOrder(workerToken, woId, {
    expectedVersion: 2,
    fenceToken: fence,
    artifactRef: `git://bench/${keyPrefix}/${orderIndex}`,
    artifactSha256: ARTIFACT_SHA,
    testEvidence: { fixture: keyPrefix, order_index: orderIndex, passed: true },
    idempotencyKey: `${keyPrefix}-s-${orderIndex}`,
  });
  const t3End = hrNowNs();
  const k3 = eventKeyOf(woId, 'WORK_ORDER_SUBMITTED', 3);
  transitions.push({
    eventKey: k3,
    dispatchStartNs: t3Start,
    commitReturnNs: t3End,
    commandRttMs: sResp.rttMs,
    commandRetries: sResp.retries,
  });
  if (waitEachStep && observer) {
    const hit = await observer.waitForEventKey(k3);
    commandToVisibleMs.push(nsToMs(hit.observedAtNs - t3Start));
    commitReturnToVisibleMs.push(nsToMs(hit.observedAtNs - t3End));
    observerDeliveryRetries.push(hit.observerDeliveryRetries);
  }

  // 4. REVIEW APPROVE (version 4)
  await applyUntimedPacing(3);
  const t4Start = hrNowNs();
  const rResp = await writer.reviewWorkOrder(ACTOR_TOKENS['reviewer-1']!, woId, {
    expectedVersion: 3,
    submissionRevision: 1,
    artifactSha256: ARTIFACT_SHA,
    verdict: 'APPROVE',
    notes: 'Synthetic benchmark approval',
    idempotencyKey: `${keyPrefix}-r-${orderIndex}`,
  });
  const t4End = hrNowNs();
  const k4 = eventKeyOf(woId, 'WORK_ORDER_REVIEWED', 4);
  transitions.push({
    eventKey: k4,
    dispatchStartNs: t4Start,
    commitReturnNs: t4End,
    commandRttMs: rResp.rttMs,
    commandRetries: rResp.retries,
  });
  if (waitEachStep && observer) {
    const hit = await observer.waitForEventKey(k4);
    commandToVisibleMs.push(nsToMs(hit.observedAtNs - t4Start));
    commitReturnToVisibleMs.push(nsToMs(hit.observedAtNs - t4End));
    observerDeliveryRetries.push(hit.observerDeliveryRetries);
  }

  return {
    workOrderId: woId,
    transitions,
    commandToVisibleMs,
    commitReturnToVisibleMs,
    observerDeliveryRetries,
    totalPacingDelayMs,
  };
}

function assertHttpWindowInvariant(stats: Record<string, unknown>, label: string): void {
  if (typeof stats.attempts_started !== 'number') {
    return;
  }
  const attempts = Number(stats.attempts_started);
  const requests = Number(stats.requests ?? 0);
  const retries = Number(stats.transport_retries ?? 0);
  const failed = Number(stats.failed_attempts ?? 0);
  const pending = Number(stats.pending_attempts ?? 0);
  if (attempts !== requests + retries + failed + pending) {
    throw new Error(
      `HTTP counter-window invariant violated in ${label}: attempts_started=${attempts} !== requests(${requests}) + transport_retries(${retries}) + failed_attempts(${failed}) + pending_attempts(${pending})`,
    );
  }
}

export function buildRetryStallCrossover(params: {
  modeName: 'stdb-push' | 'stdb-pull' | 'pg-pull';
  workloadLabel: string;
  cmdTraffic: HttpTrafficStats;
  obsTraffic: Record<string, unknown>;
  transitionsWithCmdRetry: number;
  transitionsWithObsRetry: number;
  allCmdToVisibleMs: readonly number[];
  unaffectedCmdToVisibleMs: readonly number[];
}): Record<string, unknown> {
  const totalCount = params.allCmdToVisibleMs.length;
  const untaggedCount = params.unaffectedCmdToVisibleMs.length;
  const taggedCount = totalCount - untaggedCount;
  const taggedFraction = totalCount === 0 ? 0 : Math.round((taggedCount / totalCount) * 10_000) / 10_000;
  const cmdRetries = params.cmdTraffic.transport_retries;
  const obsRetries = Number(params.obsTraffic.transport_retries ?? 0);

  // Separate explicit timing-and-retry co-occurrence indicator (independent of retry-tag proxy):
  // flag when >= 50% of measured command_to_visible_ms samples reach >= 1000ms
  // coinciding with measured command or observer transport retries.
  const severeThresholdMs = 1000;
  let severeLatencyCount = 0;
  for (const ms of params.allCmdToVisibleMs) {
    if (ms >= severeThresholdMs) {
      severeLatencyCount += 1;
    }
  }
  const severeLatencyFraction =
    totalCount === 0 ? 0 : Math.round((severeLatencyCount / totalCount) * 10_000) / 10_000;
  const timingStallDominated = severeLatencyFraction >= 0.5 && cmdRetries + obsRetries > 0;

  let interpretationNote: string;
  if (timingStallDominated) {
    interpretationNote =
      `Severe latency and HTTP transport retries co-occurred during ${params.workloadLabel}: ${severeLatencyCount}/${totalCount} measured samples ` +
      `(${(severeLatencyFraction * 100).toFixed(1)}%) had command_to_visible_ms >= ${severeThresholdMs}ms coinciding with ` +
      `${cmdRetries} command and ${obsRetries} observer transport retries, affecting the inclusive median and achieved freshness. ` +
      'Inclusive all-sample metrics remain primary; co-occurrence alone does not establish root-cause attribution or separate host/loopback HTTP transport effects from database-engine latency.';
  } else if (cmdRetries + obsRetries > 0) {
    interpretationNote =
      `${cmdRetries} command and ${obsRetries} observer transport retries occurred during ${params.workloadLabel} ` +
      `(${taggedCount}/${totalCount} transitions carried command or delivering-poll retry tags; ${severeLatencyCount}/${totalCount} samples >= ${severeThresholdMs}ms). ` +
      'Inclusive all-sample metrics remain primary; retry-tag filtering does not prove causal absence of earlier stalled empty polls, and in push mode visibility can precede a later command HTTP response retry.';
  } else {
    interpretationNote = `0 command retries and 0 observer retries recorded during ${params.workloadLabel} (${severeLatencyCount}/${totalCount} samples >= ${severeThresholdMs}ms).`;
  }

  return {
    command_transport_retries: cmdRetries,
    command_failed_attempts: params.cmdTraffic.failed_attempts,
    observer_transport_retries: obsRetries,
    observer_failed_active_polls: Number(params.obsTraffic.failed_active_polls ?? 0),
    transitions_with_command_retry: params.transitionsWithCmdRetry,
    transitions_with_delivering_poll_retry: params.transitionsWithObsRetry,
    command_or_delivery_retry_tagged_transitions: taggedCount,
    command_or_delivery_retry_tagged_fraction: taggedFraction,
    severe_latency_threshold_ms: severeThresholdMs,
    samples_at_or_above_1000ms: severeLatencyCount,
    samples_at_or_above_1000ms_fraction: severeLatencyFraction,
    timing_based_stall_dominated: timingStallDominated,
    stall_dominance_basis:
      'measured command_to_visible_ms >= 1000ms on >= 50% of samples coinciding with measured command/observer transport_retries > 0',
    interpretation_note: interpretationNote,
    without_command_or_delivery_retry_command_to_visible_ms: {
      criterion: 'command_transport_retries === 0 && delivering_poll_transport_retries === 0',
      scope_note:
        'Secondary subset filtered by command and delivering-poll retry tags only; does not prove causal absence of earlier stalled empty polls, and in stdb-push mode WS visibility can precede a later command HTTP response retry.',
      sample_count: untaggedCount,
      excluded_count: taggedCount,
      ...computeLatencyStats(params.unaffectedCmdToVisibleMs),
    },
  };
}

async function runModeBenchmark(params: {
  modeName: 'stdb-push' | 'stdb-pull' | 'pg-pull';
  gatewayUrl: string;
  observer: EventObserver;
  cfg: BenchmarkConfig;
  redactor: SecretRedactor;
  logger: BenchLogger;
  connectionConfig: Record<string, unknown>;
  authOutcomes: Record<string, unknown>;
  runTag: string;
}): Promise<Record<string, unknown>> {
  const { modeName, gatewayUrl, observer, cfg, redactor, logger, connectionConfig, authOutcomes, runTag } = params;
  const writer = new SwarmariumHttpClient(gatewayUrl, {
    timeoutMs: 2_500,
    maxIdempotentTransportRetries: 2,
    redactor,
  });
  const helperReader = new SwarmariumHttpClient(gatewayUrl, {
    timeoutMs: 2_500,
    maxIdempotentTransportRetries: 2,
    redactor,
  });

  logger.log(`[${modeName}] Starting benchmark...`);

  // ===========================================================================
  // WORKLOAD A: Two-Client Steady-State (sequential 4-step lifecycles + reconnect trials)
  // ===========================================================================
  const seqStartSteady = await getLatestAuditSeq(helperReader);
  await observer.start(seqStartSteady);

  // Warmup (excluded from measured percentiles & traffic counters).
  for (let i = 0; i < cfg.steadyWarmupOrders; i += 1) {
    await executeSyntheticLifecycle({
      writer,
      workerActorId: i % 2 === 0 ? 'worker-a' : 'worker-b',
      keyPrefix: `b-${modeName}-${runTag}-warm`,
      orderIndex: i,
      observer,
      waitEachStep: true,
    });
  }

  const seqBeforeSteadyMeasured = seqStartSteady + cfg.steadyWarmupOrders * 4;
  await observer.waitForSeq(seqBeforeSteadyMeasured, 15_000);

  writer.resetStats();
  observer.resetTraffic();

  const steadyCmdRtt: number[] = [];
  const steadyCmdToVisible: number[] = [];
  const steadyCommitToVisible: number[] = [];
  const steadyUnaffectedCmdToVisible: number[] = [];
  let steadyTransitionsWithCmdRetry = 0;
  let steadyTransitionsWithObsRetry = 0;
  let steadyTotalPacingDelayMs = 0;
  const steadyPacingSequenceMs = Array.from({ length: 8 }, (_, k) =>
    computeSteadyStatePacingDelayMs(k, cfg.pollIntervalMs),
  );
  const steadyStartNs = hrNowNs();

  for (let i = 0; i < cfg.steadyMeasuredOrders; i += 1) {
    const res = await executeSyntheticLifecycle({
      writer,
      workerActorId: i % 2 === 0 ? 'worker-a' : 'worker-b',
      keyPrefix: `b-${modeName}-${runTag}-st`,
      orderIndex: i,
      observer,
      waitEachStep: true,
      preDispatchDelayMs: (stepInOrder) => computeSteadyStatePacingDelayMs(i * 4 + stepInOrder, cfg.pollIntervalMs),
    });
    steadyTotalPacingDelayMs += res.totalPacingDelayMs;
    for (let j = 0; j < res.transitions.length; j += 1) {
      const tr = res.transitions[j]!;
      const cmdToVis = res.commandToVisibleMs[j]!;
      const obsRetries = res.observerDeliveryRetries[j] ?? 0;
      steadyCmdRtt.push(tr.commandRttMs);
      steadyCmdToVisible.push(cmdToVis);
      steadyCommitToVisible.push(res.commitReturnToVisibleMs[j]!);
      if (tr.commandRetries > 0) {
        steadyTransitionsWithCmdRetry += 1;
      }
      if (obsRetries > 0) {
        steadyTransitionsWithObsRetry += 1;
      }
      if (tr.commandRetries === 0 && obsRetries === 0) {
        steadyUnaffectedCmdToVisible.push(cmdToVis);
      }
    }
  }

  const steadyDurationMs = nsToMs(hrNowNs() - steadyStartNs);
  const steadyExpectedTransitions = cfg.steadyMeasuredOrders * 4;
  const seqAfterSteadyMeasured = seqBeforeSteadyMeasured + steadyExpectedTransitions;
  await observer.waitForSeq(seqAfterSteadyMeasured, 15_000);
  await observer.stop();
  observer.throwIfFailed();

  const steadyObserved = observer.getObservedInRange(seqBeforeSteadyMeasured, seqAfterSteadyMeasured);
  const steadyContinuity = validateCursorContinuity({
    cursorBefore: seqBeforeSteadyMeasured,
    expectedThroughSeq: seqAfterSteadyMeasured,
    observedEvents: steadyObserved,
  });
  const steadyCommandTraffic = writer.getStats();
  const steadyObserverTraffic = observer.getTraffic();
  const steadyDuplicates = observer.getDuplicateCount();
  assertHttpWindowInvariant(steadyCommandTraffic as unknown as Record<string, unknown>, `${modeName}.steady.command`);
  assertHttpWindowInvariant(steadyObserverTraffic, `${modeName}.steady.observer`);

  // Reconnect-to-caught-up trials (with real intervening transitions while disconnected!).
  observer.resetTraffic();
  const reconnectSamplesMs: number[] = [];
  let reconnectLosses = 0;
  let reconnectDuplicates = 0;
  let allReconnectContinuityPassed = true;
  let allSameIdentityVerified = true;
  let cursorNow = seqAfterSteadyMeasured;

  for (let t = 0; t < cfg.reconnectTrials; t += 1) {
    const cursorBefore = cursorNow;
    const targetSeq = cursorBefore + cfg.reconnectInterveningCount;
    const trialRes = await observer.runReconnectCatchupTrial({
      cursorBefore,
      targetSeq,
      executeIntervening: async () => {
        const c = await writer.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
          title: `Reconnect trial ${modeName} ${t}`,
          idempotencyKey: `b-${modeName}-${runTag}-rec-${t}-c`,
        });
        const woId = String(c.body.work_order.work_order_id);
        if (cfg.reconnectInterveningCount >= 2) {
          const cl = await writer.claimWorkOrder(ACTOR_TOKENS['worker-a']!, woId, {
            expectedVersion: 1,
            leaseSeconds: 300,
            idempotencyKey: `b-${modeName}-${runTag}-rec-${t}-cl`,
          });
          if (cfg.reconnectInterveningCount >= 3) {
            await writer.submitWorkOrder(ACTOR_TOKENS['worker-a']!, woId, {
              expectedVersion: 2,
              fenceToken: Number(cl.body.work_order.fence_token),
              artifactRef: `git://bench/${modeName}/rec-${t}`,
              artifactSha256: ARTIFACT_SHA,
              testEvidence: { reconnect_trial: t },
              idempotencyKey: `b-${modeName}-${runTag}-rec-${t}-s`,
            });
          }
        }
      },
    });
    reconnectSamplesMs.push(trialRes.reconnectToCaughtUpMs);
    const cont = validateCursorContinuity({
      cursorBefore,
      expectedThroughSeq: targetSeq,
      observedEvents: trialRes.replayedEvents,
    });
    reconnectLosses += cont.missing_seqs.length;
    reconnectDuplicates += trialRes.duplicateCountAboveCursor;
    if (!cont.passed) {
      allReconnectContinuityPassed = false;
    }
    if (trialRes.sameIdentityVerified === false) {
      allSameIdentityVerified = false;
    }
    cursorNow = targetSeq;
  }

  const reconnectObserverTraffic = observer.getTraffic();
  await observer.stop();
  observer.throwIfFailed();
  assertHttpWindowInvariant(reconnectObserverTraffic, `${modeName}.reconnect.observer`);

  logger.log(
    `[${modeName}] Steady-state done: n=${steadyCmdToVisible.length}, cmd_rtt p50=${computeLatencyStats(steadyCmdRtt).p50_ms}ms, cmd_to_visible p50=${computeLatencyStats(steadyCmdToVisible).p50_ms}ms p95=${computeLatencyStats(steadyCmdToVisible).p95_ms}ms, reconnect p50=${computeLatencyStats(reconnectSamplesMs).p50_ms}ms, loss=${steadyContinuity.missing_seqs.length}, dup=${steadyDuplicates}.`,
  );

  // ===========================================================================
  // WORKLOAD B: Bounded Multi-Worker Burst (concurrent workers driving 4-step lifecycles)
  // ===========================================================================
  const seqStartBurst = await getLatestAuditSeq(helperReader);
  await observer.start(seqStartBurst);

  // Warmup burst.
  await Promise.all(
    Array.from({ length: cfg.burstWorkers }, async (_, workerIdx) => {
      for (let i = 0; i < cfg.burstWarmupOrdersPerWorker; i += 1) {
        await executeSyntheticLifecycle({
          writer,
          workerActorId: workerIdx % 2 === 0 ? 'worker-a' : 'worker-b',
          keyPrefix: `b-${modeName}-${runTag}-bwarm-w${workerIdx}`,
          orderIndex: i,
        });
      }
    }),
  );

  const burstWarmupTransitions = cfg.burstWorkers * cfg.burstWarmupOrdersPerWorker * 4;
  const seqBeforeBurstMeasured = seqStartBurst + burstWarmupTransitions;
  await observer.waitForSeq(seqBeforeBurstMeasured, 20_000);

  writer.resetStats();
  observer.resetTraffic();

  const burstExpectedTransitions = cfg.burstWorkers * cfg.burstOrdersPerWorker * 4;
  const burstStartNs = hrNowNs();

  const workerOutputs = await Promise.all(
    Array.from({ length: cfg.burstWorkers }, async (_, workerIdx) => {
      const workerWriter = new SwarmariumHttpClient(gatewayUrl, {
        timeoutMs: 2_500,
        maxIdempotentTransportRetries: 2,
        redactor,
      });
      const workerTransitions: TransitionMeasurement[] = [];
      for (let i = 0; i < cfg.burstOrdersPerWorker; i += 1) {
        const res = await executeSyntheticLifecycle({
          writer: workerWriter,
          workerActorId: workerIdx % 2 === 0 ? 'worker-a' : 'worker-b',
          keyPrefix: `b-${modeName}-${runTag}-burst-w${workerIdx}`,
          orderIndex: i,
        });
        workerTransitions.push(...res.transitions);
      }
      return { transitions: workerTransitions, stats: workerWriter.getStats() };
    }),
  );

  const seqAfterBurstMeasured = seqBeforeBurstMeasured + burstExpectedTransitions;
  await observer.waitForSeq(seqAfterBurstMeasured, 30_000);
  observer.throwIfFailed();
  const burstTotalElapsedMs = nsToMs(hrNowNs() - burstStartNs);

  const burstCmdRtt: number[] = [];
  const burstCmdToVisible: number[] = [];
  const burstCommitToVisible: number[] = [];
  const burstUnaffectedCmdToVisible: number[] = [];
  let burstTransitionsWithCmdRetry = 0;
  let burstTransitionsWithObsRetry = 0;

  const combinedBurstCmdStats: HttpTrafficStats = {
    attempts_started: 0,
    failed_attempts: 0,
    pending_attempts: 0,
    requests: 0,
    transport_retries: 0,
    req_body_bytes: 0,
    res_body_bytes: 0,
    tcp_bytes_written: 0,
    tcp_bytes_read: 0,
    measurement_boundary: writer.getStats().measurement_boundary,
  };

  for (const wo of workerOutputs) {
    combinedBurstCmdStats.attempts_started += wo.stats.attempts_started;
    combinedBurstCmdStats.failed_attempts += wo.stats.failed_attempts;
    combinedBurstCmdStats.pending_attempts += wo.stats.pending_attempts;
    combinedBurstCmdStats.requests += wo.stats.requests;
    combinedBurstCmdStats.transport_retries += wo.stats.transport_retries;
    combinedBurstCmdStats.req_body_bytes += wo.stats.req_body_bytes;
    combinedBurstCmdStats.res_body_bytes += wo.stats.res_body_bytes;
    combinedBurstCmdStats.tcp_bytes_written += wo.stats.tcp_bytes_written;
    combinedBurstCmdStats.tcp_bytes_read += wo.stats.tcp_bytes_read;

    for (const tr of wo.transitions) {
      const hit = await observer.waitForEventKey(tr.eventKey, 15_000);
      const cmdToVis = nsToMs(hit.observedAtNs - tr.dispatchStartNs);
      burstCmdRtt.push(tr.commandRttMs);
      burstCmdToVisible.push(cmdToVis);
      burstCommitToVisible.push(nsToMs(hit.observedAtNs - tr.commitReturnNs));
      if (tr.commandRetries > 0) {
        burstTransitionsWithCmdRetry += 1;
      }
      if (hit.observerDeliveryRetries > 0) {
        burstTransitionsWithObsRetry += 1;
      }
      if (tr.commandRetries === 0 && hit.observerDeliveryRetries === 0) {
        burstUnaffectedCmdToVisible.push(cmdToVis);
      }
    }
  }

  await observer.stop();
  observer.throwIfFailed();

  const burstObserved = observer.getObservedInRange(seqBeforeBurstMeasured, seqAfterBurstMeasured);
  const burstContinuity = validateCursorContinuity({
    cursorBefore: seqBeforeBurstMeasured,
    expectedThroughSeq: seqAfterBurstMeasured,
    observedEvents: burstObserved,
  });
  const burstObserverTraffic = observer.getTraffic();
  const burstDuplicates = observer.getDuplicateCount();
  assertHttpWindowInvariant(combinedBurstCmdStats as unknown as Record<string, unknown>, `${modeName}.burst.command`);
  assertHttpWindowInvariant(burstObserverTraffic, `${modeName}.burst.observer`);

  const steadyCmdToVisStats: LatencyStats = computeLatencyStats(steadyCmdToVisible);
  const steadyCmdRttStats: LatencyStats = computeLatencyStats(steadyCmdRtt);
  const steadyReconnectStats: LatencyStats = computeLatencyStats(reconnectSamplesMs);
  const burstCmdToVisStats: LatencyStats = computeLatencyStats(burstCmdToVisible);
  const burstCmdRttStats: LatencyStats = computeLatencyStats(burstCmdRtt);
  const steadyFreshness = computeFreshnessSummary(steadyCmdToVisible, cfg.freshnessTargetMs);
  const burstFreshness = computeFreshnessSummary(burstCmdToVisible, cfg.freshnessTargetMs);

  logger.log(
    `[${modeName}] Multi-worker burst (${cfg.burstWorkers}w x ${cfg.burstOrdersPerWorker} orders = ${burstExpectedTransitions} transitions) done in ${roundMs(burstTotalElapsedMs)}ms: cmd_rtt p50=${burstCmdRttStats.p50_ms}ms, cmd_to_visible p50=${burstCmdToVisStats.p50_ms}ms p95=${burstCmdToVisStats.p95_ms}ms, freshness_hit=${burstFreshness.hit_count}/${burstFreshness.total_count}, loss=${burstContinuity.missing_seqs.length}, dup=${burstDuplicates}.`,
  );

  const totalLoss = steadyContinuity.missing_seqs.length + reconnectLosses + burstContinuity.missing_seqs.length;
  const totalDuplicates = steadyDuplicates + reconnectDuplicates + burstDuplicates;
  if (totalLoss !== 0 || totalDuplicates !== 0 || !allReconnectContinuityPassed) {
    throw new Error(
      `[${modeName}] Correctness failure: loss_count=${totalLoss}, duplicate_count=${totalDuplicates}, reconnect_continuity=${allReconnectContinuityPassed}`,
    );
  }

  return {
    status: 'completed',
    mode: modeName,
    connection_config: connectionConfig,
    freshness_target_ms: cfg.freshnessTargetMs,
    poll_interval_ms: modeName === 'stdb-push' ? null : cfg.pollIntervalMs,
    correctness: {
      loss_count: totalLoss,
      duplicate_count: totalDuplicates,
      duplicate_breakdown: {
        steady_state: steadyDuplicates,
        reconnect_above_cursor: reconnectDuplicates,
        burst: burstDuplicates,
      },
      same_identity_reconnect_verified: modeName === 'stdb-push' ? allSameIdentityVerified : null,
      auth_outcomes: authOutcomes,
    },
    workloads: {
      two_client_steady_state: {
        warmup_orders: cfg.steadyWarmupOrders,
        warmup_transitions_excluded: cfg.steadyWarmupOrders * 4,
        measured_orders: cfg.steadyMeasuredOrders,
        measured_transitions: steadyExpectedTransitions,
        elapsed_ms: roundMs(steadyDurationMs),
        throughput_transitions_per_sec: roundMs((steadyExpectedTransitions / steadyDurationMs) * 1000),
        steady_state_pacing: {
          applied_outside_sample_timers: true,
          shared_identically_across_modes: true,
          cycle_length_transitions: steadyPacingSequenceMs.length,
          poll_interval_basis_ms: cfg.pollIntervalMs,
          delay_sequence_ms: steadyPacingSequenceMs,
          range_ms: {
            min_ms: Math.min(...steadyPacingSequenceMs),
            max_ms: Math.max(...steadyPacingSequenceMs),
          },
          total_untimed_delay_ms: roundMs(steadyTotalPacingDelayMs),
        },
        command_to_visible_ms: steadyCmdToVisStats,
        freshness_slo: steadyFreshness,
        retry_stall_crossover: buildRetryStallCrossover({
          modeName,
          workloadLabel: 'two_client_steady_state',
          cmdTraffic: steadyCommandTraffic,
          obsTraffic: steadyObserverTraffic,
          transitionsWithCmdRetry: steadyTransitionsWithCmdRetry,
          transitionsWithObsRetry: steadyTransitionsWithObsRetry,
          allCmdToVisibleMs: steadyCmdToVisible,
          unaffectedCmdToVisibleMs: steadyUnaffectedCmdToVisible,
        }),
        commit_return_to_visible_ms: computeLatencyStats(steadyCommitToVisible),
        command_rtt_ms: steadyCmdRttStats,
        reconnect_to_caught_up_ms: {
          trials: cfg.reconnectTrials,
          intervening_transitions_per_trial: cfg.reconnectInterveningCount,
          continuity_passed: allReconnectContinuityPassed,
          ...steadyReconnectStats,
          observer_traffic: reconnectObserverTraffic,
        },
        command_http_traffic: steadyCommandTraffic,
        observer_traffic: steadyObserverTraffic,
        continuity_passed: steadyContinuity.passed,
      },
      bounded_multi_worker_burst: {
        worker_count: cfg.burstWorkers,
        warmup_orders_per_worker: cfg.burstWarmupOrdersPerWorker,
        warmup_transitions_excluded: burstWarmupTransitions,
        measured_orders_per_worker: cfg.burstOrdersPerWorker,
        measured_transitions: burstExpectedTransitions,
        elapsed_ms: roundMs(burstTotalElapsedMs),
        throughput_transitions_per_sec: roundMs((burstExpectedTransitions / burstTotalElapsedMs) * 1000),
        command_to_visible_ms: burstCmdToVisStats,
        freshness_slo: burstFreshness,
        retry_stall_crossover: buildRetryStallCrossover({
          modeName,
          workloadLabel: 'bounded_multi_worker_burst',
          cmdTraffic: combinedBurstCmdStats,
          obsTraffic: burstObserverTraffic,
          transitionsWithCmdRetry: burstTransitionsWithCmdRetry,
          transitionsWithObsRetry: burstTransitionsWithObsRetry,
          allCmdToVisibleMs: burstCmdToVisible,
          unaffectedCmdToVisibleMs: burstUnaffectedCmdToVisible,
        }),
        commit_return_to_visible_ms: computeLatencyStats(burstCommitToVisible),
        command_rtt_ms: burstCmdRttStats,
        command_http_traffic: combinedBurstCmdStats,
        observer_traffic: burstObserverTraffic,
        continuity_passed: burstContinuity.passed,
      },
    },
  };
}

function checkPythonPgDriver(pythonBin: string): { psycopg: boolean; psycopg2: boolean } {
  const probe = spawnSync(
    pythonBin,
    [
      '-c',
      'import importlib.util, json; print(json.dumps({"psycopg": bool(importlib.util.find_spec("psycopg")), "psycopg2": bool(importlib.util.find_spec("psycopg2"))}))',
    ],
    { encoding: 'utf8', timeout: 10_000, windowsHide: true },
  );
  if (probe.status !== 0) {
    return { psycopg: false, psycopg2: false };
  }
  try {
    return JSON.parse((probe.stdout || '').trim()) as { psycopg: boolean; psycopg2: boolean };
  } catch {
    return { psycopg: false, psycopg2: false };
  }
}

export function appendPgSyncCommitOption(dsn: string): string {
  const trimmed = dsn.trim();
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error('Invalid PostgreSQL DSN URI');
  }
  if (parsed.protocol !== 'postgresql:' && parsed.protocol !== 'postgres:') {
    throw new Error(`Unsupported PostgreSQL DSN scheme: ${parsed.protocol}`);
  }
  const hashIdx = trimmed.indexOf('#');
  const head = hashIdx === -1 ? trimmed : trimmed.slice(0, hashIdx);
  const hash = hashIdx === -1 ? '' : trimmed.slice(hashIdx);
  const qIdx = head.indexOf('?');
  const base = qIdx === -1 ? head : head.slice(0, qIdx);
  const rawPairs = qIdx === -1 ? [] : head.slice(qIdx + 1).split('&').filter(Boolean);

  const kept: string[] = [];
  let existingOptions = '';
  try {
    for (const seg of rawPairs) {
      const eq = seg.indexOf('=');
      const key = decodeURIComponent(eq === -1 ? seg : seg.slice(0, eq));
      if (key.toLowerCase() === 'options') {
        existingOptions = eq === -1 ? '' : decodeURIComponent(seg.slice(eq + 1));
      } else {
        kept.push(seg);
      }
    }
  } catch {
    throw new Error('Invalid percent-encoding in PostgreSQL DSN query parameters');
  }
  const nextOptions = existingOptions.trim()
    ? `${existingOptions} -csynchronous_commit=on`
    : '-csynchronous_commit=on';
  kept.push(`options=${encodeURIComponent(nextOptions)}`);
  return `${base}?${kept.join('&')}${hash}`;
}

function verifyPgDurability(
  pythonBin: string,
  dsn: string,
  redactor: SecretRedactor,
): { current_schema: string | null; search_path: string; synchronous_commit: string } {
  const pyCode = [
    'import json, sys',
    'dsn = sys.argv[1]',
    'try:',
    '    import psycopg as pg',
    'except ImportError:',
    '    import psycopg2 as pg',
    'with pg.connect(dsn) as conn:',
    '    with conn.cursor() as cur:',
    '        cur.execute("SELECT current_schema(), current_setting(\'search_path\'), current_setting(\'synchronous_commit\')")',
    '        schema, search_path, sync_commit = cur.fetchone()',
    'print(json.dumps({"current_schema": schema, "search_path": search_path, "synchronous_commit": sync_commit}))',
  ].join('\n');
  const probe = spawnSync(pythonBin, ['-c', pyCode, dsn], {
    env: { ...process.env },
    encoding: 'utf8',
    timeout: 15_000,
    windowsHide: true,
  });
  if (probe.status !== 0) {
    throw new Error(
      `PostgreSQL live durability check failed (rc=${probe.status}): ${redactor.redactText((probe.stderr || probe.stdout || '').trim())}`,
    );
  }
  const res = JSON.parse((probe.stdout || '').trim()) as {
    current_schema: string | null;
    search_path: string;
    synchronous_commit: string;
  };
  if (res.synchronous_commit !== 'on') {
    throw new Error(
      `PostgreSQL live durability check failed: synchronous_commit='${res.synchronous_commit}' (expected 'on')`,
    );
  }
  return {
    current_schema: res.current_schema,
    search_path: redactor.redactText(String(res.search_path ?? '')),
    synchronous_commit: res.synchronous_commit,
  };
}

async function runPopulatedHttpAuthProbe(params: {
  modeLabel: string;
  gatewayUrl: string;
  noReadActorId: string;
  noReadActorToken: string;
  redactor: SecretRedactor;
}): Promise<Record<string, unknown>> {
  const probeClient = new SwarmariumHttpClient(params.gatewayUrl, {
    timeoutMs: 2_500,
    maxIdempotentTransportRetries: 2,
    redactor: params.redactor,
  });

  // 1. Positive control: authorized reader ('reader-1', has work:read) against populated audit log.
  const posResp = await probeClient.listAuditEvents(ACTOR_TOKENS['reader-1']!, {
    afterSeq: 0,
    limit: 10,
  });
  const posEvents = parseAuditEventsResponse(posResp.body, `${params.modeLabel}.populated_auth_probe`);
  if (posResp.status !== 200 || posEvents.length < 1) {
    throw new Error(
      `[${params.modeLabel}] Populated auth positive control expected HTTP 200 with >= 1 event, got status=${posResp.status}, rows=${posEvents.length}`,
    );
  }

  // 2. Negative control A: invalid bearer token -> HTTP 401 UNAUTHORIZED.
  let invalidStatus = 0;
  let invalidCode = '';
  try {
    await probeClient.listAuditEvents('invalid-bench-token', { afterSeq: 0, limit: 10 });
  } catch (err) {
    if (err instanceof SwarmariumHttpError) {
      invalidStatus = err.status;
      invalidCode = err.code;
    }
  }
  if (invalidStatus !== 401 || invalidCode !== 'UNAUTHORIZED') {
    throw new Error(
      `[${params.modeLabel}] Populated auth invalid-token probe expected 401 UNAUTHORIZED, got ${invalidStatus} ${invalidCode}`,
    );
  }

  // 3. Negative control B: live active actor WITHOUT work:read -> HTTP 403 PERMISSION_DENIED.
  let noReadStatus = 0;
  let noReadCode = '';
  try {
    await probeClient.listAuditEvents(params.noReadActorToken, { afterSeq: 0, limit: 10 });
  } catch (err) {
    if (err instanceof SwarmariumHttpError) {
      noReadStatus = err.status;
      noReadCode = err.code;
    }
  }
  if (noReadStatus !== 403 || noReadCode !== 'PERMISSION_DENIED') {
    throw new Error(
      `[${params.modeLabel}] Populated auth non-read actor probe expected 403 PERMISSION_DENIED, got ${noReadStatus} ${noReadCode}`,
    );
  }

  return {
    executed_after_measured_workload: true,
    authorized_reader_actor: 'reader-1',
    authorized_reader_status: posResp.status,
    authorized_reader_rows: posEvents.length,
    invalid_token_status: invalidStatus,
    invalid_token_code: invalidCode,
    valid_actor_without_work_read_actor: params.noReadActorId,
    valid_actor_without_work_read_status: noReadStatus,
    valid_actor_without_work_read_code: noReadCode,
  };
}

function upsertPgNoReadActor(params: {
  pythonBin: string;
  dsn: string;
  actorId: string;
  token: string;
  redactor: SecretRedactor;
}): void {
  const pyCode = [
    'import os, sys',
    'from swarmarium.store import open_store',
    'dsn, actor_id = sys.argv[1], sys.argv[2]',
    'token = os.environ["SWARMARIUM_BENCH_PROBE_TOKEN"]',
    'with open_store(dsn) as store:',
    '    store.upsert_actor(actor_id, "Bench Non-Read Probe", token, ["work:create"], active=True)',
  ].join('\n');
  const res = spawnSync(params.pythonBin, ['-c', pyCode, params.dsn, params.actorId], {
    cwd: REPO_ROOT,
    env: { ...process.env, SWARMARIUM_BENCH_PROBE_TOKEN: params.token },
    encoding: 'utf8',
    timeout: 15_000,
    windowsHide: true,
  });
  if (res.status !== 0) {
    throw new Error(
      `Failed to upsert PG non-read probe actor (rc=${res.status}): ${params.redactor.redactText((res.stderr || res.stdout || '').trim())}`,
    );
  }
}

async function main(): Promise<void> {
  const args = parseCliArgs(process.argv.slice(2));
  const outJson = getStringFlag(args, 'out-json');
  const outLog = getStringFlag(args, 'out-log');
  const runTag = getStringFlag(args, 'run-tag', `${Date.now().toString(36)}`)!;
  const pythonBin = resolveExecutablePath(getStringFlag(args, 'python', defaultPythonBin())!);
  const stdbPort = getIntFlag(args, 'stdb-port', 3145);
  const gwPort = getIntFlag(args, 'gateway-port', 3146);
  const pgGwPort = getIntFlag(args, 'pg-gateway-port', 3147);
  const pgDsnRaw =
    getStringFlag(args, 'pg-dsn') ||
    process.env.SWARMARIUM_BENCH_PG_DSN ||
    process.env.SWARMARIUM_TEST_PG_DSN ||
    '';

  const engineBin = resolveExecutablePath(getStringFlag(args, 'engine-bin', defaultEngineBin(REPO_ROOT))!);
  const cliBin = resolveExecutablePath(getStringFlag(args, 'cli-bin', defaultCliBin(REPO_ROOT))!);
  const modulePath = path.resolve(getStringFlag(args, 'module-path', path.join(REPO_ROOT, 'spacetime', 'module'))!);
  const rawRunDir = getStringFlag(args, 'run-dir', defaultRunDir(`bench-${runTag}`, REPO_ROOT))!;
  const runDir = assertPathOutsideRepo(path.resolve(rawRunDir), '--run-dir', REPO_ROOT);
  const dbName = getStringFlag(args, 'stdb-db', `swarmarium-bench-${runTag.toLowerCase().replace(/[^a-z0-9]/g, '')}`)!;

  const cfg: BenchmarkConfig = {
    steadyWarmupOrders: getIntFlag(args, 'steady-warmup-orders', 3),
    steadyMeasuredOrders: getIntFlag(args, 'steady-orders', 15),
    burstWorkers: getIntFlag(args, 'burst-workers', 4),
    burstWarmupOrdersPerWorker: getIntFlag(args, 'burst-warmup-orders-per-worker', 1),
    burstOrdersPerWorker: getIntFlag(args, 'burst-orders-per-worker', 5),
    reconnectTrials: getIntFlag(args, 'reconnect-trials', 8),
    reconnectInterveningCount: getIntFlag(args, 'reconnect-intervening', 3),
    freshnessTargetMs: getIntFlag(args, 'freshness-target-ms', 50),
    pollIntervalMs: getIntFlag(args, 'poll-interval-ms', 25),
    wsCompression: (getStringFlag(args, 'ws-compression', 'gzip') as 'gzip' | 'brotli' | 'none') ?? 'gzip',
    wsConfirmedReads: getBoolFlag(args, 'ws-confirmed-reads', true),
  };

  const redactor = new SecretRedactor();
  for (const actor of DEFAULT_TEST_ACTORS) {
    redactor.register(actor.token, `actor_${actor.actor_id}`);
  }
  if (pgDsnRaw) {
    redactor.register(pgDsnRaw, 'pg_dsn');
  }
  const pgDrivers = checkPythonPgDriver(pythonBin);
  const hasPgDriver = pgDrivers.psycopg || pgDrivers.psycopg2;
  let pgDsnSync = '';
  let pgLiveDurability: { current_schema: string | null; search_path: string; synchronous_commit: string } | null = null;
  if (pgDsnRaw) {
    pgDsnSync = appendPgSyncCommitOption(pgDsnRaw);
    redactor.register(pgDsnSync, 'pg_dsn_sync');
    if (hasPgDriver) {
      pgLiveDurability = verifyPgDurability(pythonBin, pgDsnSync, redactor);
    }
  }
  const logger = new BenchLogger(redactor);
  const wsMeter = new WsTrafficMeter();

  const stdb = new ManagedStdbServer({
    engineBin,
    cliBin,
    modulePath,
    runDir,
    port: stdbPort,
    dbName,
    redactor,
  });
  let stdbGw: ManagedGatewayServer | null = null;
  let pgGw: ManagedGatewayServer | null = null;

  try {
    logger.log(`Benchmark start: isolated loopback STDB on 127.0.0.1:${stdbPort}, gateway on 127.0.0.1:${gwPort}`);
    await stdb.bootstrapAndPublish();
    stdbGw = new ManagedGatewayServer({
      repoRoot: REPO_ROOT,
      pythonBin,
      dsn: stdb.stdbDsn,
      port: gwPort,
      ownerToken: stdb.ownerToken,
      seedTestActors: true,
      redactor,
      logPath: path.join(runDir, 'stdb-gateway.log'),
    });
    const stdbGwReady = await stdbGw.start();
    const admin = stdb.createAdminClient();
    const adminHelper = new SwarmariumAdminHelper(admin);

    // Mint & bind authorized subscriber identity + unauth probe identity.
    const authSubId = await admin.mintIdentity('bench_auth_sub');
    await adminHelper.bindIdentity(authSubId.identity, 'reader-1');
    const unauthSubId = await admin.mintIdentity('bench_unauth_sub');

    // Seed 1 excluded setup work order outside timed measurement windows so both positive
    // authorized visibility (>= 1 row) and negative unbound isolation (0 rows) are verified
    // against non-empty committed state.
    const setupProbeClient = new SwarmariumHttpClient(stdbGwReady.url, {
      timeoutMs: 2_500,
      maxIdempotentTransportRetries: 2,
      redactor,
    });
    const setupWo = await setupProbeClient.createWorkOrder(ACTOR_TOKENS['creator-1']!, {
      title: `Bench auth-probe setup WO ${runTag}`,
      description: 'Excluded pre-measurement committed event for authorized positive-control and unbound 0-row probes',
      idempotencyKey: `b-auth-probe-${runTag}`,
    });
    const setupProbeWoId = String(setupWo.body.work_order.work_order_id);

    const authProbe = new NativeSubscriber({
      stdbUrl: stdb.stdbUrl,
      dbName,
      token: authSubId.token,
      confirmedReads: cfg.wsConfirmedReads,
      compression: cfg.wsCompression,
      label: 'bench-auth-probe',
      redactor,
    });
    const authApplied = await authProbe.connectAndSubscribe({ afterSeq: 0 });
    await authProbe.disconnect();
    if (authApplied.appliedRowsCount < 1) {
      throw new Error(
        `Authorized benchmark positive-control probe expected >= 1 committed row, got ${authApplied.appliedRowsCount}`,
      );
    }

    const unauthProbe = new NativeSubscriber({
      stdbUrl: stdb.stdbUrl,
      dbName,
      token: unauthSubId.token,
      confirmedReads: cfg.wsConfirmedReads,
      compression: cfg.wsCompression,
      label: 'bench-unauth-probe',
      redactor,
    });
    const unauthApplied = await unauthProbe.connectAndSubscribe({ afterSeq: 0 });
    await unauthProbe.disconnect();
    if (unauthApplied.appliedRowsCount !== 0) {
      throw new Error(`Unauthorized benchmark probe saw ${unauthApplied.appliedRowsCount} rows`);
    }

    // 1. Run stdb-push with transparent WebSocket byte meter installed.
    wsMeter.install();
    let stdbPushResult: Record<string, unknown>;
    try {
      const pushObserver = new StdbNativePushObserver({
        stdbUrl: stdb.stdbUrl,
        dbName,
        token: authSubId.token,
        wsMeter,
        compression: cfg.wsCompression,
        confirmedReads: cfg.wsConfirmedReads,
        redactor,
      });
      stdbPushResult = await runModeBenchmark({
        modeName: 'stdb-push',
        gatewayUrl: stdbGwReady.url,
        observer: pushObserver,
        cfg,
        redactor,
        logger,
        connectionConfig: {
          host: '127.0.0.1',
          command_transport: 'HTTP/1.1 Connection: close -> Swarmarium Python gateway -> POST /call/gateway?confirmed=true',
          observer_transport: `Native SpacetimeDB v2.17.0 WebSocket (generated bindings, compression=${cfg.wsCompression}, confirmedReads=${cfg.wsConfirmedReads})`,
          write_durability: 'SpacetimeDB ?confirmed=true',
        },
        authOutcomes: {
          authorized_observer_identity: authSubId.identity,
          authorized_observer_actor: 'reader-1',
          probe_seed_work_order_id: setupProbeWoId,
          probe_executed_with_committed_rows: true,
          authorized_positive_control_rows: authApplied.appliedRowsCount,
          unauthorized_unbound_probe_rows: unauthApplied.appliedRowsCount,
        },
        runTag,
      });
    } finally {
      wsMeter.uninstall();
    }

    // 2. Run stdb-pull attribution control (exact same confirmed STDB commands + explicit HTTP pull).
    const stdbPullObserver = new HttpAuditPullObserver({
      gatewayUrl: stdbGwReady.url,
      token: ACTOR_TOKENS['reader-1']!,
      pollIntervalMs: cfg.pollIntervalMs,
      redactor,
    });
    const stdbPullResult = await runModeBenchmark({
      modeName: 'stdb-pull',
      gatewayUrl: stdbGwReady.url,
      observer: stdbPullObserver,
      cfg,
      redactor,
      logger,
      connectionConfig: {
        host: '127.0.0.1',
        command_transport: 'HTTP/1.1 Connection: close -> Swarmarium Python gateway -> POST /call/gateway?confirmed=true',
        observer_transport: `HTTP/1.1 Connection: close polling GET /v1/audit?after_seq=<cursor>&limit=1000 every ${cfg.pollIntervalMs}ms`,
        write_durability: 'SpacetimeDB ?confirmed=true',
      },
      authOutcomes: {
        authorized_observer_actor: 'reader-1',
      },
      runTag,
    });

    // Post-workload populated HTTP read-authorization probe (strictly outside timed windows/traffic counters).
    const noReadActorId = `bench-noread-${runTag}`;
    const stdbNoReadToken = `bench-stdb-noread-${runTag}`;
    redactor.register(stdbNoReadToken, 'bench_stdb_noread_token');
    await adminHelper.upsertActor({
      actorId: noReadActorId,
      displayName: 'Bench Non-Read Probe',
      rawToken: stdbNoReadToken,
      permissions: ['work:create'],
      active: true,
    });
    const stdbPullPopulatedProbe = await runPopulatedHttpAuthProbe({
      modeLabel: 'stdb-pull',
      gatewayUrl: stdbGwReady.url,
      noReadActorId,
      noReadActorToken: stdbNoReadToken,
      redactor,
    });
    ((stdbPullResult.correctness as Record<string, unknown>).auth_outcomes as Record<string, unknown>).populated_audit_probe =
      stdbPullPopulatedProbe;

    // 3. Run pg-pull comparator ONLY if live PG DSN AND Python PG driver are available; otherwise honest skip.
    let pgPullResult: Record<string, unknown>;

    if (pgDsnSync && hasPgDriver && pgLiveDurability) {
      logger.log(
        `[pg-pull] Starting baseline PostgreSQL gateway (verified synchronous_commit=${pgLiveDurability.synchronous_commit}, current_schema=${pgLiveDurability.current_schema}, search_path=${pgLiveDurability.search_path}) on 127.0.0.1:${pgGwPort}...`,
      );
      pgGw = new ManagedGatewayServer({
        repoRoot: REPO_ROOT,
        pythonBin,
        dsn: pgDsnSync,
        port: pgGwPort,
        seedTestActors: true,
        redactor,
        logPath: path.join(runDir, 'pg-gateway.log'),
      });
      const pgGwReady = await pgGw.start();
      const pgPullObserver = new HttpAuditPullObserver({
        gatewayUrl: pgGwReady.url,
        token: ACTOR_TOKENS['reader-1']!,
        pollIntervalMs: cfg.pollIntervalMs,
        redactor,
      });
      pgPullResult = await runModeBenchmark({
        modeName: 'pg-pull',
        gatewayUrl: pgGwReady.url,
        observer: pgPullObserver,
        cfg,
        redactor,
        logger,
        connectionConfig: {
          host: '127.0.0.1',
          command_transport: 'HTTP/1.1 Connection: close -> Swarmarium Python gateway -> PostgreSQL (synchronous_commit=on)',
          observer_transport: `HTTP/1.1 Connection: close polling GET /v1/audit?after_seq=<cursor>&limit=1000 every ${cfg.pollIntervalMs}ms`,
          write_durability: 'PostgreSQL synchronous_commit=on',
          verified_synchronous_commit: pgLiveDurability.synchronous_commit,
          verified_current_schema: pgLiveDurability.current_schema,
          verified_search_path: pgLiveDurability.search_path,
        },
        authOutcomes: {
          authorized_observer_actor: 'reader-1',
        },
        runTag,
      });

      // Post-workload populated HTTP read-authorization probe on PG (outside timed windows/traffic counters).
      const pgNoReadToken = `bench-pg-noread-${runTag}`;
      redactor.register(pgNoReadToken, 'bench_pg_noread_token');
      upsertPgNoReadActor({
        pythonBin,
        dsn: pgDsnSync,
        actorId: noReadActorId,
        token: pgNoReadToken,
        redactor,
      });
      const pgPullPopulatedProbe = await runPopulatedHttpAuthProbe({
        modeLabel: 'pg-pull',
        gatewayUrl: pgGwReady.url,
        noReadActorId,
        noReadActorToken: pgNoReadToken,
        redactor,
      });
      ((pgPullResult.correctness as Record<string, unknown>).auth_outcomes as Record<string, unknown>).populated_audit_probe =
        pgPullPopulatedProbe;
    } else {
      const reasons: string[] = [];
      if (!pgDsnRaw) {
        reasons.push('no --pg-dsn / SWARMARIUM_BENCH_PG_DSN / SWARMARIUM_TEST_PG_DSN was supplied');
      }
      if (!hasPgDriver) {
        reasons.push('neither psycopg nor psycopg2 is installed in this Python environment');
      }
      logger.log(`[pg-pull] SKIPPED honestly: ${reasons.join('; ')}. No PG metrics fabricated.`);
      pgPullResult = {
        status: 'skipped',
        mode: 'pg-pull',
        pg_dsn_configured: Boolean(pgDsnRaw),
        python_pg_driver_available: hasPgDriver,
        python_pg_drivers: pgDrivers,
        reason: `PostgreSQL baseline comparator was not executed because ${reasons.join(' and ')}. No PostgreSQL metrics were fabricated.`,
        how_to_run:
          'Install psycopg[binary]>=3.1 (or psycopg2-binary) and run with --pg-dsn "postgresql://user:pass@127.0.0.1:5432/swarmarium_bench" (synchronous_commit=on is enforced automatically via libpq options).',
      };
    }

    const report: Record<string, unknown> = {
      benchmark: 'swarmarium_comparative_push_vs_pull',
      timestamp_utc: new Date().toISOString(),
      synthetic_fixture: {
        lifecycle: 'create -> claim -> submit -> review(APPROVE)',
        transitions_per_work_order: 4,
        llm_or_inference_time_included: false,
        percentile_method: 'nearest-rank over measured samples (warmup excluded)',
        clock: 'process.hrtime.bigint() monotonic nanosecond clock',
      },
      environment: {
        node_version: process.version,
        spacetimedb_sdk_version: '2.17.0',
        spacetimedb_engine_version: '2.17.0',
        stdb_url: stdb.stdbUrl,
        stdb_db: dbName,
        stdb_gateway_url: stdbGwReady.url,
        owner_token_fingerprint: tokenFingerprint(stdb.ownerToken),
      },
      metric_definitions: {
        command_to_visible_ms:
          'Primary inclusive metric: elapsed monotonic time from HTTP command request dispatch start until the visible update arrives on the observer (matched by unique work_order_id + event_type + version and verified against contiguous audit seq), strictly excluding untimed steady_state_pacing pre-dispatch delays and including ONLY any socket/transport stall occurring before visibility.',
        steady_state_pacing:
          'Deterministic untimed per-command pre-dispatch delay in two_client_steady_state varying across one pollIntervalMs via an 8-bucket coprime stride ((stepIndex * 3) % 8, e.g. [0, 9, 18, 3, 12, 21, 6, 15] ms for poll_interval_ms=25), applied identically across stdb-push, stdb-pull, and pg-pull strictly before each transition timer starts (excluded from command_rtt_ms and command_to_visible_ms; included in steady-state wall-clock elapsed_ms) to eliminate HTTP poll phase-locking.',
        freshness_slo:
          'Per-workload achieved freshness: fraction of all measured transitions meeting command_to_visible_ms <= freshness_target_ms (hit_count / total_count).',
        http_window_accounting:
          'Start-window generation-scoped HTTP accounting: every logical call/poll captures its active window at start so all attempts, retries, terminal failures, pending_attempts, completed requests, poll classifications (empty_polls/non_empty_polls/failed_active_polls), and completed-exchange bytes (req_body_bytes, res_body_bytes, tcp_bytes_written, tcp_bytes_read; excluding partial failed or in-flight socket bytes) stay strictly on their start window across resets: attempts_started === requests + transport_retries + failed_attempts + pending_attempts.',
        retry_stall_crossover:
          'Raw command/observer transport retry and failure counts, command/delivering-poll retry-tag counts (command_or_delivery_retry_tagged_transitions, command_or_delivery_retry_tagged_fraction), and a separate explicit timing-and-retry co-occurrence indicator (timing_based_stall_dominated: measured command_to_visible_ms >= 1000ms on >= 50% of samples coinciding with measured transport_retries > 0). Co-occurrence alone does not establish root-cause attribution or separate host/loopback HTTP transport effects from database-engine latency. Inclusive all-sample metrics remain primary; without_command_or_delivery_retry_command_to_visible_ms is a secondary retry-tag subset (criterion: command_transport_retries === 0 && delivering_poll_transport_retries === 0) that does NOT prove causal absence of earlier stalled empty polls and notes that in push mode visibility can precede a later command HTTP response retry.',
        commit_return_to_visible_ms:
          'Elapsed monotonic time from HTTP command response completion until observer visibility (may be negative for stdb-push when WS delivery arrives before Python HTTP gateway finishes writing the HTTP response or if the command HTTP response stalls after commit).',
        command_rtt_ms:
          'Full HTTP command round-trip elapsed monotonic time from HTTP command request dispatch start through final HTTP response end, including all transport retries (reported separately from command_to_visible_ms).',
        reconnect_to_caught_up_ms:
          'Elapsed monotonic time from reconnect initiation until intervening seq continuity is verified. Reconnect scope differs by transport: stdb-push measures full same-identity WebSocket reconnect (WS token fetch + TCP/WS handshake + cursor subscription onApplied), whereas stdb-pull and pg-pull measure explicit stateless HTTP cursor catch-up poll(s) (GET /v1/audit?after_seq=<cursor>&limit=1000) without persistent session re-establishment.',
        small_sample_tail_note:
          'Nearest-rank percentiles are exact order statistics over measured samples (warmup excluded). For small sample counts (n <= 19, e.g., reconnect_trials=8 or 4), ceil(0.95 * n) == ceil(0.99 * n) == n, so p95_ms and p99_ms both equal max_ms by definition.',
      },
      exchange_shape_disclosure: [
        'All executed modes dispatch commands through the unmodified baseline Swarmarium HTTP/1.1 Python ThreadingHTTPServer gateway using Connection: close (fresh TCP connection per HTTP request).',
        'stdb-push observes events over a persistent SpacetimeDB v2.17.0 native WebSocket carrying compressed BSATN frames directly from spacetimedb-standalone (bypassing the Python HTTP gateway on the read/push path).',
        'stdb-pull uses the exact same confirmed SpacetimeDB command path as stdb-push, isolating the observer delivery delta (native WS push vs Connection: close JSON HTTP polling at poll_interval_ms through the Python gateway).',
        'HTTP traffic uses start-window generation-scoped accounting reporting exact UTF-8 JSON body bytes (req_body_bytes/res_body_bytes) and completed-exchange TCP socket bytes including HTTP lines/headers (tcp_bytes_written/tcp_bytes_read), plus explicit attempts_started, requests, transport_retries, failed_attempts, and pending_attempts counts. When transient loopback socket timeouts or resets occur on baseline Python ThreadingHTTPServer (Connection: close), the benchmark runner uses explicit Idempotency-Key retries (up to 2) and retains full wall-clock retry latency inside inclusive measured percentiles (never dropped or hidden).',
        'WebSocket traffic reports exact compressed WS application message payload bytes passed through globalThis.WebSocket send()/message events (excluding 2-14B WS frame headers, TCP/IP headers, and HTTP Upgrade headers; /v1/identity/websocket-token HTTP response body counted separately).',
        'Performance claims against PostgreSQL are strictly withheld unless pg-pull has status="completed" with matched live evidence in this same report.',
      ],
      modes: {
        stdb_push: stdbPushResult,
        stdb_pull: stdbPullResult,
        pg_pull: pgPullResult,
      },
    };

    const sanitizedReport = redactor.redactValue(report);
    const jsonText = `${JSON.stringify(sanitizedReport, null, 2)}\n`;
    const logText = redactor.redactText(logger.getText());
    redactor.assertClean(jsonText);
    redactor.assertClean(logText);

    if (outJson) {
      assertOutsideRepo(outJson, '--out-json');
      fs.mkdirSync(path.dirname(outJson), { recursive: true });
      fs.writeFileSync(outJson, jsonText, 'utf8');
    }
    if (outLog) {
      assertOutsideRepo(outLog, '--out-log');
      fs.mkdirSync(path.dirname(outLog), { recursive: true });
      fs.writeFileSync(outLog, logText, 'utf8');
    }
    logger.log('BENCHMARK RUN COMPLETE.');
  } finally {
    wsMeter.uninstall();
    if (pgGw) {
      await pgGw.stop();
    }
    if (stdbGw) {
      await stdbGw.stop();
    }
    await stdb.stopEngine();
    logger.log('Stopped all managed benchmark servers cleanly.');
  }
}

const isDirectRun =
  process.argv[1] !== undefined && path.resolve(process.argv[1]) === path.resolve(__filename);

if (isDirectRun) {
  main().catch((err) => {
    process.stderr.write(`BENCHMARK FAILED: ${err instanceof Error ? err.message : String(err)}\n`);
    process.exitCode = 1;
  });
}
