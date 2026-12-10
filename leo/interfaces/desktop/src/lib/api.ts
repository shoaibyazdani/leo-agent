/* LEO API client for the desktop renderer.
 *
 * Talks to the same-origin LEO backend (served by FastAPI). Two transports:
 *   - request(): JSON fetch wrapper with a structured ApiError.
 *   - streamSSE(): POST + ReadableStream reader for `text/event-stream`
 *     (the chat stream is a POST, so EventSource is not usable).
 *
 * No node APIs: this runs in a sandboxed Electron renderer.
 */

/** Error carrying the HTTP status and FastAPI's `detail` payload. */
export class ApiError extends Error {
  status: number;
  detail: unknown;
  constructor(message: string, { status = 0, detail = null, cause = undefined }: { status?: number; detail?: unknown; cause?: unknown } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
    if (cause !== undefined) this.cause = cause;
  }
}

/** True when `err` is an abort (fetch AbortError or our own StopError). */
export function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  const e = err as { name?: string; code?: number };
  if (e.name === 'AbortError') return true;
  return e.name === 'StopError' || e.code === 20;
}

// Only same-origin API paths are allowed. An absolute URL is refused rather
// than passed through: the desktop renderer must never reach a remote host.
function resolvePath(path: string): string {
  const value = String(path ?? '');
  if (/^[a-z][a-z0-9+.-]*:/i.test(value) || value.startsWith('//')) {
    throw new ApiError('Refused a non-local request from the desktop client.', { detail: value });
  }
  return value.startsWith('/') ? value : `/${value}`;
}

/** FastAPI returns {detail: string | object}; normalize to something usable. */
function detailOf(payload: unknown): unknown {
  if (payload && typeof payload === 'object' && 'detail' in payload) return (payload as { detail: unknown }).detail;
  return payload ?? null;
}

/** Turn `detail` into a human sentence (never a bare status). */
function messageFor(status: number, detail: unknown, statusText?: string): string {
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (detail && typeof detail === 'object') {
    const d = detail as { message?: unknown };
    if (typeof d.message === 'string' && d.message.trim()) return d.message.trim();
    if (Array.isArray(detail)) {
      const parts = detail.map((item) => (item && typeof item.msg === 'string' ? item.msg : null)).filter(Boolean);
      if (parts.length) return parts.join('; ');
    }
    try {
      return JSON.stringify(detail);
    } catch {
      /* fall through */
    }
  }
  return statusText ? `${status} ${statusText}` : `Request failed (${status})`;
}

export type RequestOptions = { method?: string; body?: unknown; signal?: AbortSignal; headers?: HeadersInit };

/** Fetch a LEO API endpoint and parse JSON. */
export async function request<T = any>(path: string, { method = 'GET', body, signal, headers }: RequestOptions = {}): Promise<T> {
  const init: RequestInit = { method, signal, headers: new Headers(headers || {}) };
  const h = init.headers as Headers;

  // A token configured for the API is kept in sessionStorage; mirror that so
  // the desktop renderer authenticates the same way.
  if (!h.has('Authorization')) {
    const token = safeSessionToken();
    if (token) h.set('Authorization', `Bearer ${token}`);
  }

  if (body !== undefined && body !== null) {
    if (!h.has('content-type')) h.set('content-type', 'application/json');
    init.body = typeof body === 'string' ? body : JSON.stringify(body);
  }

  // Refuse non-local targets before the network-error wrapper below, so the
  // refusal keeps its own message instead of reading as a connection failure.
  const target = resolvePath(path);
  let response: Response;
  try {
    response = await fetch(target, init);
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new ApiError('Could not reach the LEO service. It may still be starting.', { status: 0, detail: null, cause: err });
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text; // non-JSON body (e.g. a proxy error page)
    }
  }

  if (!response.ok) {
    const detail = detailOf(payload);
    throw new ApiError(messageFor(response.status, detail, response.statusText), { status: response.status, detail });
  }
  return payload as T;
}

/** GET helper. */
export function get<T = any>(path: string, options: Omit<RequestOptions, 'method' | 'body'> = {}): Promise<T> {
  return request<T>(path, { ...options, method: 'GET' });
}

/** POST helper; `body` is JSON-encoded by request(). */
export function post<T = any>(path: string, body?: unknown, options: Omit<RequestOptions, 'method' | 'body'> = {}): Promise<T> {
  return request<T>(path, { ...options, method: 'POST', body });
}

/** DELETE helper. */
export function del<T = any>(path: string, options: Omit<RequestOptions, 'method' | 'body'> = {}): Promise<T> {
  return request<T>(path, { ...options, method: 'DELETE' });
}

function safeSessionToken(): string {
  try {
    return globalThis.sessionStorage?.getItem('leo_api_token') || '';
  } catch {
    return ''; // storage can be blocked; unauthenticated loopback still works
  }
}

export type StreamHandlers = {
  onEvent: (event: any) => void;
  onError?: (err: Error) => void;
  onDone?: () => void;
  signal?: AbortSignal;
  headers?: HeadersInit;
};

