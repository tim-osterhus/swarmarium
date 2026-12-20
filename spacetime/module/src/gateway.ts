import { Range, type Infer, type TransactionCtx } from 'spacetimedb/server';
import { Identity } from 'spacetimedb';
import type { AppSchema, reviewMessage, WorkCheckpointRow } from './schema';
import { sha256Hex } from './crypto';
import {
  AUDIT_EVENT_TYPE,
  GatewayRejection,
  MUTATION_ACTION,
  STREAM_KEY_GLOBAL,
  codePointLength,
  hasLoneSurrogate,
  parseArgsObject,
  pyStrip,
  validateActorId,
  validateBool,
  validateControlBigInt,
  validateIdempotencyKey,
  validateIdentityHex,
  validateLeaseSeconds,
  validateNonEmptyStr,
  validateOpaqueJsonObjectStr,
  validateOptionalStr,
  validatePermissions,
  validateSha256,
  validateSinglePermission,
  validateStatusFilter,
  validateStrictInt,
  validateVerdict,
} from './validators';

export type TxCtx = TransactionCtx<AppSchema>;

export interface GatewayRawResponse {
  status: number;
  bodyJson: string;
  replayed: boolean;
}

type ActorRow = {
  actorId: string;
  displayName: string;
  tokenHash: string;
  permissionsJson: string;
  active: boolean;
  createdAtMs: bigint;
  updatedAtMs: bigint;
};

type WorkOrderRow = {
  workOrderId: string;
  title: string;
  description: string;
  payloadJson: string;
  status: string;
  version: number;
  fenceToken: number;
  createdBy: string;
  activeHolderId: string | undefined;
  claimedAtMs: bigint | undefined;
  leaseExpiresAtMs: bigint | undefined;
  latestSubmissionRev: number;
  createdAtMs: bigint;
  updatedAtMs: bigint;
};

type SubmissionRow = {
  submissionId: string;
  workOrderId: string;
  revision: number;
  submitterActorId: string;
  fenceToken: number;
  artifactRef: string;
  artifactSha256: string;
  testEvidenceJson: string;
  createdAtMs: bigint;
};

type ReviewRow = {
  reviewId: string;
  workOrderId: string;
  submissionRevision: number;
  artifactSha256: string;
  reviewerActorId: string;
  verdict: string;
  notes: string;
  createdAtMs: bigint;
};

type ReviewMessageRow = Infer<typeof reviewMessage.rowType>;

type AuditEventRow = {
  seq: bigint;
  streamKey: number;
  eventType: string;
  workOrderId: string;
  actorId: string;
  version: number;
  fenceToken: number;
  payloadJson: string;
  createdAtMs: bigint;
};

type IdentityBindingRow = {
  identity: Identity;
  actorId: string;
  createdAtMs: bigint;
  updatedAtMs: bigint;
};

const SHA256_LOWER_RE = /^[0-9a-f]{64}$/;
const U64_MAX = (1n << 64n) - 1n;
const MAX_CHECKPOINT_MANIFEST_BYTES = 768 * 1024;

function okJson(status: number, body: unknown, replayed = false): GatewayRawResponse {
  return { status, bodyJson: JSON.stringify(body), replayed };
}

function parseActorPermissions(permissionsJson: string): string[] {
  const raw = JSON.parse(permissionsJson) as unknown;
  if (!Array.isArray(raw)) {
    return [];
  }
  return raw.map((item) => String(item)).sort();
}

function serializeActor(row: ActorRow): Record<string, unknown> {
  return {
    actor_id: row.actorId,
    display_name: row.displayName,
    permissions: parseActorPermissions(row.permissionsJson),
    active: row.active,
    token_hash: row.tokenHash,
    created_at_ms: Number(row.createdAtMs),
    updated_at_ms: Number(row.updatedAtMs),
  };
}

function serializeWorkOrder(row: WorkOrderRow): Record<string, unknown> {
  return {
    work_order_id: row.workOrderId,
    title: row.title,
    description: row.description,
    payload_json: row.payloadJson,
    status: row.status,
    version: row.version,
    fence_token: row.fenceToken,
    created_by: row.createdBy,
    active_holder_id: row.activeHolderId ?? null,
    claimed_at_ms: row.claimedAtMs !== undefined ? Number(row.claimedAtMs) : null,
    lease_expires_at_ms: row.leaseExpiresAtMs !== undefined ? Number(row.leaseExpiresAtMs) : null,
    latest_submission_rev: row.latestSubmissionRev,
    created_at_ms: Number(row.createdAtMs),
    updated_at_ms: Number(row.updatedAtMs),
  };
}

function serializeCheckpoint(row: WorkCheckpointRow): Record<string, unknown> {
  return {
    work_order_id: row.workOrderId,
    version: row.version,
    fence_token: row.fenceToken,
    author_actor_id: row.authorActorId,
    successor_actor_id: row.successorActorId ?? null,
    reviewer_actor_id: row.reviewerActorId ?? null,
    manifest_sha256: row.manifestSha256,
    created_at_ms: Number(row.createdAtMs),
  };
}

function buildLeaseInfo(row: WorkOrderRow, nowMsBig: bigint): Record<string, unknown> | null {
  if (
    row.status !== 'CLAIMED' ||
    row.activeHolderId === undefined ||
    row.claimedAtMs === undefined ||
    row.leaseExpiresAtMs === undefined
  ) {
    return null;
  }
  const isActive = nowMsBig < row.leaseExpiresAtMs;
  return {
    holder_id: row.activeHolderId,
    fence_token: row.fenceToken,
    claimed_at_ms: Number(row.claimedAtMs),
    lease_expires_at_ms: Number(row.leaseExpiresAtMs),
    status: isActive ? 'ACTIVE' : 'EXPIRED',
    is_active: isActive,
    is_expired: !isActive,
  };
}

function serializeSubmission(row: SubmissionRow): Record<string, unknown> {
  return {
    submission_id: row.submissionId,
    work_order_id: row.workOrderId,
    revision: row.revision,
    submitter_actor_id: row.submitterActorId,
    fence_token: row.fenceToken,
    artifact_ref: row.artifactRef,
    artifact_sha256: row.artifactSha256,
    test_evidence_json: row.testEvidenceJson,
    created_at_ms: Number(row.createdAtMs),
  };
}

function serializeReview(row: ReviewRow): Record<string, unknown> {
  return {
    review_id: row.reviewId,
    work_order_id: row.workOrderId,
    submission_revision: row.submissionRevision,
    artifact_sha256: row.artifactSha256,
    reviewer_actor_id: row.reviewerActorId,
    verdict: row.verdict,
    notes: row.notes,
    created_at_ms: Number(row.createdAtMs),
  };
}

function serializeAuditEvent(row: AuditEventRow): Record<string, unknown> {
  return {
    seq: Number(row.seq),
    event_type: row.eventType,
    work_order_id: row.workOrderId,
    actor_id: row.actorId,
    version: row.version,
    fence_token: row.fenceToken,
    payload: JSON.parse(row.payloadJson) as Record<string, unknown>,
    created_at_ms: Number(row.createdAtMs),
  };
}

function actorHasReadGrant(row: ActorRow): boolean {
  if (!row.active) {
    return false;
  }
  return parseActorPermissions(row.permissionsJson).includes('work:read');
}

function syncReaderGrantForIdentity(
  tx: TxCtx,
  identity: Identity,
  actorRow: ActorRow | null
): boolean {
  const shouldGrant = actorRow !== null && actorHasReadGrant(actorRow);
  const existing = tx.db.readerGrant.identity.find(identity);
  if (shouldGrant && actorRow !== null) {
    if (!existing) {
      tx.db.readerGrant.insert({
        identity,
        actorId: actorRow.actorId,
        streamKey: STREAM_KEY_GLOBAL,
      });
    } else if (
      existing.actorId !== actorRow.actorId ||
      existing.streamKey !== STREAM_KEY_GLOBAL
    ) {
      tx.db.readerGrant.identity.update({
        identity,
        actorId: actorRow.actorId,
        streamKey: STREAM_KEY_GLOBAL,
      });
    }
    return true;
  }
  if (existing) {
    tx.db.readerGrant.identity.delete(identity);
  }
  return false;
}

