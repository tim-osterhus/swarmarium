import type { Identity } from 'spacetimedb';
import {
  DbConnection,
  type ErrorContext,
  type EventContext,
  type SubscriptionEventContext,
  type SubscriptionHandle,
} from './module_bindings/index.js';
import type { SecretRedactor } from './redact.js';
import { hrNowNs, nsToMs, type ObservedEventRecord } from './stats.js';

export type MyEventRow = ReturnType<DbConnection['db']['myEvents']['iter']> extends Iterable<infer R> ? R : never;

export interface SubscriberOptions {
  stdbUrl: string;
  dbName: string;
  token?: string;
  confirmedReads?: boolean;
  compression?: 'gzip' | 'brotli' | 'none';
  label?: string;
  redactor?: SecretRedactor;
}

export interface ConnectApplyResult {
  identityHex: string;
  sqlQuery: string;
  appliedRowsCount: number;
  appliedEvents: ObservedEventRecord[];
  connectDurationMs: number;
  connectToAppliedMs: number;
  cacheMatchesApplied: boolean;
}

export interface ArrivalRecord {
  seq: number;
  receivedAtNs: bigint;
  source: 'initial_applied' | 'live_insert';
  sessionIndex: number;
  event: ObservedEventRecord;
}

export interface DeleteRecord {
  seq: number;
  deletedAtNs: bigint;
  sessionIndex: number;
  event: ObservedEventRecord;
}

export function rowToObservedEvent(row: MyEventRow): ObservedEventRecord {
  return {
    seq: Number(row.seq),
    event_type: row.eventType,
    work_order_id: row.workOrderId,
    actor_id: row.actorId,
    version: row.version,
    fence_token: row.fenceToken,
    payload_json: row.payloadJson,
    created_at_ms: Number(row.createdAtMs),
  };
}

export class NativeSubscriber {
  private readonly stdbUrl: string;
  private readonly dbName: string;
  private readonly confirmedReads?: boolean;
  private readonly compression: 'gzip' | 'brotli' | 'none';
  private readonly label: string;
  private readonly redactor?: SecretRedactor;

  private conn: DbConnection | null = null;
  private subHandle: SubscriptionHandle | null = null;
  private disconnectedPromise: Promise<void> | null = null;
  private resolveDisconnected: (() => void) | null = null;

  private _initialIdentityHex: string | null = null;
  private _currentIdentityHex: string | null = null;
  private _savedToken: string | undefined;
  private _lastSeenSeq = 0;
  private _sessionIndex = 0;
  private _isConnected = false;

  private readonly eventsBySeq = new Map<number, ObservedEventRecord>();
  private readonly arrivalBySeqNs = new Map<number, bigint>();
  private readonly arrivals: ArrivalRecord[] = [];
  private readonly duplicates: Array<{ seq: number; sessionIndex: number; reason: string }> = [];
  private readonly deletes: DeleteRecord[] = [];
  private readonly seqWaiters = new Map<number, Array<(arrivalNs: bigint) => void>>();
  private readonly deleteWaiters: Array<() => void> = [];
  private readonly insertCallbacks: Array<(record: ArrivalRecord) => void> = [];

  constructor(opts: SubscriberOptions) {
    this.stdbUrl = opts.stdbUrl;
    this.dbName = opts.dbName;
    this._savedToken = opts.token;
    this.confirmedReads = opts.confirmedReads;
    this.compression = opts.compression ?? 'gzip';
    this.label = opts.label ?? 'subscriber';
    this.redactor = opts.redactor;
    if (this._savedToken) {
      this.redactor?.register(this._savedToken, `${this.label}_token`);
    }
  }

  get initialIdentityHex(): string | null {
    return this._initialIdentityHex;
  }

  get identityHex(): string | null {
    return this._currentIdentityHex;
  }

  get lastSeenSeq(): number {
    return this._lastSeenSeq;
  }

  get isConnected(): boolean {
    return this._isConnected;
  }

  get sessionCount(): number {
    return this._sessionIndex;
  }

  get duplicateCount(): number {
    return this.duplicates.length;
  }

  get duplicateRecords(): readonly { seq: number; sessionIndex: number; reason: string }[] {
    return this.duplicates;
  }

  get deleteHistory(): readonly DeleteRecord[] {
    return this.deletes;
  }

  get arrivalHistory(): readonly ArrivalRecord[] {
    return this.arrivals;
  }

  getObservedEvent(seq: number): ObservedEventRecord | undefined {
    return this.eventsBySeq.get(seq);
  }

