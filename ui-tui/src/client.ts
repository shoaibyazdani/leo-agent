/**
 * Transport for the TUI gateway protocol.
 *
 * SSE over fetch (not EventSource) so the same request can carry the local
 * API token when the server was started with LEO_API_TOKEN. Nothing here
 * renders; app.tsx consumes the async stream.
 */

import {
  PROTOCOL_VERSION,
  parseSseBlocks,
  type Bootstrap,
  type TuiEvent,
  type TuiReply,
} from "./protocol";

export class TuiClient {
  readonly baseUrl: string;
  connectionId = "";
  private readonly token: string | undefined;

  constructor(baseUrl: string, token = process.env.LEO_API_TOKEN) {
    this.baseUrl = baseUrl.replace(/\/+$/, "");
    this.token = token?.trim() || undefined;
  }

  private headers(extra: Record<string, string> = {}): Record<string, string> {
    const headers: Record<string, string> = {
      "content-type": "application/json",
      ...extra,
    };
    if (this.token) headers.authorization = `Bearer ${this.token}`;
    if (this.connectionId) headers["x-tui-connection"] = this.connectionId;
    return headers;
  }

  async connect(): Promise<Bootstrap> {
    const response = await fetch(`${this.baseUrl}/tui/connect`, {
      method: "POST",
      headers: this.headers(),
      body: "{}",
    });
    if (!response.ok) {
      throw new Error(`connect failed: HTTP ${response.status}`);
    }
    const bootstrap = (await response.json()) as Bootstrap;
    this.connectionId = bootstrap.connection_id;
    return bootstrap;
  }

  async rpc<T = Record<string, unknown>>(
    op: string,
    params: Record<string, unknown> = {},
  ): Promise<T> {
    const id =
      typeof globalThis.crypto?.randomUUID === "function"
        ? globalThis.crypto.randomUUID()
        : `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    const response = await fetch(`${this.baseUrl}/tui/rpc`, {
      method: "POST",
      headers: this.headers(),
      body: JSON.stringify({ id, op, params, protocol: PROTOCOL_VERSION }),
    });
    if (!response.ok) {
      throw new Error(`${op} failed: HTTP ${response.status}`);
    }
    const reply = (await response.json()) as TuiReply<T>;
    if (!reply.ok) {
      throw new Error(reply.error?.message || `${op} failed`);
    }
    return reply.result;
  }

  async *stream(signal: AbortSignal): AsyncGenerator<TuiEvent> {
    const url = `${this.baseUrl}/tui/stream?connection_id=${encodeURIComponent(
      this.connectionId,
    )}`;
    const response = await fetch(url, { headers: this.headers(), signal });
    if (!response.ok || !response.body) {
      throw new Error(`stream failed: HTTP ${response.status}`);
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) return;
        buffer += decoder.decode(value, { stream: true });
        const parsed = parseSseBlocks(buffer);
        buffer = parsed.rest;
        for (const event of parsed.events) yield event;
      }
    } finally {
      reader.releaseLock();
    }
  }
}
