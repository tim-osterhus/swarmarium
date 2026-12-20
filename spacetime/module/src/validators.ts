import { Identity } from 'spacetimedb';

export const ALL_PERMISSIONS = [
  'work:claim',
  'work:create',
  'work:read',
  'work:review',
  'work:submit',
] as const;

export const ALL_PERMISSIONS_SET = new Set<string>(ALL_PERMISSIONS);

export const VALID_WORK_ORDER_STATUSES = new Set<string>([
  'OPEN',
  'CLAIMED',
  'SUBMITTED',
  'APPROVED',
  'CHANGES_REQUESTED',
]);

export const VALID_REVIEW_VERDICTS = new Set<string>([
  'APPROVE',
  'REQUEST_CHANGES',
]);

export const MUTATION_ACTION = {
  CREATE_WORK_ORDER: 'create_work_order',
  CLAIM_WORK_ORDER: 'claim_work_order',
  SUBMIT_WORK_ORDER: 'submit_work_order',
  REVIEW_WORK_ORDER: 'review_work_order',
} as const;

export const AUDIT_EVENT_TYPE = {
  WORK_ORDER_CREATED: 'WORK_ORDER_CREATED',
  WORK_ORDER_CLAIMED: 'WORK_ORDER_CLAIMED',
  WORK_ORDER_SUBMITTED: 'WORK_ORDER_SUBMITTED',
  WORK_ORDER_REVIEWED: 'WORK_ORDER_REVIEWED',
} as const;

export const STREAM_KEY_GLOBAL = 1;
const SHA256_RE = /^[0-9a-f]{64}$/;
const HEX_64_RE = /^(?:0x)?([0-9a-fA-F]{64})$/;
const CANONICAL_INT_STR_RE = /^-?(?:0|[1-9][0-9]*)$/;
// Exact 29 Unicode whitespace codepoints stripped by Python 3.11+ str.strip()
// (excludes U+FEFF BOM stripped by JS trim(), includes U+001C..U+001F and U+0085).
const PY_STRIP_EDGE_RE =
  /^[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;
const MAX_IDEMPOTENCY_KEY_LEN = 128;
const MIN_LEASE_SECONDS = 1;
const MAX_LEASE_SECONDS = 86_400;

export class GatewayRejection extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = 'GatewayRejection';
    this.status = status;
    this.code = code;
  }
}

export function hasLoneSurrogate(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      if (i + 1 >= text.length) {
        return true;
      }
      const next = text.charCodeAt(i + 1);
      if (next < 0xdc00 || next > 0xdfff) {
        return true;
      }
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

export function codePointLength(text: string): number {
  let count = 0;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff && i + 1 < text.length) {
      const next = text.charCodeAt(i + 1);
      if (next >= 0xdc00 && next <= 0xdfff) {
        i += 1;
      }
    }
    count += 1;
  }
  return count;
}

export function ensureNoLoneSurrogate(text: string, field: string): void {
  if (hasLoneSurrogate(text)) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `${field} contains an invalid lone UTF-16 surrogate`
    );
  }
}

export function parseArgsObject(argsJson: string): Record<string, unknown> {
  if (typeof argsJson !== 'string') {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'args_json must be a JSON object string');
  }
  if (hasLoneSurrogate(argsJson)) {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'args_json contains invalid lone surrogate');
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(argsJson);
  } catch {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'args_json must be valid JSON');
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new GatewayRejection(400, 'BAD_REQUEST', 'args_json must decode to a JSON object');
  }
  return parsed as Record<string, unknown>;
}

export function validateStrictInt(
  value: unknown,
  field: string,
  opts?: {
    minValue?: number;
    maxValue?: number;
    status?: number;
    code?: string;
  }
): number {
  const status = opts?.status ?? 422;
  const code = opts?.code ?? 'VALIDATION_ERROR';
  if (typeof value !== 'number' || !Number.isSafeInteger(value)) {
    throw new GatewayRejection(status, code, `${field} must be an integer`);
  }
  if (opts?.minValue !== undefined && value < opts.minValue) {
    throw new GatewayRejection(status, code, `${field} must be >= ${opts.minValue}`);
  }
  if (opts?.maxValue !== undefined && value > opts.maxValue) {
    throw new GatewayRejection(status, code, `${field} must be <= ${opts.maxValue}`);
  }
  return value;
}

export function validateControlBigInt(
  value: unknown,
  field: string,
  opts?: {
    minValue?: bigint;
    status?: number;
    code?: string;
  }
): bigint {
  const status = opts?.status ?? 422;
  const code = opts?.code ?? 'VALIDATION_ERROR';
  let parsed: bigint;
  if (typeof value === 'number') {
    if (!Number.isSafeInteger(value)) {
      throw new GatewayRejection(status, code, `${field} must be an integer`);
    }
    parsed = BigInt(value);
  } else if (typeof value === 'string') {
    if (!CANONICAL_INT_STR_RE.test(value) || value === '-0') {
      throw new GatewayRejection(status, code, `${field} must be an integer`);
    }
    parsed = BigInt(value);
  } else {
    throw new GatewayRejection(status, code, `${field} must be an integer`);
  }
  if (opts?.minValue !== undefined && parsed < opts.minValue) {
    throw new GatewayRejection(status, code, `${field} must be >= ${opts.minValue.toString()}`);
  }
  return parsed;
}

export function pyStrip(value: string): string {
  return value.replace(PY_STRIP_EDGE_RE, '');
}

export function validateNonEmptyStr(
  value: unknown,
  field: string,
  maxLength?: number
): string {
  if (typeof value !== 'string' || pyStrip(value).length === 0) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be a non-empty string`);
  }
  ensureNoLoneSurrogate(value, field);
  if (maxLength !== undefined && codePointLength(value) > maxLength) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} length must be <= ${maxLength}`);
  }
  return value;
}

