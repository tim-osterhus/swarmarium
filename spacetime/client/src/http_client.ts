import http from 'node:http';
import { URL } from 'node:url';
import { hrNowNs, nsToMs } from './stats.js';
import type { SecretRedactor } from './redact.js';

export interface HttpWindowStats {
  attempts_started: number;
  failed_attempts: number;
  pending_attempts: number;
  requests: number;
  transport_retries: number;
  req_body_bytes: number;
  res_body_bytes: number;
  tcp_bytes_written: number;
  tcp_bytes_read: number;
}

export interface HttpTrafficStats extends HttpWindowStats {
  measurement_boundary: string;
}

export function createEmptyHttpWindow(): HttpWindowStats {
  return {
    attempts_started: 0,
    failed_attempts: 0,
    pending_attempts: 0,
    requests: 0,
    transport_retries: 0,
    req_body_bytes: 0,
    res_body_bytes: 0,
    tcp_bytes_written: 0,
    tcp_bytes_read: 0,
  };
}

export const HTTP_TRAFFIC_MEASUREMENT_BOUNDARY =
  'Start-window attributed accounting (fresh TCP connection per HTTP request, Connection: close, matching swarmarium/http_api.py). Every call captures its active window at start so all attempts, retries, terminal failures, pending_attempts, completed requests, and completed-exchange bytes stay strictly on that start window across resets: attempts_started === requests + transport_retries + failed_attempts + pending_attempts. req_body_bytes/res_body_bytes/tcp_bytes_* measure bytes of completed exchanges attributed to their start window (excluding partial failed or still-in-flight socket bytes); pending_attempts counts genuinely in-flight calls started in that window.';

export interface MeasuredHttpResponse<T = Record<string, unknown>> {
  status: number;
  body: T;
  rttMs: number;
  retries: number;
  reqBodyBytes: number;
  resBodyBytes: number;
  tcpBytesWritten: number;
  tcpBytesRead: number;
}

export class SwarmariumHttpError extends Error {
  readonly status: number;
  readonly code: string;
  readonly body: unknown;