  getArrivalNs(seq: number): bigint | undefined {
    return this.arrivalBySeqNs.get(seq);
  }

  getAllObservedEventsSorted(): ObservedEventRecord[] {
    return [...this.eventsBySeq.values()].sort((a, b) => a.seq - b.seq);
  }

  getCurrentCacheEventsSorted(): ObservedEventRecord[] {
    if (!this.conn) {
      return [];
    }
    const rows: ObservedEventRecord[] = [];
    for (const row of this.conn.db.myEvents.iter()) {
      rows.push(rowToObservedEvent(row));
    }
    return rows.sort((a, b) => a.seq - b.seq);
  }

  onEventInsert(cb: (record: ArrivalRecord) => void): void {
    this.insertCallbacks.push(cb);
  }

  /**
   * Resets in-memory cursor/event tracking ONLY (keeps saved identity & token).
   * Used between benchmark phases when reusing a bound identity cleanly.
   */
  resetObservedCounters(newCursor = 0): void {
    this.eventsBySeq.clear();
    this.arrivalBySeqNs.clear();
    this.arrivals.length = 0;
    this.duplicates.length = 0;
    this.deletes.length = 0;
    this._lastSeenSeq = newCursor;
  }

  /**
   * Exports minimal in-memory reconnect checkpoint for cross-process restart coordination
   * (caller is responsible for storing strictly outside the repository and scrubbing after use).
   */
  exportReconnectCheckpoint(): {
    identityHex: string;
    token: string;
    lastSeenSeq: number;
  } {
    if (!this._currentIdentityHex || !this._savedToken) {
      throw new Error(`Subscriber ${this.label} has no active identity/token to export`);
    }
    return {
      identityHex: this._currentIdentityHex,
      token: this._savedToken,
      lastSeenSeq: this._lastSeenSeq,
    };
  }