function syncReaderGrantsForActor(tx: TxCtx, actorRow: ActorRow): void {
  const bindings = [...tx.db.identityBinding.actorId.filter(actorRow.actorId)];
  for (const binding of bindings) {
    syncReaderGrantForIdentity(tx, binding.identity, actorRow);
  }
}

function serializeBinding(tx: TxCtx, row: IdentityBindingRow): Record<string, unknown> {
  const hasGrant = tx.db.readerGrant.identity.find(row.identity) !== null;
  return {
    identity: row.identity.toHexString(),
    actor_id: row.actorId,
    has_read_grant: hasGrant,
    created_at_ms: Number(row.createdAtMs),
    updated_at_ms: Number(row.updatedAtMs),
  };
}

function enforceOwner(tx: TxCtx): void {
  const meta = tx.db.ownerMeta.singleton.find(1);
  if (!meta || !meta.ownerIdentity.isEqual(tx.sender)) {
    throw new GatewayRejection(
      403,
      'FORBIDDEN',
      'Gateway access is restricted to the enrolled database owner'
    );
  }
}

function authenticateActor(
  tx: TxCtx,
  tokenHash: string
): { row: ActorRow; permissions: string[] } {
  if (typeof tokenHash !== 'string' || !SHA256_LOWER_RE.test(tokenHash)) {
    throw new GatewayRejection(401, 'UNAUTHORIZED', 'Missing or invalid bearer token');
  }
  const row = tx.db.actor.tokenHash.find(tokenHash);
  if (!row) {
    throw new GatewayRejection(401, 'UNAUTHORIZED', 'Invalid bearer token');
  }
  if (!row.active) {
    throw new GatewayRejection(401, 'ACTOR_INACTIVE', `Actor '${row.actorId}' is inactive`);
  }
  return { row, permissions: parseActorPermissions(row.permissionsJson) };
}

function requirePermission(actorRow: ActorRow, permissions: string[], permission: string): void {
  if (!permissions.includes(permission)) {
    throw new GatewayRejection(
      403,
      'PERMISSION_DENIED',
      `Actor '${actorRow.actorId}' lacks required permission '${permission}'`
    );
  }
}

function makeIdempotencyCompositeKey(
  actorId: string,
  action: string,
  idempotencyKey: string
): string {
  return JSON.stringify([actorId, action, idempotencyKey]);
}

function lookupIdempotency(
  tx: TxCtx,
  actorId: string,
  action: string,
  idempotencyKey: string,
  requestHash: string
): GatewayRawResponse | null {
  const compositeKey = makeIdempotencyCompositeKey(actorId, action, idempotencyKey);
  const record = tx.db.idempotencyRecord.compositeKey.find(compositeKey);
  if (!record) {
    return null;
  }
  if (record.requestHash !== requestHash) {
    throw new GatewayRejection(
      409,
      'IDEMPOTENCY_KEY_MISMATCH',
      `Idempotency-Key '${idempotencyKey}' was already used with a different request payload or target`
    );
  }
  return {
    status: record.responseStatus,
    bodyJson: record.responseBodyJson,
    replayed: true,
  };
}

function insertIdempotency(
  tx: TxCtx,
  params: {
    actorId: string;
    action: string;
    idempotencyKey: string;
    requestHash: string;
    responseStatus: number;
    responseBodyJson: string;
    createdAtMs: bigint;
  }
): void {
  tx.db.idempotencyRecord.insert({
    compositeKey: makeIdempotencyCompositeKey(
      params.actorId,
      params.action,
      params.idempotencyKey
    ),
    actorId: params.actorId,
    action: params.action,
    idempotencyKey: params.idempotencyKey,
    requestHash: params.requestHash,
    responseStatus: params.responseStatus,
    responseBodyJson: params.responseBodyJson,
    createdAtMs: params.createdAtMs,
  });
}

function allocateNextSeq(tx: TxCtx): bigint {
  const existing = tx.db.seqCounter.singleton.find(1);
  if (!existing) {
    tx.db.seqCounter.insert({ singleton: 1, nextSeq: 2n });
    return 1n;
  }
  const seq = existing.nextSeq;
  tx.db.seqCounter.singleton.update({ singleton: 1, nextSeq: seq + 1n });
  return seq;
}

function nextUniqueEntityId(tx: TxCtx, prefix: string, seq: bigint): string {
  const randHex = tx.newUuidV4().toString().replace(/-/g, '');
  const entropy = `${prefix}:${seq.toString()}:${tx.timestamp.microsSinceUnixEpoch.toString()}:${randHex}`;
  return `${prefix}-${sha256Hex(entropy).slice(0, 32)}`;
}

function insertAuditEvent(
  tx: TxCtx,
  params: {
    seq: bigint;
    eventType: string;
    workOrderId: string;
    actorId: string;
    version: number;
    fenceToken: number;
    payload: Record<string, unknown>;
    createdAtMs: bigint;
  }
): void {
  tx.db.auditEvent.insert({
    seq: params.seq,
    streamKey: STREAM_KEY_GLOBAL,
    eventType: params.eventType,
    workOrderId: params.workOrderId,
    actorId: params.actorId,
    version: params.version,
    fenceToken: params.fenceToken,
    payloadJson: JSON.stringify(params.payload),
    createdAtMs: params.createdAtMs,
  });
}

function loadWorkOrderOr404(tx: TxCtx, workOrderId: string): WorkOrderRow {
  const row = tx.db.workOrder.workOrderId.find(workOrderId);
  if (!row) {
    throw new GatewayRejection(
      404,
      'WORK_ORDER_NOT_FOUND',
      `Work order '${workOrderId}' was not found`
    );
  }
  return row;
}

function requireClaimedLease(
  tx: TxCtx,
  woId: string,
  expVer: bigint,
  fence: bigint,
  actorId: string,
  operation: 'submitted' | 'checkpointed'
): { wo: WorkOrderRow; nowMsBig: bigint } {
  const wo = loadWorkOrderOr404(tx, woId);
  if (wo.status !== 'CLAIMED') {
    throw new GatewayRejection(
      409,
      'INVALID_STATE',
      `Work order '${woId}' cannot be ${operation} in status '${wo.status}'`
    );
  }
  if (BigInt(wo.version) !== expVer) {
    throw new GatewayRejection(
      409,
      'VERSION_CONFLICT',
      `Expected version ${expVer.toString()}, but current version is ${wo.version}`
    );
  }
  if (BigInt(wo.fenceToken) !== fence) {
    throw new GatewayRejection(
      409,
      'FENCE_TOKEN_MISMATCH',
      `Expected fence_token ${wo.fenceToken}, got ${fence.toString()}`
    );
  }
  if (wo.activeHolderId !== actorId) {
    throw new GatewayRejection(
      403,
      'NOT_LEASE_HOLDER',
      `Actor '${actorId}' is not the active lease holder for work order '${woId}'`
    );
  }

  const nowMsBig = tx.timestamp.toMillis();
  if (wo.leaseExpiresAtMs === undefined || nowMsBig >= wo.leaseExpiresAtMs) {
    throw new GatewayRejection(409, 'LEASE_EXPIRED', `Lease on work order '${woId}' has expired`);
  }
  return { wo, nowMsBig };
}

function checkpointKey(workOrderId: string, version: number): string {
  return JSON.stringify([workOrderId, version]);
}