  constructor(status: number, code: string, message: string, body: unknown) {
    super(`HTTP ${status} [${code}]: ${message}`);
    this.name = 'SwarmariumHttpError';
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

export async function rawHttpJsonRequest<T = unknown>(params: {
  baseUrl: string;
  method: string;
  path: string;
  headers?: Record<string, string>;
  bodyObj?: unknown;
  timeoutMs?: number;
  deadlineNs?: bigint;
  keepAlive?: boolean;
  redactor?: SecretRedactor;
}): Promise<MeasuredHttpResponse<T>> {
  const url = new URL(params.path, params.baseUrl.endsWith('/') ? params.baseUrl : `${params.baseUrl}/`);
  const encodedBody = params.bodyObj !== undefined ? Buffer.from(JSON.stringify(params.bodyObj), 'utf8') : null;
  const headers: Record<string, string> = {
    Accept: 'application/json',
    Connection: params.keepAlive ? 'keep-alive' : 'close',
    ...(params.headers ?? {}),
  };
  if (encodedBody !== null) {
    headers['Content-Type'] = 'application/json';
    headers['Content-Length'] = String(encodedBody.byteLength);
  }

  let effectiveTimeoutMs = params.timeoutMs ?? 30_000;
  if (params.deadlineNs !== undefined) {
    const remainingMs = Math.ceil(nsToMs(params.deadlineNs - hrNowNs()));
    if (remainingMs <= 0) {
      const err = new Error(
        `HTTP ${params.method} ${url.pathname} failed [ETIMEDOUT]: HTTP request timed out (deadline exceeded)`,
      ) as Error & { code?: string };
      err.code = 'ETIMEDOUT';
      throw err;
    }
    effectiveTimeoutMs = Math.max(1, Math.min(effectiveTimeoutMs, remainingMs));
  }

  const startNs = hrNowNs();

  return await new Promise<MeasuredHttpResponse<T>>((resolve, reject) => {
    let settled = false;
    let hardTimer: NodeJS.Timeout | null = null;
    let activeRes: http.IncomingMessage | null = null;

    const cleanup = () => {
      if (hardTimer !== null) {
        clearTimeout(hardTimer);
        hardTimer = null;
      }
      req.removeAllListeners('timeout');
      req.removeAllListeners('error');
      req.on('error', () => {});
      if (activeRes) {
        activeRes.removeAllListeners('data');
        activeRes.removeAllListeners('end');
        activeRes.removeAllListeners('error');
        activeRes.removeAllListeners('aborted');
        activeRes.removeAllListeners('close');
        activeRes.on('error', () => {});
      }
    };

    const rejectOnce = (err: unknown, defaultCode?: string) => {
      if (settled) {
        return;
      }
      settled = true;
      cleanup();
      try {
        if (!req.destroyed) {
          req.destroy();
        }
        if (activeRes && !activeRes.destroyed) {
          activeRes.destroy();
        }
      } catch {
        // Ignore teardown errors.
      }
      const rawCode =
        err && typeof err === 'object' && 'code' in err && typeof (err as { code?: unknown }).code === 'string'
          ? (err as { code: string }).code
          : defaultCode;
      const sanitized = params.redactor
        ? params.redactor.sanitizeError(err)
        : err instanceof Error
          ? err.message
          : String(err);
      const codeTag = rawCode && !sanitized.includes(rawCode) ? ` [${rawCode}]` : '';
      const wrapped = new Error(`HTTP ${params.method} ${url.pathname} failed${codeTag}: ${sanitized}`) as Error & {
        code?: string;
      };
      if (rawCode) {
        wrapped.code = rawCode;
      }
      reject(wrapped);
    };

    const req = http.request(
      {
        protocol: url.protocol,
        hostname: url.hostname,
        port: url.port ? Number(url.port) : 80,
        path: `${url.pathname}${url.search}`,
        method: params.method.toUpperCase(),
        headers,
        agent: false,
        timeout: effectiveTimeoutMs,
      },
      (res) => {
        activeRes = res;
        let ended = false;
        const chunks: Buffer[] = [];
        res.on('data', (chunk: Buffer) => {
          chunks.push(chunk);
        });
        res.on('error', (err) => {
          rejectOnce(err, 'ECONNRESET');
        });
        res.on('aborted', () => {
          rejectOnce(new Error('HTTP response aborted before completion (ECONNRESET)'), 'ECONNRESET');
        });
        res.on('close', () => {
          if (!ended && !res.complete) {
            rejectOnce(new Error('HTTP response closed prematurely with incomplete body (ECONNRESET)'), 'ECONNRESET');
          }
        });
        res.on('end', () => {
          ended = true;
          if (!res.complete) {
            rejectOnce(new Error('HTTP response ended with incomplete body (ECONNRESET)'), 'ECONNRESET');
            return;
          }
          if (settled) {
            return;
          }
          settled = true;
          cleanup();
          const rttMs = nsToMs(hrNowNs() - startNs);
          const rawBuf = Buffer.concat(chunks);
          const socket = res.socket ?? req.socket;
          const tcpBytesWritten = socket ? socket.bytesWritten : 0;
          const tcpBytesRead = socket ? socket.bytesRead : 0;
          const status = res.statusCode ?? 0;
          const text = rawBuf.toString('utf8');
          let parsed: unknown = {};
          if (text.length > 0) {
            try {
              parsed = JSON.parse(text);
            } catch {
              parsed = text;
            }
          }
          resolve({
            status,
            body: parsed as T,
            rttMs,
            retries: 0,
            reqBodyBytes: encodedBody ? encodedBody.byteLength : 0,
            resBodyBytes: rawBuf.byteLength,
            tcpBytesWritten,
            tcpBytesRead,
          });
        });
      },
    );

    hardTimer = setTimeout(() => {
      rejectOnce(new Error(`HTTP request timed out after ${effectiveTimeoutMs}ms`), 'ETIMEDOUT');
    }, effectiveTimeoutMs);

    req.on('timeout', () => {
      rejectOnce(new Error(`HTTP request timed out after ${effectiveTimeoutMs}ms`), 'ETIMEDOUT');
    });
    req.on('error', (err) => {
      rejectOnce(err);
    });

    if (encodedBody !== null) {
      req.end(encodedBody);
    } else {
      req.end();
    }
  });
}

export class SwarmariumHttpClient {
  private readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly maxIdempotentTransportRetries: number;
  private readonly redactor?: SecretRedactor;

  private window: HttpWindowStats = createEmptyHttpWindow();

  constructor(
    baseUrl: string,
    options?: {
      timeoutMs?: number;
      maxIdempotentTransportRetries?: number;
      redactor?: SecretRedactor;
    },
  ) {
    this.baseUrl = baseUrl.replace(/\/+$/, '');
    this.timeoutMs = options?.timeoutMs ?? 30_000;
    this.maxIdempotentTransportRetries = options?.maxIdempotentTransportRetries ?? 0;
    this.redactor = options?.redactor;
  }

  getCurrentWindow(): HttpWindowStats {
    return this.window;
  }

  resetStats(): HttpWindowStats {
    const prev = this.window;
    this.window = createEmptyHttpWindow();
    return prev;
  }

  getStats(win: HttpWindowStats = this.window): HttpTrafficStats {
    return {
      attempts_started: win.attempts_started,
      failed_attempts: win.failed_attempts,
      pending_attempts: win.pending_attempts,
      requests: win.requests,
      transport_retries: win.transport_retries,
      req_body_bytes: win.req_body_bytes,
      res_body_bytes: win.res_body_bytes,
      tcp_bytes_written: win.tcp_bytes_written,
      tcp_bytes_read: win.tcp_bytes_read,
      measurement_boundary: HTTP_TRAFFIC_MEASUREMENT_BOUNDARY,
    };
  }

  async call<T = Record<string, unknown>>(params: {
    method: string;
    path: string;
    token?: string;
    idempotencyKey?: string;
    body?: Record<string, unknown>;
    timeoutMs?: number;
    deadlineNs?: bigint;
    window?: HttpWindowStats;
  }): Promise<MeasuredHttpResponse<T>> {
    const win = params.window ?? this.window;
    const headers: Record<string, string> = {};
    if (params.token) {
      this.redactor?.register(params.token, 'actor_token');
      headers.Authorization = `Bearer ${params.token}`;
    }
    if (params.idempotencyKey !== undefined) {
      headers['Idempotency-Key'] = params.idempotencyKey;
    }

    const canRetryTransport =
      this.maxIdempotentTransportRetries > 0 &&
      (params.method.toUpperCase() === 'GET' || params.idempotencyKey !== undefined);
    const maxAttempts = canRetryTransport ? 1 + this.maxIdempotentTransportRetries : 1;
    const baseTimeoutMs = params.timeoutMs ?? this.timeoutMs;
    const callStartNs = hrNowNs();

    let resp: MeasuredHttpResponse<T> | null = null;
    let retriesUsed = 0;

    for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
      if (params.deadlineNs !== undefined && hrNowNs() >= params.deadlineNs) {
        const err = new Error(
          `HTTP ${params.method} ${params.path} failed [ETIMEDOUT]: HTTP request timed out (deadline exceeded)`,
        ) as Error & { code?: string };
        err.code = 'ETIMEDOUT';
        throw err;
      }
      win.attempts_started += 1;
      win.pending_attempts += 1;
      try {
        resp = await rawHttpJsonRequest<T>({
          baseUrl: this.baseUrl,
          method: params.method,
          path: params.path,
          headers,
          bodyObj: params.body,
          timeoutMs: baseTimeoutMs,
          deadlineNs: params.deadlineNs,
          keepAlive: false,
          redactor: this.redactor,
        });
        win.pending_attempts -= 1;
        win.requests += 1;
        win.req_body_bytes += resp.reqBodyBytes;
        win.res_body_bytes += resp.resBodyBytes;
        win.tcp_bytes_written += resp.tcpBytesWritten;
        win.tcp_bytes_read += resp.tcpBytesRead;
        break;
      } catch (err) {
        win.pending_attempts -= 1;
        const msg = err instanceof Error ? err.message : String(err);
        const errCode =
          err && typeof err === 'object' && 'code' in err && typeof (err as { code?: unknown }).code === 'string'
            ? (err as { code: string }).code
            : '';
        const isTransientSocketStall =
          errCode === 'ECONNRESET' ||
          errCode === 'ETIMEDOUT' ||
          msg.includes('ECONNRESET') ||
          msg.includes('timed out') ||
          msg.includes('socket hang up') ||
          msg.includes('aborted');
        const hasBudgetForRetry = params.deadlineNs === undefined || hrNowNs() < params.deadlineNs;
        if (attempt < maxAttempts && isTransientSocketStall && hasBudgetForRetry) {
          retriesUsed += 1;
          win.transport_retries += 1;
          continue;
        }
        win.failed_attempts += 1;
        throw err;
      }
    }

    if (!resp) {
      throw new Error(`HTTP ${params.method} ${params.path} failed without response`);
    }

    const totalRttMs = retriesUsed > 0 ? nsToMs(hrNowNs() - callStartNs) : resp.rttMs;
    const finalResp: MeasuredHttpResponse<T> = {
      ...resp,
      rttMs: totalRttMs,
      retries: retriesUsed,
    };

    if (finalResp.status < 200 || finalResp.status >= 300) {
      const errObj =
        finalResp.body && typeof finalResp.body === 'object' && 'error' in (finalResp.body as Record<string, unknown>)
          ? ((finalResp.body as Record<string, unknown>).error as Record<string, unknown>)
          : null;
      const code = errObj && typeof errObj.code === 'string' ? errObj.code : 'HTTP_ERROR';
      const msg = errObj && typeof errObj.message === 'string' ? errObj.message : `HTTP ${finalResp.status}`;
      throw new SwarmariumHttpError(finalResp.status, code, msg, finalResp.body);
    }
    return finalResp;
  }

  async health(): Promise<MeasuredHttpResponse<{ status: string; backend: string; server_time_ms: number }>> {
    return await this.call({ method: 'GET', path: '/v1/health' });
  }

  async createWorkOrder(
    token: string,
    params: { title: string; description?: string; payload?: Record<string, unknown>; idempotencyKey?: string },
  ): Promise<MeasuredHttpResponse<{ work_order: Record<string, unknown> }>> {
    return await this.call({
      method: 'POST',
      path: '/v1/work-orders',
      token,
      idempotencyKey: params.idempotencyKey,
      body: {
        title: params.title,
        description: params.description ?? '',
        ...(params.payload !== undefined ? { payload: params.payload } : {}),
      },
    });
  }

  async claimWorkOrder(
    token: string,
    workOrderId: string,
    params: { expectedVersion: number; leaseSeconds?: number; idempotencyKey?: string },
  ): Promise<MeasuredHttpResponse<{ work_order: Record<string, unknown>; lease: Record<string, unknown> }>> {
    return await this.call({
      method: 'POST',
      path: `/v1/work-orders/${encodeURIComponent(workOrderId)}/claim`,
      token,
      idempotencyKey: params.idempotencyKey,
      body: {
        expected_version: params.expectedVersion,
        lease_seconds: params.leaseSeconds ?? 300,
      },
    });
  }

  async submitWorkOrder(
    token: string,
    workOrderId: string,
    params: {
      expectedVersion: number;
      fenceToken: number;
      artifactRef: string;
      artifactSha256: string;
      testEvidence: Record<string, unknown>;
      idempotencyKey?: string;
    },
  ): Promise<MeasuredHttpResponse<{ work_order: Record<string, unknown>; submission: Record<string, unknown> }>> {
    return await this.call({
      method: 'POST',
      path: `/v1/work-orders/${encodeURIComponent(workOrderId)}/submit`,
      token,
      idempotencyKey: params.idempotencyKey,
      body: {
        expected_version: params.expectedVersion,
        fence_token: params.fenceToken,
        artifact_ref: params.artifactRef,
        artifact_sha256: params.artifactSha256,
        test_evidence: params.testEvidence,
      },
    });
  }

  async reviewWorkOrder(
    token: string,
    workOrderId: string,
    params: {
      expectedVersion: number;
      submissionRevision: number;
      artifactSha256: string;
      verdict: 'APPROVE' | 'REQUEST_CHANGES';
      notes?: string;
      idempotencyKey?: string;
    },
  ): Promise<MeasuredHttpResponse<{ work_order: Record<string, unknown>; review: Record<string, unknown> }>> {
    return await this.call({
      method: 'POST',
      path: `/v1/work-orders/${encodeURIComponent(workOrderId)}/review`,
      token,
      idempotencyKey: params.idempotencyKey,
      body: {
        expected_version: params.expectedVersion,
        submission_revision: params.submissionRevision,
        artifact_sha256: params.artifactSha256,
        verdict: params.verdict,
        notes: params.notes ?? '',
      },
    });
  }

  async getWorkOrder(
    token: string,
    workOrderId: string,
  ): Promise<
    MeasuredHttpResponse<{
      work_order: Record<string, unknown>;
      lease: Record<string, unknown> | null;
      submissions: Array<Record<string, unknown>>;
      reviews: Array<Record<string, unknown>>;
      server_time_ms: number;
    }>
  > {
    return await this.call({
      method: 'GET',
      path: `/v1/work-orders/${encodeURIComponent(workOrderId)}`,
      token,
    });
  }

  async listAuditEvents(
    token: string,
    params?: {
      workOrderId?: string;
      afterSeq?: number;
      limit?: number;
      timeoutMs?: number;
      deadlineNs?: bigint;
      window?: HttpWindowStats;
    },
  ): Promise<MeasuredHttpResponse<{ events: Array<Record<string, unknown>> }>> {
    const qs = new URLSearchParams();
    if (params?.afterSeq !== undefined) {
      qs.set('after_seq', String(params.afterSeq));
    }
    if (params?.limit !== undefined) {
      qs.set('limit', String(params.limit));
    }
    const base = params?.workOrderId
      ? `/v1/work-orders/${encodeURIComponent(params.workOrderId)}/audit`
      : '/v1/audit';
    const path = qs.size > 0 ? `${base}?${qs.toString()}` : base;
    return await this.call({
      method: 'GET',
      path,
      token,
      timeoutMs: params?.timeoutMs,
      deadlineNs: params?.deadlineNs,
      window: params?.window,
    });
  }
}

export interface GatewayProcedureEnvelope {
  status: number;
  body: Record<string, unknown>;
  replayed: boolean;
}

export class StdbHttpAdminClient {
  private readonly stdbUrl: string;
  private readonly dbName: string;
  private readonly ownerToken: string;
  private readonly redactor: SecretRedactor;
  private readonly timeoutMs: number;