  async connectAndSubscribe(options?: {
    afterSeq?: number;
    timeoutMs?: number;
    expectSameIdentity?: boolean;
  }): Promise<ConnectApplyResult> {
    if (this._isConnected || this.conn !== null) {
      throw new Error(`Subscriber ${this.label} is already connected; disconnect() before reconnecting`);
    }
    const timeoutMs = options?.timeoutMs ?? 15_000;
    const afterSeq = options?.afterSeq;
    const sqlQuery =
      afterSeq !== undefined && afterSeq > 0
        ? `SELECT * FROM my_events WHERE seq > ${Math.floor(afterSeq)}`
        : 'SELECT * FROM my_events';

    this._sessionIndex += 1;
    const sessionIndex = this._sessionIndex;
    const startNs = hrNowNs();
    let connectNs = startNs;
    let applied = false;

    const sessionSeenSeqs = new Set<number>();
    const appliedFromCacheSeqs = new Set<number>();
    const appliedInsertCallbackSeqs = new Set<number>();
    const appliedEvents: ObservedEventRecord[] = [];

    const recordEvent = (
      ev: ObservedEventRecord,
      receivedAtNs: bigint,
      source: 'initial_applied' | 'live_insert',
    ): void => {
      if (sessionSeenSeqs.has(ev.seq)) {
        this.duplicates.push({
          seq: ev.seq,
          sessionIndex,
          reason: `duplicate_${source}_within_session`,
        });
      } else if (afterSeq !== undefined && afterSeq > 0 && ev.seq <= afterSeq) {
        this.duplicates.push({
          seq: ev.seq,
          sessionIndex,
          reason: `row_at_or_below_cursor_${afterSeq}`,
        });
      } else if (afterSeq !== undefined && afterSeq > 0 && this.eventsBySeq.has(ev.seq)) {
        this.duplicates.push({
          seq: ev.seq,
          sessionIndex,
          reason: 'duplicate_seq_across_cursor_reconnect',
        });
      }
      sessionSeenSeqs.add(ev.seq);

      this.eventsBySeq.set(ev.seq, ev);
      if (!this.arrivalBySeqNs.has(ev.seq)) {
        this.arrivalBySeqNs.set(ev.seq, receivedAtNs);
      }
      if (ev.seq > this._lastSeenSeq) {
        this._lastSeenSeq = ev.seq;
      }

      const record: ArrivalRecord = {
        seq: ev.seq,
        receivedAtNs,
        source,
        sessionIndex,
        event: ev,
      };
      this.arrivals.push(record);

      const waiters = this.seqWaiters.get(ev.seq);
      if (waiters) {
        this.seqWaiters.delete(ev.seq);
        for (const fn of waiters) {
          fn(receivedAtNs);
        }
      }
      for (const cb of this.insertCallbacks) {
        cb(record);
      }
    };

    this.disconnectedPromise = new Promise<void>((resolve) => {
      this.resolveDisconnected = resolve;
    });

    return await new Promise<ConnectApplyResult>((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (!settled) {
          settled = true;
          try {
            this.conn?.disconnect();
          } catch {
            // Ignore teardown errors on timeout.
          }
          reject(new Error(`Subscriber ${this.label} timed out after ${timeoutMs}ms waiting for onApplied (${sqlQuery})`));
        }
      }, timeoutMs);

      const fail = (err: unknown) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          const msg = this.redactor ? this.redactor.sanitizeError(err) : String(err);
          reject(new Error(`Subscriber ${this.label} failed: ${msg}`));
        }
      };

      const builder = DbConnection.builder()
        .withUri(this.stdbUrl)
        .withDatabaseName(this.dbName)
        .withCompression(this.compression);

      if (this._savedToken) {
        builder.withToken(this._savedToken);
      }
      if (this.confirmedReads !== undefined) {
        builder.withConfirmedReads(this.confirmedReads);
      }

      builder
        .onConnect((conn: DbConnection, identity: Identity, token: string) => {
          connectNs = hrNowNs();
          const hex = identity.toHexString();
          this.redactor?.register(token, `${this.label}_token`);
          if (this._initialIdentityHex === null) {
            this._initialIdentityHex = hex;
          } else if (options?.expectSameIdentity && hex !== this._initialIdentityHex) {
            fail(
              new Error(
                `Same-identity assertion failed: expected ${this._initialIdentityHex}, got ${hex}`,
              ),
            );
            return;
          }
          this._currentIdentityHex = hex;
          this._savedToken = token;
          this._isConnected = true;

          conn.db.myEvents.onInsert((ctx: EventContext, row: MyEventRow) => {
            const receivedAtNs = hrNowNs();
            const ev = rowToObservedEvent(row);
            // In SpacetimeDB v2.17.0 SDK, SubscribeApplied updates the client table cache,
            // emits onApplied FIRST, then dispatches pending onInsert callbacks with
            // ctx.event.tag === 'SubscribeApplied'. Avoid double-counting initial applied rows.
            if (ctx.event.tag === 'SubscribeApplied') {
              if (appliedInsertCallbackSeqs.has(ev.seq)) {
                this.duplicates.push({
                  seq: ev.seq,
                  sessionIndex,
                  reason: 'duplicate_subscribe_applied_insert_callback',
                });
                this.arrivals.push({
                  seq: ev.seq,
                  receivedAtNs,
                  source: 'initial_applied',
                  sessionIndex,
                  event: ev,
                });
                return;
              }
              appliedInsertCallbackSeqs.add(ev.seq);
              if (appliedFromCacheSeqs.has(ev.seq)) {
                return;
              }
              recordEvent(ev, receivedAtNs, 'initial_applied');
              return;
            }
            recordEvent(ev, receivedAtNs, applied ? 'live_insert' : 'initial_applied');
          });

          conn.db.myEvents.onDelete((_ctx: EventContext, row: MyEventRow) => {
            const deletedAtNs = hrNowNs();
            const ev = rowToObservedEvent(row);
            this.deletes.push({
              seq: ev.seq,
              deletedAtNs,
              sessionIndex,
              event: ev,
            });
            const waiters = this.deleteWaiters.splice(0, this.deleteWaiters.length);
            for (const fn of waiters) {
              fn();
            }
          });

          this.subHandle = conn
            .subscriptionBuilder()
            .onApplied((ctx: SubscriptionEventContext) => {
              applied = true;
              const appliedNs = hrNowNs();
              const cacheRows: ObservedEventRecord[] = [];
              for (const row of ctx.db.myEvents.iter()) {
                cacheRows.push(rowToObservedEvent(row));
              }
              cacheRows.sort((a, b) => a.seq - b.seq);
              for (const ev of cacheRows) {
                appliedFromCacheSeqs.add(ev.seq);
                appliedEvents.push(ev);
                if (!sessionSeenSeqs.has(ev.seq)) {
                  recordEvent(ev, appliedNs, 'initial_applied');
                }
              }

              if (!settled) {
                settled = true;
                clearTimeout(timer);
                resolve({
                  identityHex: hex,
                  sqlQuery,
                  appliedRowsCount: cacheRows.length,
                  appliedEvents: [...appliedEvents],
                  connectDurationMs: nsToMs(connectNs - startNs),
                  connectToAppliedMs: nsToMs(appliedNs - startNs),
                  cacheMatchesApplied: appliedEvents.length === cacheRows.length,
                });
              }
            })
            .onError((ctx: ErrorContext) => {
              fail(ctx.event ?? new Error('Subscription error'));
            })
            .subscribe([sqlQuery]);
        })
        .onConnectError((_ctx: ErrorContext, err: Error) => {
          fail(err);
        })
        .onDisconnect((_ctx: ErrorContext, _err?: Error) => {
          this._isConnected = false;
          this.conn = null;
          this.subHandle = null;
          if (this.resolveDisconnected) {
            const r = this.resolveDisconnected;
            this.resolveDisconnected = null;
            r();
          }
        });

      this.conn = builder.build();
    });
  }

  async disconnect(timeoutMs = 5_000): Promise<void> {
    if (!this.conn) {
      this._isConnected = false;
      return;
    }
    const waitDisc = this.disconnectedPromise ?? Promise.resolve();
    try {
      this.conn.disconnect();
    } catch {
      // Ignore already-closing socket errors.
    }
    await Promise.race([
      waitDisc,
      new Promise<void>((resolve) => setTimeout(resolve, timeoutMs)),
    ]);
    this._isConnected = false;
    this.conn = null;
    this.subHandle = null;
  }

  async reconnectSameIdentity(options?: {
    afterSeq?: number;
    timeoutMs?: number;
  }): Promise<ConnectApplyResult> {
    if (!this._savedToken || !this._initialIdentityHex) {
      throw new Error(`Subscriber ${this.label} cannot reconnectSameIdentity before initial connect`);
    }
    if (this._isConnected || this.conn !== null) {
      await this.disconnect();
    }
    const cursor = options?.afterSeq ?? this._lastSeenSeq;
    return await this.connectAndSubscribe({
      afterSeq: cursor,
      timeoutMs: options?.timeoutMs,
      expectSameIdentity: true,
    });
  }

  async waitForSeq(targetSeq: number, timeoutMs = 10_000): Promise<{ seq: number; arrivalNs: bigint }> {
    const existing = this.arrivalBySeqNs.get(targetSeq);
    if (existing !== undefined) {
      return { seq: targetSeq, arrivalNs: existing };
    }
    return await new Promise<{ seq: number; arrivalNs: bigint }>((resolve, reject) => {
      const timer = setTimeout(() => {
        const list = this.seqWaiters.get(targetSeq);
        if (list) {
          const filtered = list.filter((fn) => fn !== onHit);
          if (filtered.length > 0) {
            this.seqWaiters.set(targetSeq, filtered);
          } else {
            this.seqWaiters.delete(targetSeq);
          }
        }
        reject(
          new Error(
            `Subscriber ${this.label} timed out after ${timeoutMs}ms waiting for seq=${targetSeq} (lastSeenSeq=${this._lastSeenSeq})`,
          ),
        );
      }, timeoutMs);

      const onHit = (arrivalNs: bigint) => {
        clearTimeout(timer);
        resolve({ seq: targetSeq, arrivalNs });
      };

      const list = this.seqWaiters.get(targetSeq) ?? [];
      list.push(onHit);
      this.seqWaiters.set(targetSeq, list);
    });
  }

  async waitForAtLeastDeletes(minTotalDeletes: number, timeoutMs = 5_000): Promise<number> {
    const deadline = Date.now() + timeoutMs;
    while (this.deletes.length < minTotalDeletes && Date.now() < deadline) {
      const remaining = Math.max(10, deadline - Date.now());
      await new Promise<void>((resolve) => {
        const timer = setTimeout(resolve, Math.min(remaining, 250));
        this.deleteWaiters.push(() => {
          clearTimeout(timer);
          resolve();
        });
      });
    }
    return this.deletes.length;
  }

  async waitForQuiet(quietMs = 500): Promise<{ newInsertsDuringQuiet: number; newDeletesDuringQuiet: number }> {
    const startInserts = this.arrivals.length;
    const startDeletes = this.deletes.length;
    await new Promise((resolve) => setTimeout(resolve, quietMs));
    return {
      newInsertsDuringQuiet: this.arrivals.length - startInserts,
      newDeletesDuringQuiet: this.deletes.length - startDeletes,
    };
  }
}