export function validateOptionalStr(
  value: unknown,
  field: string,
  maxLength?: number
): string {
  if (value === null || value === undefined) {
    return '';
  }
  if (typeof value !== 'string') {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be a string`);
  }
  ensureNoLoneSurrogate(value, field);
  if (maxLength !== undefined && codePointLength(value) > maxLength) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} length must be <= ${maxLength}`);
  }
  return value;
}

export function validateSha256(value: unknown, field = 'artifact_sha256'): string {
  if (typeof value !== 'string' || !SHA256_RE.test(value)) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `${field} must be a 64-character lowercase hexadecimal SHA-256 digest`
    );
  }
  return value;
}

export function validateIdempotencyKey(key: unknown): string | null {
  if (key === null || key === undefined) {
    return null;
  }
  if (typeof key !== 'string') {
    throw new GatewayRejection(400, 'INVALID_IDEMPOTENCY_KEY', 'Idempotency-Key must be a string');
  }
  if (key.length < 1 || key.length > MAX_IDEMPOTENCY_KEY_LEN) {
    throw new GatewayRejection(
      400,
      'INVALID_IDEMPOTENCY_KEY',
      `Idempotency-Key length must be between 1 and ${MAX_IDEMPOTENCY_KEY_LEN}`
    );
  }
  for (let i = 0; i < key.length; i += 1) {
    const ch = key.charCodeAt(i);
    if (ch < 0x21 || ch > 0x7e) {
      throw new GatewayRejection(
        400,
        'INVALID_IDEMPOTENCY_KEY',
        'Idempotency-Key must contain only printable non-whitespace ASCII characters'
      );
    }
  }
  return key;
}

export function validateLeaseSeconds(value: unknown): number {
  return validateStrictInt(value, 'lease_seconds', {
    minValue: MIN_LEASE_SECONDS,
    maxValue: MAX_LEASE_SECONDS,
  });
}

export function validateVerdict(value: unknown): 'APPROVE' | 'REQUEST_CHANGES' {
  if (typeof value !== 'string' || !VALID_REVIEW_VERDICTS.has(value)) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      'verdict must be one of: APPROVE, REQUEST_CHANGES'
    );
  }
  return value as 'APPROVE' | 'REQUEST_CHANGES';
}

export function validateOpaqueJsonObjectStr(
  value: unknown,
  field: string,
  opts: { allowNull: boolean; allowEmpty: boolean }
): string {
  if (value === null || value === undefined) {
    if (opts.allowNull) {
      return '{}';
    }
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be a JSON object`);
  }
  if (typeof value !== 'string') {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be a JSON object string`);
  }
  ensureNoLoneSurrogate(value, field);
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be valid JSON`);
  }
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
    throw new GatewayRejection(422, 'VALIDATION_ERROR', `${field} must be a JSON object`);
  }
  if (!opts.allowEmpty && Object.keys(parsed as Record<string, unknown>).length === 0) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `${field} must be a non-empty JSON object`
    );
  }
  // Discard `parsed` so arbitrary-precision Python integers/floats inside `value`
  // are never mangled by JS Number round-tripping.
  return value;
}

export function validatePermissions(value: unknown): string[] {
  if (!Array.isArray(value)) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      'permissions must be an array of permission strings'
    );
  }
  const normalized = new Set<string>();
  for (const item of value) {
    if (typeof item !== 'string' || !ALL_PERMISSIONS_SET.has(item)) {
      throw new GatewayRejection(
        422,
        'VALIDATION_ERROR',
        `Invalid permission: ${String(item)}`
      );
    }
    normalized.add(item);
  }
  return [...normalized].sort();
}

export function validateSinglePermission(value: unknown): string {
  if (typeof value !== 'string' || !ALL_PERMISSIONS_SET.has(value)) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `Invalid permission: ${String(value)}`
    );
  }
  return value;
}

export function validateStatusFilter(value: unknown): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value !== 'string' || !VALID_WORK_ORDER_STATUSES.has(value)) {
    throw new GatewayRejection(
      400,
      'INVALID_QUERY_PARAM',
      `Invalid status filter: ${String(value)}`
    );
  }
  return value;
}

export function validateActorId(
  value: unknown,
  field = 'actor_id',
  status = 422,
  code = 'VALIDATION_ERROR'
): string {
  if (typeof value !== 'string' || value.length < 1 || value.length > 128) {
    throw new GatewayRejection(
      status,
      code,
      `${field} must be a string between 1 and 128 characters`
    );
  }
  for (let i = 0; i < value.length; i += 1) {
    const ch = value.charCodeAt(i);
    if (ch < 0x21 || ch > 0x7e) {
      throw new GatewayRejection(
        status,
        code,
        `${field} must contain only printable non-whitespace ASCII characters`
      );
    }
  }
  return value;
}

export function validateIdentityHex(value: unknown, field = 'identity_hex'): Identity {
  if (typeof value !== 'string') {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `${field} must be a 64-character hexadecimal SpacetimeDB identity`
    );
  }
  const match = HEX_64_RE.exec(pyStrip(value));
  if (!match) {
    throw new GatewayRejection(
      422,
      'VALIDATION_ERROR',
      `${field} must be a 64-character hexadecimal SpacetimeDB identity`
    );
  }
  return Identity.fromString(match[1].toLowerCase());
}

export function validateBool(value: unknown, field: string, status = 422, code = 'VALIDATION_ERROR'): boolean {
  if (typeof value !== 'boolean') {
    throw new GatewayRejection(status, code, `${field} must be a boolean`);
  }
  return value;
}