  constructor(params: {
    stdbUrl: string;
    dbName: string;
    ownerToken: string;
    redactor: SecretRedactor;
    timeoutMs?: number;
  }) {
    this.stdbUrl = params.stdbUrl.replace(/\/+$/, '');
    this.dbName = params.dbName;
    this.ownerToken = params.ownerToken;
    this.redactor = params.redactor;
    this.timeoutMs = params.timeoutMs ?? 30_000;
    this.redactor.register(this.ownerToken, 'owner_token');
  }

  async ping(): Promise<boolean> {
    try {
      const resp = await rawHttpJsonRequest<unknown>({
        baseUrl: this.stdbUrl,
        method: 'GET',
        path: '/v1/ping',
        timeoutMs: 2_000,
        redactor: this.redactor,
      });
      return resp.status === 200;
    } catch {
      return false;
    }
  }

  async mintIdentity(label = 'sub_token'): Promise<{ identity: string; token: string }> {
    const resp = await rawHttpJsonRequest<{ identity: string; token: string }>({
      baseUrl: this.stdbUrl,
      method: 'POST',
      path: '/v1/identity',
      timeoutMs: this.timeoutMs,
      redactor: this.redactor,
    });
    if (resp.status !== 200 || typeof resp.body?.identity !== 'string' || typeof resp.body?.token !== 'string') {
      throw new Error(`POST /v1/identity failed with status ${resp.status}`);
    }
    this.redactor.register(resp.body.token, label);
    return resp.body;
  }