function asciiCompare(a: string, b: string): number {
  if (a < b) return -1;
  if (a > b) return 1;
  return 0;
}

// --- Operation Handlers ---

function handleHealthCheck(tx: TxCtx): GatewayRawResponse {
  return okJson(200, {
    status: 'ok',
    backend: 'spacetimedb',
    server_time_ms: Number(tx.timestamp.toMillis()),
  });
}

function handleAuthenticate(tx: TxCtx, tokenHash: string): GatewayRawResponse {
  const { row } = authenticateActor(tx, tokenHash);
  return okJson(200, { actor: serializeActor(row) });
}

function handleListWorkOrders(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:read');

  const statusFilter = validateStatusFilter(args.status);
  let availableFilter: boolean | null = null;
  if (args.available !== null && args.available !== undefined) {
    availableFilter = validateBool(args.available, 'available', 400, 'INVALID_QUERY_PARAM');
  }
  const limitRaw = args.limit === undefined ? 100 : args.limit;
  const limit = validateStrictInt(limitRaw, 'limit', {
    minValue: 1,
    maxValue: 500,
    status: 400,
    code: 'INVALID_QUERY_PARAM',
  });

  const nowMsBig = tx.timestamp.toMillis();
  const candidates =
    statusFilter !== null
      ? [...tx.db.workOrder.status.filter(statusFilter)]
      : [...tx.db.workOrder.iter()];

  const filtered = candidates.filter((wo) => {
    if (availableFilter === true) {
      return (
        wo.status === 'OPEN' ||
        wo.status === 'CHANGES_REQUESTED' ||
        (wo.status === 'CLAIMED' &&
          wo.leaseExpiresAtMs !== undefined &&
          wo.leaseExpiresAtMs <= nowMsBig)
      );
    }
    if (availableFilter === false) {
      return (
        wo.status === 'SUBMITTED' ||
        wo.status === 'APPROVED' ||
        (wo.status === 'CLAIMED' &&
          wo.leaseExpiresAtMs !== undefined &&
          wo.leaseExpiresAtMs > nowMsBig)
      );
    }
    return true;
  });

  filtered.sort((a, b) => {
    if (a.createdAtMs < b.createdAtMs) return -1;
    if (a.createdAtMs > b.createdAtMs) return 1;
    return asciiCompare(a.workOrderId, b.workOrderId);
  });

  const page = filtered.slice(0, limit).map(serializeWorkOrder);
  return okJson(200, {
    work_orders: page,
    server_time_ms: Number(nowMsBig),
  });
}

function handleGetWorkOrder(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:read');

  if (typeof args.work_order_id !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'work_order_id must be a string');
  }
  const workOrderId = args.work_order_id;
  const nowMsBig = tx.timestamp.toMillis();
  const wo = loadWorkOrderOr404(tx, workOrderId);

  const submissions = [...tx.db.submission.byWorkOrderRev.filter(workOrderId)].sort(
    (a, b) => a.revision - b.revision
  );
  const reviews = [...tx.db.review.byWorkOrderSubRev.filter(workOrderId)].sort(
    (a, b) => a.submissionRevision - b.submissionRevision
  );

  return okJson(200, {
    work_order: serializeWorkOrder(wo),
    lease: buildLeaseInfo(wo, nowMsBig),
    submissions: submissions.map(serializeSubmission),
    reviews: reviews.map(serializeReview),
    server_time_ms: Number(nowMsBig),
  });
}

function handleGetCheckpoint(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actor, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actor, permissions, 'work:read');
  const workOrderId = validateNonEmptyStr(args.work_order_id, 'work_order_id', 128);

  let checkpoint: WorkCheckpointRow | null = null;
  if (args.version == null) {
    for (const row of tx.db.workCheckpoint.workOrderId.filter(workOrderId)) {
      if (checkpoint === null || row.version > checkpoint.version) {
        checkpoint = row;
      }
    }
  } else {
    const version = validateStrictInt(args.version, 'version', {
      minValue: 1,
      status: 400,
      code: 'INVALID_QUERY_PARAM',
    });
    checkpoint = tx.db.workCheckpoint.compositeKey.find(checkpointKey(workOrderId, version));
  }
  if (checkpoint === null) {
    throw new GatewayRejection(404, 'CHECKPOINT_NOT_FOUND', 'Work checkpoint was not found');
  }

  const isAuthor = actor.actorId === checkpoint.authorActorId && permissions.includes('work:submit');
  const isSuccessor = actor.actorId === checkpoint.successorActorId &&
    permissions.includes('work:claim') && permissions.includes('work:submit');
  const isReviewer = actor.actorId === checkpoint.reviewerActorId && permissions.includes('work:review');
  if (!(isAuthor || isSuccessor || isReviewer)) {
    throw new GatewayRejection(403, 'CHECKPOINT_ACCESS_DENIED', 'Actor cannot access this work checkpoint');
  }
  return okJson(200, {
    checkpoint: serializeCheckpoint(checkpoint),
    manifest_json: checkpoint.manifestJson,
  });
}

function handleListAuditEvents(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:read');

  const afterSeqRaw = args.after_seq === undefined ? 0 : args.after_seq;
  const afterSeq = validateControlBigInt(afterSeqRaw, 'after_seq', {
    minValue: 0n,
    status: 400,
    code: 'INVALID_QUERY_PARAM',
  });
  const limitRaw = args.limit === undefined ? 500 : args.limit;
  const limit = validateStrictInt(limitRaw, 'limit', {
    minValue: 1,
    maxValue: 1000,
    status: 400,
    code: 'INVALID_QUERY_PARAM',
  });

  let workOrderId: string | null = null;
  if (args.work_order_id !== undefined && args.work_order_id !== null) {
    if (typeof args.work_order_id !== 'string') {
      throw new GatewayRejection(
        400,
        'INVALID_QUERY_PARAM',
        'work_order_id must be a string or null'
      );
    }
    workOrderId = args.work_order_id;
  }

  if (workOrderId !== null) {
    loadWorkOrderOr404(tx, workOrderId);
  }

  // Every stored audit_events.seq is u64 (<= U64_MAX), so any after_seq >= U64_MAX
  // has strictly no later events without passing an out-of-range u64 bound to BSATN.
  if (afterSeq >= U64_MAX) {
    return okJson(200, { events: [] });
  }

  const seqRange = new Range<bigint>(
    { tag: 'excluded', value: afterSeq },
    { tag: 'unbounded' }
  );

  let rows: AuditEventRow[];
  if (workOrderId !== null) {
    rows = [...tx.db.auditEvent.byWorkOrderSeq.filter([workOrderId, seqRange])];
  } else {
    rows = [...tx.db.auditEvent.byStreamSeq.filter([STREAM_KEY_GLOBAL, seqRange])];
  }

  rows = rows.filter((row) => row.seq > afterSeq);
  rows.sort((a, b) => (a.seq < b.seq ? -1 : a.seq > b.seq ? 1 : 0));
  const page = rows.slice(0, limit).map(serializeAuditEvent);
  return okJson(200, { events: page });
}

function reviewMessagePermission(kind: string, sent: boolean): string {
  if (kind === 'REVIEW_REQUEST') {
    return sent ? 'work:submit' : 'work:review';
  }
  return sent ? 'work:review' : 'work:submit';
}

function serializeReceipt(row: ReviewMessageRow): {
  message_id: number;
  observed_at_ms: number | null;
  acknowledged_at_ms: number | null;
} {
  return {
    message_id: Number(row.messageId),
    observed_at_ms: row.observedAtMs === undefined ? null : Number(row.observedAtMs),
    acknowledged_at_ms: row.acknowledgedAtMs === undefined ? null : Number(row.acknowledgedAtMs),
  };
}

