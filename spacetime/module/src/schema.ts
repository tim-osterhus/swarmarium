import { schema, table, t, type Infer, type InferSchema } from 'spacetimedb/server';

// ALL tables are private by default (no `public: true` on any state/actor/audit/receipt table).
// External clients can subscribe ONLY to the identity-scoped `my_events` view.

export const ownerMeta = table(
  { name: 'owner_meta' },
  {
    singleton: t.u8().primaryKey(),
    ownerIdentity: t.identity(),
    initializedAtMs: t.i64(),
  }
);

export const seqCounter = table(
  { name: 'seq_counter' },
  {
    singleton: t.u8().primaryKey(),
    nextSeq: t.u64(),
  }
);

export const actor = table(
  { name: 'actors' },
  {
    actorId: t.string().primaryKey(),
    displayName: t.string(),
    tokenHash: t.string().unique(),
    permissionsJson: t.string(),
    active: t.bool(),
    createdAtMs: t.i64(),
    updatedAtMs: t.i64(),
  }
);

export const identityBinding = table(
  { name: 'identity_bindings' },
  {
    identity: t.identity().primaryKey(),
    actorId: t.string().index('btree'),
    createdAtMs: t.i64(),
    updatedAtMs: t.i64(),
  }
);

export const readerGrant = table(
  { name: 'reader_grants' },
  {
    identity: t.identity().primaryKey(),
    actorId: t.string().index('btree'),
    streamKey: t.u8().index('btree'),
  }
);

export const workOrder = table(
  { name: 'work_orders' },
  {
    workOrderId: t.string().primaryKey(),
    title: t.string(),
    description: t.string(),
    payloadJson: t.string(),
    status: t.string().index('btree'),
    version: t.u32(),
    fenceToken: t.u32(),
    createdBy: t.string(),
    activeHolderId: t.option(t.string()),
    claimedAtMs: t.option(t.i64()),
    leaseExpiresAtMs: t.option(t.i64()),
    latestSubmissionRev: t.u32(),
    createdAtMs: t.i64(),
    updatedAtMs: t.i64(),
  }
);

const workCheckpoint = table(
  { name: 'work_checkpoints' },
  {
    compositeKey: t.string().primaryKey(),
    workOrderId: t.string().index('btree'),
    version: t.u32(),
    fenceToken: t.u32(),
    authorActorId: t.string(),
    successorActorId: t.option(t.string()),
    reviewerActorId: t.option(t.string()),
    manifestSha256: t.string(),
    manifestJson: t.string(),
    createdAtMs: t.i64(),
  }
);

export type WorkCheckpointRow = Infer<typeof workCheckpoint.rowType>;

export const submission = table(
  {
    name: 'submissions',
    indexes: [
      {
        accessor: 'byWorkOrderRev',
        algorithm: 'btree',
        columns: ['workOrderId', 'revision'],
      },
    ],
  },
  {
    submissionId: t.string().primaryKey(),
    workOrderId: t.string(),
    revision: t.u32(),
    submitterActorId: t.string(),
    fenceToken: t.u32(),
    artifactRef: t.string(),
    artifactSha256: t.string(),
    testEvidenceJson: t.string(),
    createdAtMs: t.i64(),
  }
);

export const review = table(
  {
    name: 'reviews',
    indexes: [
      {
        accessor: 'byWorkOrderSubRev',
        algorithm: 'btree',
        columns: ['workOrderId', 'submissionRevision'],
      },
    ],
  },
  {
    reviewId: t.string().primaryKey(),
    workOrderId: t.string(),
    submissionRevision: t.u32(),
    artifactSha256: t.string(),
    reviewerActorId: t.string(),
    verdict: t.string(),
    notes: t.string(),
    createdAtMs: t.i64(),
  }
);

export const reviewMessage = table(
  {
    name: 'review_messages',
    indexes: [
      {
        accessor: 'bySenderSeq',
        algorithm: 'btree',
        columns: ['senderActorId', 'messageId'],
      },
      {
        accessor: 'byRecipientSeq',
        algorithm: 'btree',
        columns: ['recipientActorId', 'messageId'],
      },
      {
        accessor: 'bySubmissionKind',
        algorithm: 'btree',
        columns: ['workOrderId', 'submissionRevision', 'kind'],
      },
    ],
  },
  {
    messageId: t.u64().primaryKey(),
    kind: t.string(),
    senderActorId: t.string(),
    recipientActorId: t.string(),
    workOrderId: t.string(),
    submissionRevision: t.u32(),
    artifactRef: t.string(),
    artifactSha256: t.string(),
    contextRef: t.option(t.string()),
    verdict: t.option(t.string()),
    createdAtMs: t.i64(),
    observedAtMs: t.option(t.i64()),
    acknowledgedAtMs: t.option(t.i64()),
  }
);

export const auditEvent = table(
  {
    name: 'audit_events',
    indexes: [
      {
        accessor: 'byStreamSeq',
        algorithm: 'btree',
        columns: ['streamKey', 'seq'],
      },
      {
        accessor: 'byWorkOrderSeq',
        algorithm: 'btree',
        columns: ['workOrderId', 'seq'],
      },
    ],
  },
  {
    seq: t.u64().primaryKey(),
    streamKey: t.u8().index('btree'),
    eventType: t.string(),
    workOrderId: t.string(),
    actorId: t.string(),
    version: t.u32(),
    fenceToken: t.u32(),
    payloadJson: t.string(),
    createdAtMs: t.i64(),
  }
);

export const idempotencyRecord = table(
  { name: 'idempotency_records' },
  {
    compositeKey: t.string().primaryKey(),
    actorId: t.string().index('btree'),
    action: t.string(),
    idempotencyKey: t.string(),
    requestHash: t.string(),
    responseStatus: t.u16(),
    responseBodyJson: t.string(),
    createdAtMs: t.i64(),
  }
);

// Private dashboard rows. Keep the browser behind the existing Access origin.
const dashboardRevision = table({ name: 'dashboard_revision' }, {
  singleton: t.u8().primaryKey(), version: t.u32(),
});
function dashboardTable(name: string) {
  return table({ name }, { id: t.string().primaryKey(), payload: t.string() });
}
const spacetimedb = schema({
  dashboardRevision,
  dashboardOwner: dashboardTable('dashboard_owner'),
  dashboardAssignment: dashboardTable('dashboard_assignment'),
  dashboardReview: dashboardTable('dashboard_review'),
  dashboardSession: dashboardTable('dashboard_session'),
  dashboardAudit: table({ name: 'dashboard_audit' }, {
    seq: t.u64().primaryKey().autoInc(), at: t.i64(), event: t.string(),
  }),
  ownerMeta,
  seqCounter,
  actor,
  identityBinding,
  readerGrant,
  workOrder,
  workCheckpoint,
  submission,
  review,
  reviewMessage,
  auditEvent,
  idempotencyRecord,
});

export type AppSchema = InferSchema<typeof spacetimedb>;
export default spacetimedb;