  async callGateway(
    op: string,
    tokenHash: string,
    args: Record<string, unknown> = {},
  ): Promise<GatewayProcedureEnvelope> {
    const resp = await rawHttpJsonRequest<unknown>({
      baseUrl: this.stdbUrl,
      method: 'POST',
      path: `/v1/database/${encodeURIComponent(this.dbName)}/call/gateway?confirmed=true`,
      headers: {
        Authorization: `Bearer ${this.ownerToken}`,
      },
      bodyObj: [op, tokenHash, JSON.stringify(args)],
      timeoutMs: this.timeoutMs,
      redactor: this.redactor,
    });
    if (resp.status !== 200) {
      throw new Error(
        `SpacetimeDB /call/gateway(${op}) failed with HTTP ${resp.status}: ${this.redactor.redactText(JSON.stringify(resp.body))}`,
      );
    }
    const rawStr = typeof resp.body === 'string' ? resp.body : JSON.stringify(resp.body);
    let parsed: GatewayProcedureEnvelope;
    try {
      parsed = JSON.parse(rawStr) as GatewayProcedureEnvelope;
    } catch {
      throw new Error(`SpacetimeDB /call/gateway(${op}) returned non-JSON envelope`);
    }
    if (typeof parsed.status !== 'number' || typeof parsed.body !== 'object' || parsed.body === null) {
      throw new Error(`SpacetimeDB /call/gateway(${op}) returned malformed envelope`);
    }
    return parsed;
  }
}
