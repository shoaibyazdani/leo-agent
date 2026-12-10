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
  /**
   * @param {string} message human sentence
   * @param {{status?: number, detail?: unknown, cause?: unknown}} [info]
   */
  constructor(message, { status = 0, detail = null, cause = undefined } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
    if (cause !== undefined) this.cause = cause;
  }
}

/** True when `err` is an abort (fetch AbortError or our own StopError). */
export function isAbortError(err) {
  if (!err) return false;
  if (err.name === 'AbortError') return true;
  // Older engines throw a DOMException with code 20; also cover our wrapper.
  return err.name === 'StopError' || err.code === 20;
}

// Only same-origin API paths are allowed. An absolute URL is refused rather
// than passed through: the desktop renderer must never reach a remote host,
// and relying on the CSP to block it would hide the mistake until CSP changes.
function resolvePath(path) {
  const value = String(path ?? '');
  if (/^[a-z][a-z0-9+.-]*:/i.test(value) || value.startsWith('//')) {
    throw new ApiError('Refused a non-local request from the desktop client.', { detail: value });
  }
  return value.startsWith('/') ? value : `/${value}`;
}

/** FastAPI returns {detail: string | object}; normalize to something usable. */
function detailOf(payload) {
  if (payload && typeof payload === 'object' && 'detail' in payload) return payload.detail;
  return payload ?? null;
}

/** Turn `detail` into a human sentence (never a bare status). */
function messageFor(status, detail, statusText) {
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (detail && typeof detail === 'object') {
    if (typeof detail.message === 'string' && detail.message.trim()) return detail.message.trim();
    if (Array.isArray(detail)) {
      // FastAPI validation errors: [{loc, msg, type}, ...]
      const parts = detail
        .map((item) => (item && typeof item.msg === 'string' ? item.msg : null))
        .filter(Boolean);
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

/**
 * Fetch a LEO API endpoint and parse JSON.
 *
 * @param {string} path e.g. "/health" or "tasks"
 * @param {{method?: string, body?: unknown, signal?: AbortSignal, headers?: HeadersInit}} [options]
 * @returns {Promise<any>} parsed JSON (or null for an empty 2xx body)
 * @throws {ApiError}
 */
export async function request(path, { method = 'GET', body, signal, headers } = {}) {
  const init = { method, signal, headers: new Headers(headers || {}) };

  // A token configured for the API is kept by the dashboard in sessionStorage;
  // mirror that so the desktop renderer authenticates the same way.
  if (!init.headers.has('Authorization')) {
    const token = safeSessionToken();
    if (token) init.headers.set('Authorization', `Bearer ${token}`);
  }

  if (body !== undefined && body !== null) {
    if (!init.headers.has('content-type')) init.headers.set('content-type', 'application/json');
    init.body = typeof body === 'string' ? body : JSON.stringify(body);
  }

  // Refuse non-local targets before the network-error wrapper below, so the
  // refusal keeps its own message instead of reading as a connection failure.
  const target = resolvePath(path);
  let response;
  try {
    response = await fetch(target, init);
  } catch (err) {
    if (isAbortError(err)) throw err;
    throw new ApiError('Could not reach the LEO service. It may still be starting.', {
      status: 0,
      detail: null,
      cause: err,
    });
  }

  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text; // non-JSON body (e.g. a proxy error page)
    }
  }

  if (!response.ok) {
    const detail = detailOf(payload);
    throw new ApiError(messageFor(response.status, detail, response.statusText), {
      status: response.status,
      detail,
    });
  }
  return payload;
}

/** GET helper. */
export function get(path, options = {}) {
  return request(path, { ...options, method: 'GET' });
}

/** POST helper; `body` is JSON-encoded by request(). */
export function post(path, body, options = {}) {
  return request(path, { ...options, method: 'POST', body });
}

/** DELETE helper. */
export function del(path, options = {}) {
  return request(path, { ...options, method: 'DELETE' });
}

function safeSessionToken() {
  try {
    return globalThis.sessionStorage?.getItem('leo_api_token') || '';
  } catch {
    return ''; // storage can be blocked; unauthenticated loopback still works
  }
}

/**
 * Stream a server-sent-event response from a POST endpoint.
 *
 * Frames are separated by a blank line. Comment lines (": keep-alive") are
 * ignored; multiple `data:` lines in one frame are joined with "\n" and parsed
 * as JSON. Parse errors go to onError and do not end the stream.
 *
 * @param {string} path
 * @param {unknown} body JSON body for the POST
 * @param {{
 *   onEvent: (event: any) => void,
 *   onError?: (err: Error) => void,
 *   onDone?: () => void,
 *   signal?: AbortSignal,
 *   headers?: HeadersInit
 * }} options
 * @returns {{abort: () => void, done: Promise<void>}} handle; abort() stops it
 */
export function streamSSE(path, body, { onEvent, onError, onDone, signal, headers } = {}) {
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
        try { onDone(); } catch { /* a done handler must not break teardown */ }
      }
    }

    async function pump() {
    const init = { method: 'POST', signal: internal, headers: new Headers(headers || {}) };
    const token = safeSessionToken();
    if (token && !init.headers.has('Authorization')) init.headers.set('Authorization', `Bearer ${token}`);
    if (!init.headers.has('content-type')) init.headers.set('content-type', 'application/json');
    if (!init.headers.has('accept')) init.headers.set('accept', 'text/event-stream');
    init.body = typeof body === 'string' ? body : JSON.stringify(body ?? {});

    let response;
    try {
      response = await fetch(resolvePath(path), init);
    } catch (err) {
      if (err instanceof ApiError) { report(onError, err); return; }
      if (isAbortError(err)) return;
      report(onError, new ApiError('Could not reach the LEO service.', { cause: err }));
      return;
    }

    if (!response.ok) {
      const text = await response.text().catch(() => '');
      let detail = null;
      try {
        detail = detailOf(JSON.parse(text));
      } catch {
        detail = text || null;
      }
      report(onError, new ApiError(messageFor(response.status, detail, response.statusText), {
        status: response.status,
        detail,
      }));
      return;
    }
    if (!response.body) {
      report(onError, new ApiError('The stream could not be read in this environment.', {
        status: response.status,
      }));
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
        let boundary;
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
      try { reader.releaseLock(); } catch { /* already released */ }
    }
    } // end pump()
  })();

  return {
    abort() {
      controller.abort();
    },
    done,
  };
}

/** Find the first blank-line frame boundary in `buffer`. */
function nextBoundary(buffer) {
  const lf = buffer.indexOf('\n\n');
  const crlf = buffer.indexOf('\r\n\r\n');
  if (lf === -1 && crlf === -1) return -1;
  if (crlf !== -1 && (lf === -1 || crlf < lf)) return { index: crlf, length: 4 };
  return { index: lf, length: 2 };
}

/** Parse one SSE frame and hand the payload to onEvent. */
function dispatchFrame(frame, onEvent, onError) {
  const dataLines = [];
  for (const rawLine of frame.split(/\r?\n/)) {
    const line = rawLine;
    if (!line || line.startsWith(':')) continue; // comments / keep-alive
    if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''));
    // event:, id:, retry: are not used by the LEO stream; ignored intentionally.
  }
  if (!dataLines.length) return;
  const data = dataLines.join('\n');
  if (data === '[DONE]') return;
  let parsed;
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

function report(onError, err) {
  if (typeof onError === 'function') {
    try {
      onError(err);
    } catch {
      /* an error handler must not break the stream */
    }
  }
}