function serializeReviewMessage(tx: TxCtx, row: ReviewMessageRow): Record<string, unknown> {
  const wo = loadWorkOrderOr404(tx, row.workOrderId);
  let status = 'COMPLETED';
  if (wo.latestSubmissionRev > row.submissionRevision) {
    status = 'SUPERSEDED';
  } else if (row.kind === 'REVIEW_REQUEST' && wo.status === 'SUBMITTED') {
    status = 'PENDING';
  }
  return {
    ...serializeReceipt(row),
    kind: row.kind,
    sender_actor_id: row.senderActorId,
    recipient_actor_id: row.recipientActorId,
    work_order_id: row.workOrderId,
    submission_revision: row.submissionRevision,
    artifact_ref: row.artifactRef,
    artifact_sha256: row.artifactSha256,
    context_ref: row.contextRef ?? null,
    verdict: row.verdict ?? null,
    created_at_ms: Number(row.createdAtMs),
    status,
  };
}

function handleListInbox(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:read');

  const queryValidation = { status: 400, code: 'INVALID_QUERY_PARAM' };
  const afterSeq = validateStrictInt(args.after_seq === undefined ? 0 : args.after_seq, 'after_seq', {
    ...queryValidation,
    minValue: 0,
    maxValue: Number.MAX_SAFE_INTEGER,
  });
  const limit = validateStrictInt(args.limit === undefined ? 100 : args.limit, 'limit', {
    ...queryValidation,
    minValue: 1,
    maxValue: 500,
  });
  const sent = args.sent === undefined
    ? false
    : validateBool(args.sent, 'sent', queryValidation.status, queryValidation.code);
  const cursor = BigInt(afterSeq);
  const seqRange = new Range<bigint>(
    { tag: 'excluded', value: cursor },
    { tag: 'unbounded' }
  );
  const index = sent ? tx.db.reviewMessage.bySenderSeq : tx.db.reviewMessage.byRecipientSeq;
  const rows = [...index.filter([actorRow.actorId, seqRange])]
    .filter((row) => row.messageId > cursor && permissions.includes(reviewMessagePermission(row.kind, sent)))
    .sort((a, b) => (a.messageId < b.messageId ? -1 : a.messageId > b.messageId ? 1 : 0))
    .slice(0, limit);
  return okJson(200, {
    messages: rows.map((row) => serializeReviewMessage(tx, row)),
    next_after_seq: rows.length ? Number(rows[rows.length - 1].messageId) : afterSeq,
  });
}

function handleRecordReceipt(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:read');

  const messageId = validateStrictInt(args.message_id, 'message_id', {
    status: 400,
    code: 'BAD_REQUEST',
    minValue: 1,
    maxValue: Number.MAX_SAFE_INTEGER,
  });
  const stage = args.stage;
  if (stage !== 'OBSERVED' && stage !== 'ACKNOWLEDGED') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'stage must be OBSERVED or ACKNOWLEDGED');
  }
  const row = tx.db.reviewMessage.messageId.find(BigInt(messageId));
  if (!row || row.recipientActorId !== actorRow.actorId) {
    throw new GatewayRejection(404, 'MESSAGE_NOT_FOUND', 'Review message was not found');
  }
  requirePermission(actorRow, permissions, reviewMessagePermission(row.kind, false));

  const observed = stage === 'OBSERVED';
  const existing = observed ? row.observedAtMs : row.acknowledgedAtMs;
  if (existing !== undefined) {
    return okJson(200, serializeReceipt(row), true);
  }
  const nowMs = tx.timestamp.toMillis();
  const updated = tx.db.reviewMessage.messageId.update({
    ...row,
    observedAtMs: row.observedAtMs ?? nowMs,
    acknowledgedAtMs: observed ? row.acknowledgedAtMs : nowMs,
  });
  return okJson(200, serializeReceipt(updated));
}

function handleCreateWorkOrder(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const action = MUTATION_ACTION.CREATE_WORK_ORDER;
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:create');

  const idemKey = validateIdempotencyKey(args.idempotency_key);
  const title = validateNonEmptyStr(args.title, 'title', 500);
  const description = validateOptionalStr(args.description, 'description', 10_000);
  const payloadJson = validateOpaqueJsonObjectStr(args.payload_json, 'payload', {
    allowNull: true,
    allowEmpty: true,
  });

  const requestHash = sha256Hex(JSON.stringify([action, title, description, payloadJson]));
  if (idemKey !== null) {
    const cached = lookupIdempotency(tx, actorRow.actorId, action, idemKey, requestHash);
    if (cached !== null) {
      return cached;
    }
  }

  const nowMsBig = tx.timestamp.toMillis();
  const seq = allocateNextSeq(tx);
  const workOrderId = nextUniqueEntityId(tx, 'wo', seq);

  const newOrder: WorkOrderRow = {
    workOrderId,
    title,
    description,
    payloadJson,
    status: 'OPEN',
    version: 1,
    fenceToken: 0,
    createdBy: actorRow.actorId,
    activeHolderId: undefined,
    claimedAtMs: undefined,
    leaseExpiresAtMs: undefined,
    latestSubmissionRev: 0,
    createdAtMs: nowMsBig,
    updatedAtMs: nowMsBig,
  };

  tx.db.workOrder.insert(newOrder);
  insertAuditEvent(tx, {
    seq,
    eventType: AUDIT_EVENT_TYPE.WORK_ORDER_CREATED,
    workOrderId,
    actorId: actorRow.actorId,
    version: 1,
    fenceToken: 0,
    payload: { title },
    createdAtMs: nowMsBig,
  });

  const bodyJson = JSON.stringify({ work_order: serializeWorkOrder(newOrder) });
  if (idemKey !== null) {
    insertIdempotency(tx, {
      actorId: actorRow.actorId,
      action,
      idempotencyKey: idemKey,
      requestHash,
      responseStatus: 201,
      responseBodyJson: bodyJson,
      createdAtMs: nowMsBig,
    });
  }
  return { status: 201, bodyJson, replayed: false };
}

