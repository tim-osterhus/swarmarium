import { t } from 'spacetimedb/server';
import spacetimedb, { auditEvent } from './schema';
import { dispatchGatewayInTx } from './gateway';
import { GatewayRejection } from './validators';

// Root module entry: export ONLY default schema and registered SpacetimeDB exports.
export { default } from './schema';

/**
 * Runs once when the database is first published.
 * Enrolls the publisher's identity (`ctx.sender`) as the sole gateway owner
 * and initializes the strictly monotonic audit sequence counter at 1.
 */
export const init = spacetimedb.init((ctx) => {
  if (!ctx.db.ownerMeta.singleton.find(1)) {
    ctx.db.ownerMeta.insert({
      singleton: 1,
      ownerIdentity: ctx.sender,
      initializedAtMs: ctx.timestamp.toMillis(),
    });
  }
  if (!ctx.db.seqCounter.singleton.find(1)) {
    ctx.db.seqCounter.insert({
      singleton: 1,
      nextSeq: 1n,
    });
  }
});

/**
 * Public identity-scoped event stream view (`my_events`).
 *
 * Uses SpacetimeDB's query builder (`rightSemijoin` on indexed columns) over two
 * private tables: `reader_grants` (filtered by `ctx.sender`) and `audit_events`.
 *
 * Authorization & v2.17.0 boundary semantics:
 * - Unauthorized, unbound, inactive, or revoked identities have no row in
 *   `reader_grants`, so they observe zero rows on subscribe, live transitions,
 *   and reconnect.
 * - Live revocation deletes the subscriber's `reader_grants` row atomically
 *   within the revoking transaction, immediately removing rows from active
 *   subscriptions and preventing any subsequent event pushes.
 * - Unrevocation / re-grant re-inserts the `reader_grants` row, which
 *   re-materializes the append-only `audit_events` history (including events
 *   committed during the revoked window) as well as future events. Subscribers
 *   track application-level `last_seen_seq` cursors for catch-up/deduplication.
 */
export const myEvents = spacetimedb.view(
  { name: 'my_events', public: true },
  t.array(auditEvent.rowType),
  (ctx) =>
    ctx.from.readerGrant
      .where((g) => g.identity.eq(ctx.sender))
      .rightSemijoin(ctx.from.auditEvent, (g, e) => g.streamKey.eq(e.streamKey))
);

/**
 * Single owner-gated transactional gateway procedure.
 * Executes exactly one retry-safe `ctx.withTx` per call.
 * Expected business/auth/validation rejections abort the transaction cleanly
 * (zero DB mutations) and return an HTTP-shaped JSON envelope.
 */
export const gateway = spacetimedb.procedure(
  {
    op: t.string(),
    tokenHash: t.string(),
    argsJson: t.string(),
  },
  t.string(),
  (ctx, { op, tokenHash, argsJson }) => {
    try {
      const res = ctx.withTx((tx) => dispatchGatewayInTx(tx, op, tokenHash, argsJson));
      return `{"status":${res.status},"body":${res.bodyJson},"replayed":${res.replayed}}`;
    } catch (err) {
      if (err instanceof GatewayRejection) {
        return JSON.stringify({
          status: err.status,
          body: {
            error: {
              code: err.code,
              message: err.message,
            },
          },
          replayed: false,
        });
      }
      throw err;
    }
  }
);

// Only the local origin's publisher can access the private dashboard. Read
// all current rows for this single-owner installation, never audit history
// unless exporting. Apply only deltas under a transactional revision guard.
export const dashboard = spacetimedb.procedure(
  { op: t.string(), args: t.string() }, t.string(),
  (ctx, {op, args}) => ctx.withTx(tx => {
    const db = tx.db;
    if (!db.ownerMeta.singleton.find(1)?.ownerIdentity.isEqual(tx.sender)) {
      return 'denied';
    }
    const tables = {
      owner: db.dashboardOwner, assignments: db.dashboardAssignment,
      review: db.dashboardReview, sessions: db.dashboardSession,
    };
    const rev = db.dashboardRevision.singleton.find(1);
    const version = rev?.version ?? 0;
    if (op === 'read' || op === 'export') {
      const rows = Object.fromEntries(Object.entries(tables).map(([name, table]) =>
        [name, Object.fromEntries(Array.from(table.iter(), r => [r.id, JSON.parse(r.payload)]))]));
      const audit = op === 'export'
        ? Array.from(db.dashboardAudit.iter()).sort((a,b) => Number(a.seq - b.seq))
            .map(r => ({at: Number(r.at), event:r.event})) : [];
      return JSON.stringify({version, rows, audit});
    }
    if (op !== 'commit') return 'denied';
    const edit = JSON.parse(args);
    if (edit.version !== version) return 'conflict';
    for (const [name,table] of Object.entries(tables)) {
      for (const [id, row] of Object.entries(edit.changes[name])) {
        if (row === null) table.id.delete(id);
        else {
          const updated = {id, payload: JSON.stringify(row)};
          if (table.id.find(id)) table.id.update(updated);
          else table.insert(updated);
        }
      }
    }
    for (const row of edit.audit) {
      db.dashboardAudit.insert({seq:0n, at:BigInt(row.at), event:row.event});
    }
    if (rev) db.dashboardRevision.singleton.update({singleton:1, version:version+1});
    else db.dashboardRevision.insert({singleton:1, version:1});
    return 'ok';
  })
);