/**
 * Stream a server-sent-event response from a POST endpoint.
 *
 * Frames are separated by a blank line. Comment lines (": keep-alive") are
 * ignored; multiple `data:` lines in one frame are joined with "\n" and parsed
 * as JSON. Parse errors go to onError and do not end the stream.
 */
export function streamSSE(path: string, body: unknown, { onEvent, onError, onDone, signal, headers }: StreamHandlers): { abort: () => void; done: Promise<void> } {
  const controller = new AbortController();
  const internal = controller.signal;

  // Forward an external abort to our controller.
  const forwardAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', forwardAbort, { once: true });
  }

  const done = (async () => {
    try {
      await pump();
    } finally {
      // Runs on every exit - success, HTTP error, network error or abort - so a
      // caller that clears its "streaming" state in onDone never hangs.
      if (signal) signal.removeEventListener('abort', forwardAbort);
      if (typeof onDone === 'function') {
        try {
          onDone();
        } catch {
          /* a done handler must not break teardown */
        }
      }
    }

    async function pump() {
      const init: RequestInit = { method: 'POST', signal: internal, headers: new Headers(headers || {}) };
      const h = init.headers as Headers;
      const token = safeSessionToken();
      if (token && !h.has('Authorization')) h.set('Authorization', `Bearer ${token}`);
      if (!h.has('content-type')) h.set('content-type', 'application/json');
      if (!h.has('accept')) h.set('accept', 'text/event-stream');
      init.body = typeof body === 'string' ? body : JSON.stringify(body ?? {});

      let response: Response;
      try {
        response = await fetch(resolvePath(path), init);
      } catch (err) {
        if (err instanceof ApiError) {
          report(onError, err);
          return;
        }
        if (isAbortError(err)) return;
        report(onError, new ApiError('Could not reach the LEO service.', { cause: err }));
        return;
      }

      if (!response.ok) {
        const text = await response.text().catch(() => '');
        let detail: unknown = null;
        try {
          detail = detailOf(JSON.parse(text));
        } catch {
          detail = text || null;
        }
        report(onError, new ApiError(messageFor(response.status, detail, response.statusText), { status: response.status, detail }));
        return;
      }
      if (!response.body) {
        report(onError, new ApiError('The stream could not be read in this environment.', { status: response.status }));
        return;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';

      try {
        for (;;) {
          const { value, done: finished } = await reader.read();
          if (finished) break;
          buffer += decoder.decode(value, { stream: true });
          // Handle both \n\n and \r\n\r\n frame boundaries.
          let boundary: { index: number; length: number } | -1;
          while ((boundary = nextBoundary(buffer)) !== -1) {
            const frame = buffer.slice(0, boundary.index);
            buffer = buffer.slice(boundary.index + boundary.length);
            dispatchFrame(frame, onEvent, onError);
          }
        }
        // Flush a trailing frame that arrived without the final blank line.
        buffer += decoder.decode();
        if (buffer.trim()) dispatchFrame(buffer, onEvent, onError);
      } catch (err) {
        if (!isAbortError(err)) report(onError, err instanceof Error ? err : new Error(String(err)));
      } finally {
        try {
          reader.releaseLock();
        } catch {
          /* already released */
        }
      }
    }
  })();

  return {
    abort() {
      controller.abort();
    },
    done,
  };
}

/** Find the first blank-line frame boundary in `buffer`. */
function nextBoundary(buffer: string): { index: number; length: number } | -1 {
  const lf = buffer.indexOf('\n\n');
  const crlf = buffer.indexOf('\r\n\r\n');
  if (lf === -1 && crlf === -1) return -1;
  if (crlf !== -1 && (lf === -1 || crlf < lf)) return { index: crlf, length: 4 };
  return { index: lf, length: 2 };
}

/** Parse one SSE frame and hand the payload to onEvent. */
function dispatchFrame(frame: string, onEvent: (event: any) => void, onError?: (err: Error) => void) {
  const dataLines: string[] = [];
  for (const line of frame.split(/\r?\n/)) {
    if (!line || line.startsWith(':')) continue; // comments / keep-alive
    if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''));
    // event:, id:, retry: are not used by the LEO stream; ignored intentionally.
  }
  if (!dataLines.length) return;
  const data = dataLines.join('\n');
  if (data === '[DONE]') return;
  let parsed: unknown;
  try {
    parsed = JSON.parse(data);
  } catch (err) {
    // A malformed frame is surfaced but never kills the stream.
    report(onError, new ApiError('Received a malformed stream event.', { detail: data, cause: err }));
    return;
  }
  try {
    onEvent(parsed);
  } catch (err) {
    report(onError, err instanceof Error ? err : new Error(String(err)));
  }
}

function report(onError: ((err: Error) => void) | undefined, err: Error) {
  if (typeof onError === 'function') {
    try {
      onError(err);
    } catch {
      /* an error handler must not break the stream */
    }
  }
}