function handleClaimWorkOrder(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const action = MUTATION_ACTION.CLAIM_WORK_ORDER;
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:claim');

  const idemKey = validateIdempotencyKey(args.idempotency_key);
  const woId = validateNonEmptyStr(args.work_order_id, 'work_order_id', 128);
  const expVer = validateControlBigInt(args.expected_version, 'expected_version', {
    minValue: 1n,
  });
  const leaseSecRaw = args.lease_seconds === undefined ? 300 : args.lease_seconds;
  const leaseSec = validateLeaseSeconds(leaseSecRaw);

  const requestHash = sha256Hex(
    JSON.stringify([action, woId, expVer.toString(), leaseSec])
  );
  if (idemKey !== null) {
    const cached = lookupIdempotency(tx, actorRow.actorId, action, idemKey, requestHash);
    if (cached !== null) {
      return cached;
    }
  }

  const wo = loadWorkOrderOr404(tx, woId);
  if (BigInt(wo.version) !== expVer) {
    throw new GatewayRejection(
      409,
      'VERSION_CONFLICT',
      `Expected version ${expVer.toString()}, but current version is ${wo.version}`
    );
  }

  const nowMsBig = tx.timestamp.toMillis();
  let takeover = false;
  let previousHolderId: string | null = null;
  let previousFenceToken: number | null = null;

  if (wo.status === 'OPEN' || wo.status === 'CHANGES_REQUESTED') {
    // Claimable directly.
  } else if (wo.status === 'CLAIMED') {
    if (wo.leaseExpiresAtMs !== undefined && nowMsBig >= wo.leaseExpiresAtMs) {
      takeover = true;
      previousHolderId = wo.activeHolderId ?? null;
      previousFenceToken = wo.fenceToken;
    } else {
      throw new GatewayRejection(
        409,
        'ACTIVE_LEASE_CONFLICT',
        `Work order '${woId}' currently has an active lease held by '${wo.activeHolderId ?? ''}'`
      );
    }
  } else {
    throw new GatewayRejection(
      409,
      'INVALID_STATE',
      `Work order '${woId}' cannot be claimed in status '${wo.status}'`
    );
  }

  const newVersion = wo.version + 1;
  const newFenceToken = wo.fenceToken + 1;
  const leaseExpiresAtMsBig = nowMsBig + BigInt(leaseSec) * 1000n;
  const seq = allocateNextSeq(tx);

  const updatedWo: WorkOrderRow = {
    ...wo,
    status: 'CLAIMED',
    version: newVersion,
    fenceToken: newFenceToken,
    activeHolderId: actorRow.actorId,
    claimedAtMs: nowMsBig,
    leaseExpiresAtMs: leaseExpiresAtMsBig,
    updatedAtMs: nowMsBig,
  };
  tx.db.workOrder.workOrderId.update(updatedWo);

  const auditPayload: Record<string, unknown> = {
    lease_seconds: leaseSec,
    lease_expires_at_ms: Number(leaseExpiresAtMsBig),
    takeover,
  };
  if (takeover) {
    auditPayload.previous_holder_id = previousHolderId;
    auditPayload.previous_fence_token = previousFenceToken;
  }

  insertAuditEvent(tx, {
    seq,
    eventType: AUDIT_EVENT_TYPE.WORK_ORDER_CLAIMED,
    workOrderId: woId,
    actorId: actorRow.actorId,
    version: newVersion,
    fenceToken: newFenceToken,
    payload: auditPayload,
    createdAtMs: nowMsBig,
  });

  const leaseInfo = {
    holder_id: actorRow.actorId,
    fence_token: newFenceToken,
    claimed_at_ms: Number(nowMsBig),
    lease_expires_at_ms: Number(leaseExpiresAtMsBig),
    status: 'ACTIVE',
    is_active: true,
    is_expired: false,
  };
  const bodyJson = JSON.stringify({
    work_order: serializeWorkOrder(updatedWo),
    lease: leaseInfo,
  });

  if (idemKey !== null) {
    insertIdempotency(tx, {
      actorId: actorRow.actorId,
      action,
      idempotencyKey: idemKey,
      requestHash,
      responseStatus: 200,
      responseBodyJson: bodyJson,
      createdAtMs: nowMsBig,
    });
  }
  return { status: 200, bodyJson, replayed: false };
}

function requireCheckpointRecipient(
  tx: TxCtx,
  actorId: string,
  recipientId: string | undefined,
  permissions: string[]
): void {
  if (recipientId === undefined) return;
  const recipient = tx.db.actor.actorId.find(recipientId);
  const granted = recipient?.active ? parseActorPermissions(recipient.permissionsJson) : [];
  if (actorId === recipientId || !permissions.every((permission) => granted.includes(permission))) {
    throw new GatewayRejection(403, 'INVALID_RECIPIENT', 'Checkpoint recipient lacks the required active grant');
  }
}

function handlePublishCheckpoint(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const action = 'publish_checkpoint';
  const { row: actor, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actor, permissions, 'work:submit');
  requirePermission(actor, permissions, 'work:read');

  const idemKey = validateIdempotencyKey(args.idempotency_key);
  if (idemKey === null) {
    throw new GatewayRejection(400, 'IDEMPOTENCY_KEY_REQUIRED', 'Idempotency-Key is required');
  }
  const woId = validateNonEmptyStr(args.work_order_id, 'work_order_id', 128);
  const expVer = validateControlBigInt(args.expected_version, 'expected_version', { minValue: 1n });
  const fence = validateControlBigInt(args.fence_token, 'fence_token', { minValue: 1n });

  // The authority adapter validates and canonicalizes the manifest before calling the owner gateway.
  // Keep that JSON opaque so the digest and returned bytes match the adapter's input.
  const manifestArg = args.manifest_json;
  if (typeof manifestArg === 'string' && (manifestArg.length > MAX_CHECKPOINT_MANIFEST_BYTES ||
    new TextEncoder().encode(manifestArg).byteLength > MAX_CHECKPOINT_MANIFEST_BYTES)) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', 'Checkpoint manifest exceeds 768 KiB');
  }
  const manifestJson = validateOpaqueJsonObjectStr(manifestArg, 'manifest', {
    allowNull: false,
    allowEmpty: false,
  });
  const successor = args.successor_actor_id == null ? undefined :
    validateActorId(args.successor_actor_id, 'successor_actor_id', 403, 'INVALID_RECIPIENT');
  const reviewer = args.reviewer_actor_id == null ? undefined :
    validateActorId(args.reviewer_actor_id, 'reviewer_actor_id', 403, 'INVALID_RECIPIENT');
  const manifestSha256 = sha256Hex(manifestJson);
  const requestHash = sha256Hex(JSON.stringify([
    action, woId, expVer.toString(), fence.toString(), manifestSha256, successor, reviewer,
  ]));
  const cached = lookupIdempotency(tx, actor.actorId, action, idemKey, requestHash);
  if (cached !== null) return cached;

  if (successor !== undefined && successor === reviewer) {
    throw new GatewayRejection(403, 'INVALID_RECIPIENT', 'Checkpoint successor and reviewer must be distinct');
  }
  requireCheckpointRecipient(tx, actor.actorId, successor, ['work:read', 'work:claim', 'work:submit']);
  requireCheckpointRecipient(tx, actor.actorId, reviewer, ['work:read', 'work:review']);

  const { wo, nowMsBig } = requireClaimedLease(tx, woId, expVer, fence, actor.actorId, 'checkpointed');
  const version = wo.version + 1;
  const checkpoint = tx.db.workCheckpoint.insert({
    compositeKey: checkpointKey(woId, version),
    workOrderId: woId,
    version,
    fenceToken: wo.fenceToken,
    authorActorId: actor.actorId,
    successorActorId: successor,
    reviewerActorId: reviewer,
    manifestSha256,
    manifestJson,
    createdAtMs: nowMsBig,
  });
  tx.db.workOrder.workOrderId.update({ ...wo, version, updatedAtMs: nowMsBig });
  insertAuditEvent(tx, {
    seq: allocateNextSeq(tx),
    eventType: 'WORK_CHECKPOINT_PUBLISHED',
    workOrderId: woId,
    actorId: actor.actorId,
    version,
    fenceToken: wo.fenceToken,
    payload: { manifest_sha256: manifestSha256 },
    createdAtMs: nowMsBig,
  });

  const response = okJson(201, { checkpoint: serializeCheckpoint(checkpoint) });
  insertIdempotency(tx, {
    actorId: actor.actorId,
    action,
    idempotencyKey: idemKey,
    requestHash,
    responseStatus: response.status,
    responseBodyJson: response.bodyJson,
    createdAtMs: nowMsBig,
  });
  return response;
}

