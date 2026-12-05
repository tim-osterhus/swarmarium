import { createHash } from 'node:crypto';

const SENSITIVE_KEY_RE = /(^|_)(token|secret|password|passwd|authorization|private_key|auth_token|owner_token)$/i;
const SAFE_KEY_EXCEPTIONS = new Set([
  'fence_token',
  'previous_fence_token',
  'token_hash',
  'token_fingerprint',
  'ws_token_http_requests',
  'ws_token_http_body_bytes',
]);

export function sha256Hex(input: string | Buffer | Uint8Array): string {
  return createHash('sha256').update(input).digest('hex');
}

export function tokenFingerprint(secret: string): string {
  return `sha256:${sha256Hex(secret).slice(0, 12)}`;
}

export class SecretRedactor {
  private readonly secrets = new Map<string, string>();

  register(secret: string | undefined | null, label = 'secret'): void {
    if (!secret || secret.length < 4) {
      return;
    }
    const replacement = `[REDACTED:${label}:${sha256Hex(secret).slice(0, 8)}]`;
    this.secrets.set(secret, replacement);
  }

  redactText(text: string): string {
    let out = text;
    // Longest secrets first to avoid partial overlaps.
    const entries = [...this.secrets.entries()].sort((a, b) => b[0].length - a[0].length);
    for (const [raw, replacement] of entries) {
      if (out.includes(raw)) {
        out = out.split(raw).join(replacement);
      }
    }
    // Generic safety net for Authorization Bearer headers, WS query tokens, and JWTs.
    out = out.replace(/(Authorization["']?\s*[:=]\s*["']?Bearer\s+)[^\s"',}]+/gi, '$1[REDACTED]');
    out = out.replace(/([?&]token=)[^&\s"']+/gi, '$1[REDACTED]');
    out = out.replace(/\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g, '[REDACTED_JWT]');
    return out;
  }

  redactValue<T>(value: T): T {
    if (typeof value === 'string') {
      return this.redactText(value) as T;
    }
    if (Array.isArray(value)) {
      return value.map((item) => this.redactValue(item)) as T;
    }
    if (value !== null && typeof value === 'object') {
      const record = value as Record<string, unknown>;
      const out: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(record)) {
        if (typeof v === 'string' && !SAFE_KEY_EXCEPTIONS.has(k) && SENSITIVE_KEY_RE.test(k)) {
          out[k] = `[REDACTED:${tokenFingerprint(v)}]`;
        } else {
          out[k] = this.redactValue(v);
        }
      }
      return out as T;
    }
    return value;
  }

  sanitizeError(err: unknown): string {
    if (err instanceof Error) {
      return this.redactText(`${err.name}: ${err.message}`);
    }
    return this.redactText(String(err));
  }

  assertClean(serialized: string): void {
    for (const [raw, replacement] of this.secrets.entries()) {
      if (serialized.includes(raw)) {
        throw new Error(`Redaction violation: registered secret leaked (${replacement})`);
      }
    }
    if (/\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/.test(serialized)) {
      throw new Error('Redaction violation: raw JWT detected in serialized output');
    }
  }
}
