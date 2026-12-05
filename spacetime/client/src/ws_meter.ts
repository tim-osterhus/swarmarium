export interface WsTrafficSnapshot {
  connections_opened: number;
  frames_sent: number;
  frames_received: number;
  ws_payload_bytes_sent: number;
  ws_payload_bytes_received: number;
  ws_token_http_requests: number;
  ws_token_http_body_bytes: number;
  measurement_boundary: string;
}

function measurePayloadBytes(data: unknown): number {
  if (data === null || data === undefined) {
    return 0;
  }
  if (typeof data === 'string') {
    return Buffer.byteLength(data, 'utf8');
  }
  if (data instanceof ArrayBuffer) {
    return data.byteLength;
  }
  if (ArrayBuffer.isView(data)) {
    return data.byteLength;
  }
  if (typeof Blob !== 'undefined' && data instanceof Blob) {
    return data.size;
  }
  return 0;
}

/**
 * Transparent observer around Node's global WebSocket and /v1/identity/websocket-token fetch.
 * Does NOT alter WebSocket framing, compression, or SpacetimeDB SDK protocol bytes; strictly
 * counts exact payload bytes passing through the WebSocket API during benchmark windows.
 */
export class WsTrafficMeter {
  private originalWebSocket: typeof globalThis.WebSocket | null = null;
  private originalFetch: typeof globalThis.fetch | null = null;
  private installed = false;

  private connectionsOpened = 0;
  private framesSent = 0;
  private framesReceived = 0;
  private wsPayloadBytesSent = 0;
  private wsPayloadBytesReceived = 0;
  private wsTokenHttpRequests = 0;
  private wsTokenHttpBodyBytes = 0;

  install(): void {
    if (this.installed) {
      return;
    }
    const OrigWS = globalThis.WebSocket;
    if (typeof OrigWS !== 'function') {
      throw new Error('globalThis.WebSocket is unavailable in this Node runtime');
    }
    this.originalWebSocket = OrigWS;
    this.originalFetch = globalThis.fetch;

    const meter = this;

    class MeteredWebSocket extends OrigWS {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        meter.connectionsOpened += 1;
        // Count incoming message payloads via standard listener without altering SDK handlers.
        this.addEventListener('message', (event: MessageEvent) => {
          meter.framesReceived += 1;
          meter.wsPayloadBytesReceived += measurePayloadBytes(event.data);
        });
      }

      override send(data: string | ArrayBufferLike | Blob | ArrayBufferView): void {
        meter.framesSent += 1;
        meter.wsPayloadBytesSent += measurePayloadBytes(data);
        super.send(data);
      }
    }

    globalThis.WebSocket = MeteredWebSocket as typeof globalThis.WebSocket;

    const origFetch = this.originalFetch;
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const urlStr = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
      const resp = await origFetch(input, init);
      if (urlStr.includes('/v1/identity/websocket-token')) {
        meter.wsTokenHttpRequests += 1;
        try {
          const clone = resp.clone();
          const buf = await clone.arrayBuffer();
          meter.wsTokenHttpBodyBytes += buf.byteLength;
        } catch {
          // Ignore clone measurement errors; never break live token exchange.
        }
      }
      return resp;
    }) as typeof globalThis.fetch;

    this.installed = true;
  }

  uninstall(): void {
    if (!this.installed) {
      return;
    }
    if (this.originalWebSocket) {
      globalThis.WebSocket = this.originalWebSocket;
      this.originalWebSocket = null;
    }
    if (this.originalFetch) {
      globalThis.fetch = this.originalFetch;
      this.originalFetch = null;
    }
    this.installed = false;
  }

  reset(): void {
    this.connectionsOpened = 0;
    this.framesSent = 0;
    this.framesReceived = 0;
    this.wsPayloadBytesSent = 0;
    this.wsPayloadBytesReceived = 0;
    this.wsTokenHttpRequests = 0;
    this.wsTokenHttpBodyBytes = 0;
  }

  snapshot(): WsTrafficSnapshot {
    return {
      connections_opened: this.connectionsOpened,
      frames_sent: this.framesSent,
      frames_received: this.framesReceived,
      ws_payload_bytes_sent: this.wsPayloadBytesSent,
      ws_payload_bytes_received: this.wsPayloadBytesReceived,
      ws_token_http_requests: this.wsTokenHttpRequests,
      ws_token_http_body_bytes: this.wsTokenHttpBodyBytes,
      measurement_boundary:
        'Compressed WebSocket application message payload bytes passed through globalThis.WebSocket send()/message events (excludes 2-14B WS frame headers, TCP/IP headers, and HTTP Upgrade headers; websocket-token HTTP response body counted separately).',
    };
  }
}