function handleSubmitWorkOrder(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>,
  addressed = false
): GatewayRawResponse {
  const action = MUTATION_ACTION.SUBMIT_WORK_ORDER;
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:submit');
  if (addressed) {
    requirePermission(actorRow, permissions, 'work:read');
  }

  const idemKey = validateIdempotencyKey(args.idempotency_key);
  const woId = validateNonEmptyStr(args.work_order_id, 'work_order_id', 128);
  const expVer = validateControlBigInt(args.expected_version, 'expected_version', {
    minValue: 1n,
  });
  const fence = validateControlBigInt(args.fence_token, 'fence_token', { minValue: 1n });
  const artRef = validateNonEmptyStr(args.artifact_ref, 'artifact_ref', 2048);
  const artSha = validateSha256(args.artifact_sha256, 'artifact_sha256');
  const testEvidenceJson = validateOpaqueJsonObjectStr(args.test_evidence_json, 'test_evidence', {
    allowNull: false,
    allowEmpty: false,
  });

  const reviewer = addressed
    ? validateActorId(args.reviewer_actor_id, 'reviewer_actor_id', 400, 'BAD_REQUEST')
    : undefined;
  const contextRef = args.context_ref ?? undefined;
  if (!addressed && args.reviewer_actor_id != null) {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'Addressed submissions require submit_for_review');
  }
  if (contextRef !== undefined) {
    if (reviewer === undefined) {
      throw new GatewayRejection(400, 'BAD_REQUEST', 'context_ref requires reviewer_actor_id');
    }
    if (
      typeof contextRef !== 'string' || pyStrip(contextRef).length === 0 ||
      codePointLength(contextRef) > 2048 || hasLoneSurrogate(contextRef)
    ) {
      throw new GatewayRejection(400, 'BAD_REQUEST', 'context_ref must be a non-empty UTF-8 string of at most 2048 characters');
    }
  }

  const requestFields = [action, woId, expVer.toString(), fence.toString(), artRef, artSha, testEvidenceJson];
  if (reviewer !== undefined) {
    requestFields.push(reviewer);
  }
  if (contextRef !== undefined) {
    requestFields.push(contextRef);
  }
  const requestHash = sha256Hex(JSON.stringify(requestFields));
  if (idemKey !== null) {
    const cached = lookupIdempotency(tx, actorRow.actorId, action, idemKey, requestHash);
    if (cached !== null) {
      return cached;
    }
  }

  if (reviewer !== undefined) {
    const recipient = tx.db.actor.actorId.find(reviewer);
    const recipientPermissions = recipient?.active ? parseActorPermissions(recipient.permissionsJson) : [];
    if (
      reviewer === actorRow.actorId ||
      !recipientPermissions.includes('work:read') || !recipientPermissions.includes('work:review')
    ) {
      throw new GatewayRejection(403, 'INVALID_RECIPIENT', 'Reviewer must be another active actor with work:read and work:review');
    }
  }

  const { wo, nowMsBig } = requireClaimedLease(tx, woId, expVer, fence, actorRow.actorId, 'submitted');

  const seq = allocateNextSeq(tx);
  const submissionId = nextUniqueEntityId(tx, 'sub', seq);
  const newRev = wo.latestSubmissionRev + 1;
  const newVersion = wo.version + 1;

  const newSub: SubmissionRow = {
    submissionId,
    workOrderId: woId,
    revision: newRev,
    submitterActorId: actorRow.actorId,
    fenceToken: wo.fenceToken,
    artifactRef: artRef,
    artifactSha256: artSha,
    testEvidenceJson,
    createdAtMs: nowMsBig,
  };
  tx.db.submission.insert(newSub);

  const updatedWo: WorkOrderRow = {
    ...wo,
    status: 'SUBMITTED',
    version: newVersion,
    activeHolderId: undefined,
    claimedAtMs: undefined,
    leaseExpiresAtMs: undefined,
    latestSubmissionRev: newRev,
    updatedAtMs: nowMsBig,
  };
  tx.db.workOrder.workOrderId.update(updatedWo);

  insertAuditEvent(tx, {
    seq,
    eventType: AUDIT_EVENT_TYPE.WORK_ORDER_SUBMITTED,
    workOrderId: woId,
    actorId: actorRow.actorId,
    version: newVersion,
    fenceToken: wo.fenceToken,
    payload: {
      submission_id: submissionId,
      revision: newRev,
      artifact_ref: artRef,
      artifact_sha256: artSha,
    },
    createdAtMs: nowMsBig,
  });

  if (reviewer !== undefined) {
    tx.db.reviewMessage.insert({
      messageId: seq,
      kind: 'REVIEW_REQUEST',
      senderActorId: actorRow.actorId,
      recipientActorId: reviewer,
      workOrderId: woId,
      submissionRevision: newRev,
      artifactRef: artRef,
      artifactSha256: artSha,
      contextRef,
      verdict: undefined,
      createdAtMs: nowMsBig,
      observedAtMs: undefined,
      acknowledgedAtMs: undefined,
    });
  }

  const bodyJson = JSON.stringify({
    work_order: serializeWorkOrder(updatedWo),
    submission: serializeSubmission(newSub),
  });

  if (idemKey !== null) {
    insertIdempotency(tx, {
      actorId: actorRow.actorId,
      action,
      idempotencyKey: idemKey,
      requestHash,
      responseStatus: 201,
      responseBodyJson: bodyJson,
      createdAtMs: nowMsBig,
    });
  }
  return { status: 201, bodyJson, replayed: false };
}

function handleReviewWorkOrder(
  tx: TxCtx,
  tokenHash: string,
  args: Record<string, unknown>
): GatewayRawResponse {
  const action = MUTATION_ACTION.REVIEW_WORK_ORDER;
  // Fresh actor auth + live permission check ALWAYS runs before idempotency replay.
  const { row: actorRow, permissions } = authenticateActor(tx, tokenHash);
  requirePermission(actorRow, permissions, 'work:review');

  const idemKey = validateIdempotencyKey(args.idempotency_key);
  const woId = validateNonEmptyStr(args.work_order_id, 'work_order_id', 128);
  const expVer = validateControlBigInt(args.expected_version, 'expected_version', {
    minValue: 1n,
  });
  const subRev = validateControlBigInt(args.submission_revision, 'submission_revision', {
    minValue: 1n,
  });
  const artSha = validateSha256(args.artifact_sha256, 'artifact_sha256');
  const verdict = validateVerdict(args.verdict);
  const notes = validateOptionalStr(args.notes, 'notes', 10_000);

  const requestHash = sha256Hex(
    JSON.stringify([action, woId, expVer.toString(), subRev.toString(), artSha, verdict, notes])
  );
  if (idemKey !== null) {
    const cached = lookupIdempotency(tx, actorRow.actorId, action, idemKey, requestHash);
    if (cached !== null) {
      return cached;
    }
  }

  const wo = loadWorkOrderOr404(tx, woId);
  if (wo.status !== 'SUBMITTED') {
    throw new GatewayRejection(
      409,
      'INVALID_STATE',
      `Work order '${woId}' cannot be reviewed in status '${wo.status}'`
    );
  }

  const latestSubs = [...tx.db.submission.byWorkOrderRev.filter([woId, wo.latestSubmissionRev])];
  if (latestSubs.length === 0) {
    throw new GatewayRejection(
      409,
      'INVALID_STATE',
      `Latest submission revision ${wo.latestSubmissionRev} not found for '${woId}'`
    );
  }
  const latestSub = latestSubs[0];

  if (latestSub.submitterActorId === actorRow.actorId) {
    throw new GatewayRejection(
      403,
      'SELF_REVIEW_FORBIDDEN',
      `Actor '${actorRow.actorId}' cannot review their own submission`
    );
  }
  if (BigInt(wo.version) !== expVer) {
    throw new GatewayRejection(
      409,
      'VERSION_CONFLICT',
      `Expected version ${expVer.toString()}, but current version is ${wo.version}`
    );
  }
  if (BigInt(wo.latestSubmissionRev) !== subRev) {
    throw new GatewayRejection(
      409,
      'SUBMISSION_REVISION_MISMATCH',
      `Expected submission_revision ${wo.latestSubmissionRev}, got ${subRev.toString()}`
    );
  }
  if (artSha !== latestSub.artifactSha256) {
    throw new GatewayRejection(
      409,
      'ARTIFACT_SHA256_MISMATCH',
      'Review artifact_sha256 does not match submitted artifact_sha256'
    );
  }

  const nowMsBig = tx.timestamp.toMillis();
  const seq = allocateNextSeq(tx);
  const reviewId = nextUniqueEntityId(tx, 'rev', seq);
  const newStatus = verdict === 'APPROVE' ? 'APPROVED' : 'CHANGES_REQUESTED';
  const newVersion = wo.version + 1;
  const matchedSubRev = wo.latestSubmissionRev;

  const newReview: ReviewRow = {
    reviewId,
    workOrderId: woId,
    submissionRevision: matchedSubRev,
    artifactSha256: artSha,
    reviewerActorId: actorRow.actorId,
    verdict,
    notes,
    createdAtMs: nowMsBig,
  };
  tx.db.review.insert(newReview);

  const updatedWo: WorkOrderRow = {
    ...wo,
    status: newStatus,
    version: newVersion,
    updatedAtMs: nowMsBig,
  };
  tx.db.workOrder.workOrderId.update(updatedWo);

  insertAuditEvent(tx, {
    seq,
    eventType: AUDIT_EVENT_TYPE.WORK_ORDER_REVIEWED,
    workOrderId: woId,
    actorId: actorRow.actorId,
    version: newVersion,
    fenceToken: wo.fenceToken,
    payload: {
      review_id: reviewId,
      submission_revision: matchedSubRev,
      artifact_sha256: artSha,
      verdict,
    },
    createdAtMs: nowMsBig,
  });

  const [request] = tx.db.reviewMessage.bySubmissionKind.filter([woId, matchedSubRev, 'REVIEW_REQUEST']);
  if (request) {
    tx.db.reviewMessage.insert({
      messageId: seq,
      kind: 'REVIEW_COMPLETED',
      senderActorId: actorRow.actorId,
      recipientActorId: request.senderActorId,
      workOrderId: woId,
      submissionRevision: matchedSubRev,
      artifactRef: latestSub.artifactRef,
      artifactSha256: artSha,
      contextRef: undefined,
      verdict,
      createdAtMs: nowMsBig,
      observedAtMs: undefined,
      acknowledgedAtMs: undefined,
    });
  }

  const bodyJson = JSON.stringify({
    work_order: serializeWorkOrder(updatedWo),
    review: serializeReview(newReview),
  });

  if (idemKey !== null) {
    insertIdempotency(tx, {
      actorId: actorRow.actorId,
      action,
      idempotencyKey: idemKey,
      requestHash,
      responseStatus: 201,
      responseBodyJson: bodyJson,
      createdAtMs: nowMsBig,
    });
  }
  return { status: 201, bodyJson, replayed: false };
}

// --- Owner-Gated Admin / Fixture Handlers ---

function handleAdminSeedActors(tx: TxCtx, args: Record<string, unknown>): GatewayRawResponse {
  if (!Array.isArray(args.actors)) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', 'actors must be an array');
  }
  const overwrite =
    args.overwrite === undefined ? false : validateBool(args.overwrite, 'overwrite');

  type ParsedSpec = {
    actorId: string;
    displayName: string;
    tokenHash: string;
    permissions: string[];
    active: boolean;
  };
  const specs: ParsedSpec[] = [];
  const seenIds = new Set<string>();
  const seenHashes = new Set<string>();

  for (const item of args.actors) {
    if (typeof item !== 'object' || item === null || Array.isArray(item)) {
      throw new GatewayRejection(422, 'VALIDATION_ERROR', 'Each actor entry must be an object');
    }
    const obj = item as Record<string, unknown>;
    const actorId = validateActorId(obj.actor_id);
    const displayName = validateNonEmptyStr(obj.display_name, 'display_name', 256);
    const tokenHash = validateSha256(obj.token_hash, 'token_hash');
    const permissions = validatePermissions(obj.permissions);
    const active = obj.active === undefined ? true : validateBool(obj.active, 'active');

    if (seenIds.has(actorId)) {
      throw new GatewayRejection(422, 'VALIDATION_ERROR', `Duplicate actor_id in seed batch: ${actorId}`);
    }
    if (seenHashes.has(tokenHash)) {
      throw new GatewayRejection(409, 'TOKEN_CONFLICT', 'Bearer token is already assigned to another actor');
    }
    seenIds.add(actorId);
    seenHashes.add(tokenHash);
    specs.push({ actorId, displayName, tokenHash, permissions, active });
  }

  // Validate token conflicts against existing DB rows before any write.
  for (const spec of specs) {
    const existingById = tx.db.actor.actorId.find(spec.actorId);
    if (existingById && !overwrite) {
      continue;
    }
    const existingByHash = tx.db.actor.tokenHash.find(spec.tokenHash);
    if (existingByHash && existingByHash.actorId !== spec.actorId) {
      throw new GatewayRejection(
        409,
        'TOKEN_CONFLICT',
        'Bearer token is already assigned to another actor'
      );
    }
  }

  const nowMsBig = tx.timestamp.toMillis();
  const outActors: Record<string, unknown>[] = [];
  for (const spec of specs) {
    const existingById = tx.db.actor.actorId.find(spec.actorId);
    if (existingById && !overwrite) {
      outActors.push(serializeActor(existingById));
      continue;
    }
    const nextRow: ActorRow = {
      actorId: spec.actorId,
      displayName: spec.displayName,
      tokenHash: spec.tokenHash,
      permissionsJson: JSON.stringify(spec.permissions),
      active: spec.active,
      createdAtMs: existingById ? existingById.createdAtMs : nowMsBig,
      updatedAtMs: nowMsBig,
    };
    if (existingById) {
      tx.db.actor.actorId.update(nextRow);
    } else {
      tx.db.actor.insert(nextRow);
    }
    syncReaderGrantsForActor(tx, nextRow);
    outActors.push(serializeActor(nextRow));
  }

  return okJson(200, { actors: outActors });
}

function handleAdminUpsertActor(tx: TxCtx, args: Record<string, unknown>): GatewayRawResponse {
  const actorId = validateActorId(args.actor_id);
  const displayName = validateNonEmptyStr(args.display_name, 'display_name', 256);
  const tokenHash = validateSha256(args.token_hash, 'token_hash');
  const permissions = validatePermissions(args.permissions);
  const active = args.active === undefined ? true : validateBool(args.active, 'active');

  const existingByHash = tx.db.actor.tokenHash.find(tokenHash);
  if (existingByHash && existingByHash.actorId !== actorId) {
    throw new GatewayRejection(
      409,
      'TOKEN_CONFLICT',
      'Bearer token is already assigned to another actor'
    );
  }

  const nowMsBig = tx.timestamp.toMillis();
  const existing = tx.db.actor.actorId.find(actorId);
  const nextRow: ActorRow = {
    actorId,
    displayName,
    tokenHash,
    permissionsJson: JSON.stringify(permissions),
    active,
    createdAtMs: existing ? existing.createdAtMs : nowMsBig,
    updatedAtMs: nowMsBig,
  };
  if (existing) {
    tx.db.actor.actorId.update(nextRow);
  } else {
    tx.db.actor.insert(nextRow);
  }
  syncReaderGrantsForActor(tx, nextRow);
  return okJson(200, { actor: serializeActor(nextRow) });
}

function handleAdminGetActor(tx: TxCtx, args: Record<string, unknown>): GatewayRawResponse {
  if (typeof args.actor_id !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'actor_id must be a string');
  }
  const row = tx.db.actor.actorId.find(args.actor_id);
  if (!row) {
    throw new GatewayRejection(404, 'ACTOR_NOT_FOUND', `Actor '${args.actor_id}' was not found`);
  }
  return okJson(200, { actor: serializeActor(row) });
}

function handleAdminListActors(tx: TxCtx): GatewayRawResponse {
  const rows = [...tx.db.actor.iter()].sort((a, b) => asciiCompare(a.actorId, b.actorId));
  return okJson(200, { actors: rows.map(serializeActor) });
}

function handleAdminSetActorPermissions(
  tx: TxCtx,
  args: Record<string, unknown>
): GatewayRawResponse {
  if (typeof args.actor_id !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'actor_id must be a string');
  }
  const permissions = validatePermissions(args.permissions);
  const existing = tx.db.actor.actorId.find(args.actor_id);
  if (!existing) {
    throw new GatewayRejection(404, 'ACTOR_NOT_FOUND', `Actor '${args.actor_id}' was not found`);
  }
  const updated: ActorRow = {
    ...existing,
    permissionsJson: JSON.stringify(permissions),
    updatedAtMs: tx.timestamp.toMillis(),
  };
  tx.db.actor.actorId.update(updated);
  syncReaderGrantsForActor(tx, updated);
  return okJson(200, { actor: serializeActor(updated) });
}

function handleAdminRevokeActorPermission(
  tx: TxCtx,
  args: Record<string, unknown>
): GatewayRawResponse {
  if (typeof args.actor_id !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'actor_id must be a string');
  }
  const permission = validateSinglePermission(args.permission);
  const existing = tx.db.actor.actorId.find(args.actor_id);
  if (!existing) {
    throw new GatewayRejection(404, 'ACTOR_NOT_FOUND', `Actor '${args.actor_id}' was not found`);
  }
  const remaining = parseActorPermissions(existing.permissionsJson)
    .filter((p) => p !== permission)
    .sort();
  const updated: ActorRow = {
    ...existing,
    permissionsJson: JSON.stringify(remaining),
    updatedAtMs: tx.timestamp.toMillis(),
  };
  tx.db.actor.actorId.update(updated);
  syncReaderGrantsForActor(tx, updated);
  return okJson(200, { actor: serializeActor(updated) });
}

function handleAdminSetActorActive(
  tx: TxCtx,
  args: Record<string, unknown>
): GatewayRawResponse {
  if (typeof args.actor_id !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'actor_id must be a string');
  }
  const active = validateBool(args.active, 'active');
  const existing = tx.db.actor.actorId.find(args.actor_id);
  if (!existing) {
    throw new GatewayRejection(404, 'ACTOR_NOT_FOUND', `Actor '${args.actor_id}' was not found`);
  }
  const updated: ActorRow = {
    ...existing,
    active,
    updatedAtMs: tx.timestamp.toMillis(),
  };
  tx.db.actor.actorId.update(updated);
  syncReaderGrantsForActor(tx, updated);
  return okJson(200, { actor: serializeActor(updated) });
}

function handleAdminBindIdentity(tx: TxCtx, args: Record<string, unknown>): GatewayRawResponse {
  const identity = validateIdentityHex(args.identity_hex, 'identity_hex');
  const actorId = validateActorId(args.actor_id);
  const actorRow = tx.db.actor.actorId.find(actorId);
  if (!actorRow) {
    throw new GatewayRejection(404, 'ACTOR_NOT_FOUND', `Actor '${actorId}' was not found`);
  }

  const nowMsBig = tx.timestamp.toMillis();
  const existing = tx.db.identityBinding.identity.find(identity);
  const nextBinding: IdentityBindingRow = {
    identity,
    actorId,
    createdAtMs: existing ? existing.createdAtMs : nowMsBig,
    updatedAtMs: nowMsBig,
  };
  if (existing) {
    tx.db.identityBinding.identity.update(nextBinding);
  } else {
    tx.db.identityBinding.insert(nextBinding);
  }
  const hasReadGrant = syncReaderGrantForIdentity(tx, identity, actorRow);

  return okJson(200, {
    binding: {
      identity: identity.toHexString(),
      actor_id: actorId,
      has_read_grant: hasReadGrant,
      created_at_ms: Number(nextBinding.createdAtMs),
      updated_at_ms: Number(nextBinding.updatedAtMs),
    },
  });
}

function handleAdminUnbindIdentity(tx: TxCtx, args: Record<string, unknown>): GatewayRawResponse {
  const identity = validateIdentityHex(args.identity_hex, 'identity_hex');
  const existing = tx.db.identityBinding.identity.find(identity);
  let unbound = false;
  if (existing) {
    tx.db.identityBinding.identity.delete(identity);
    unbound = true;
  }
  syncReaderGrantForIdentity(tx, identity, null);
  return okJson(200, {
    identity: identity.toHexString(),
    unbound,
  });
}

function handleAdminListIdentityBindings(
  tx: TxCtx,
  args: Record<string, unknown>
): GatewayRawResponse {
  let rows: IdentityBindingRow[];
  if (args.actor_id !== undefined && args.actor_id !== null) {
    if (typeof args.actor_id !== 'string') {
      throw new GatewayRejection(400, 'BAD_REQUEST', 'actor_id must be a string or null');
    }
    rows = [...tx.db.identityBinding.actorId.filter(args.actor_id)];
  } else {
    rows = [...tx.db.identityBinding.iter()];
  }
  rows.sort((a, b) => {
    const byActor = asciiCompare(a.actorId, b.actorId);
    if (byActor !== 0) return byActor;
    return asciiCompare(a.identity.toHexString(), b.identity.toHexString());
  });
  return okJson(200, {
    bindings: rows.map((row) => serializeBinding(tx, row)),
  });
}

export function dispatchGatewayInTx(
  tx: TxCtx,
  op: string,
  tokenHash: string,
  argsJson: string
): GatewayRawResponse {
  // 1. Strict owner identity gate BEFORE parsing arguments or touching any table.
  enforceOwner(tx);

  // 2. Parse request arguments JSON object.
  const args = parseArgsObject(argsJson);

  // 3. Dispatch exact operation inside this single retry-safe transaction.
  switch (op) {
    case 'health_check':
      return handleHealthCheck(tx);
    case 'authenticate':
      return handleAuthenticate(tx, tokenHash);
    case 'list_work_orders':
      return handleListWorkOrders(tx, tokenHash, args);
    case 'get_work_order':
      return handleGetWorkOrder(tx, tokenHash, args);
    case 'get_checkpoint':
      return handleGetCheckpoint(tx, tokenHash, args);
    case 'list_audit_events':
      return handleListAuditEvents(tx, tokenHash, args);
    case 'list_inbox':
      return handleListInbox(tx, tokenHash, args);
    case 'record_receipt':
      return handleRecordReceipt(tx, tokenHash, args);
    case 'create_work_order':
      return handleCreateWorkOrder(tx, tokenHash, args);
    case 'claim_work_order':
      return handleClaimWorkOrder(tx, tokenHash, args);
    case 'publish_checkpoint':
      return handlePublishCheckpoint(tx, tokenHash, args);
    case 'submit_work_order':
      return handleSubmitWorkOrder(tx, tokenHash, args);
    case 'submit_for_review':
      return handleSubmitWorkOrder(tx, tokenHash, args, true);
    case 'review_work_order':
      return handleReviewWorkOrder(tx, tokenHash, args);
    case 'admin_seed_actors':
      return handleAdminSeedActors(tx, args);
    case 'admin_upsert_actor':
      return handleAdminUpsertActor(tx, args);
    case 'admin_get_actor':
      return handleAdminGetActor(tx, args);
    case 'admin_list_actors':
      return handleAdminListActors(tx);
    case 'admin_set_actor_permissions':
      return handleAdminSetActorPermissions(tx, args);
    case 'admin_revoke_actor_permission':
      return handleAdminRevokeActorPermission(tx, args);
    case 'admin_set_actor_active':
      return handleAdminSetActorActive(tx, args);
    case 'admin_bind_identity':
      return handleAdminBindIdentity(tx, args);
    case 'admin_unbind_identity':
      return handleAdminUnbindIdentity(tx, args);
    case 'admin_list_identity_bindings':
      return handleAdminListIdentityBindings(tx, args);
    default:
      throw new GatewayRejection(400, 'BAD_REQUEST', `Unknown gateway operation: ${op}`);
  }
}
