/* Pure formatting helpers for the desktop renderer.
 * No DOM assumptions except renderMarkdownLite, which returns an escaped HTML
 * string for insertion into a trusted container (never raw server text).
 * Every function is side-effect free and testable under node. */

const MINUTE = 60;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

/** Parse an ISO timestamp; LEO sometimes emits "YYYY-MM-DD HH:MM:SS". */
function parseDate(value) {
  if (value instanceof Date) return value;
  if (typeof value === 'number') return new Date(value);
  if (typeof value !== 'string' || !value) return null;
  const direct = Date.parse(value);
  if (!Number.isNaN(direct)) return new Date(direct);
  // SQLite-style timestamp without a zone: treat as UTC.
  const asUtc = Date.parse(`${value.replace(' ', 'T')}Z`);
  return Number.isNaN(asUtc) ? null : new Date(asUtc);
}

/**
 * Human relative time: "just now", "3 min ago", "yesterday", else a date.
 * @param {string|number|Date} iso
 * @param {number} [now] epoch ms, injectable for tests
 */
export function relativeTime(iso, now = Date.now()) {
  const date = parseDate(iso);
  if (!date) return '—';
  const seconds = Math.max(0, Math.round((now - date.getTime()) / 1000));

  if (seconds < 45) return 'just now';
  if (seconds < HOUR) {
    const mins = Math.max(1, Math.round(seconds / MINUTE));
    return `${mins} min ago`;
  }
  if (seconds < DAY) {
    const hours = Math.round(seconds / HOUR);
    return `${hours} hr ago`;
  }
  if (seconds < 2 * DAY) return 'yesterday';
  if (seconds < 7 * DAY) return `${Math.round(seconds / DAY)} days ago`;
  return date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

/** 1536 -> "1.5 KB"; binary units, one decimal under 10. */
export function formatBytes(n) {
  const value = Number(n);
  if (!Number.isFinite(value) || value < 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  if (unit === 0) return `${Math.round(size)} B`;
  const rounded = size >= 10 ? Math.round(size) : Math.round(size * 10) / 10;
  return `${rounded} ${units[unit]}`;
}

/** Compact counts: 999 -> "999", 1200 -> "1.2k", 1500000 -> "1.5M". */
export function formatCount(n) {
  const value = Number(n);
  if (!Number.isFinite(value)) return '0';
  const abs = Math.abs(value);
  const sign = value < 0 ? '-' : '';
  const trim = (v) => {
    const s = v >= 10 ? Math.round(v).toString() : (Math.round(v * 10) / 10).toString();
    return s;
  };
  if (abs < 1000) return `${sign}${Math.round(abs)}`;
  if (abs < 1_000_000) return `${sign}${trim(abs / 1000)}k`;
  if (abs < 1_000_000_000) return `${sign}${trim(abs / 1_000_000)}M`;
  return `${sign}${trim(abs / 1_000_000_000)}B`;
}

/** Truncate on a word boundary where possible. */
export function truncate(text, n = 80) {
  const value = String(text ?? '');
  if (value.length <= n) return value;
  if (n <= 1) return '…';
  const slice = value.slice(0, n - 1);
  const space = slice.lastIndexOf(' ');
  const cut = space > n * 0.6 ? slice.slice(0, space) : slice;
  return `${cut.trimEnd()}…`;
}

/**
 * Escape for HTML text/attribute context.
 * ONLY for values interpolated into a static, developer-authored template.
 * Dynamic UI strings should use textContent instead.
 */
export function escapeHtmlForStaticTemplate(str) {
  return String(str ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/** Shorthand used internally; not exported to discourage template building. */
const esc = escapeHtmlForStaticTemplate;

/**
 * Render a small, safe subset of markdown from UNTRUSTED text.
 * Supports paragraphs, fenced code blocks, inline code, bold, italic and
 * http(s) links. Everything is escaped first, so the output is safe HTML that
 * may be assigned to a trusted container's innerHTML.
 *
 * @param {string} text
 * @returns {string} escaped, safe HTML
 */
export function renderMarkdownLite(text) {
  const source = String(text ?? '').replace(/\r\n/g, '\n');
  const out = [];
  const fence = /^```([\w.+-]*)\s*$/;

  // Split into fenced-code and prose segments.
  const segments = [];
  let prose = [];
  let code = null;
  for (const line of source.split('\n')) {
    const match = fence.exec(line.trim());
    if (code === null && match) {
      if (prose.length) segments.push({ type: 'prose', lines: prose });
      prose = [];
      code = { type: 'code', lang: match[1] || '', lines: [] };
    } else if (code !== null && match) {
      segments.push(code);
      code = null;
    } else if (code !== null) {
      code.lines.push(line);
    } else {
      prose.push(line);
    }
  }
  if (code !== null) segments.push(code); // unterminated fence: render as code
  if (prose.length) segments.push({ type: 'prose', lines: prose });

  for (const segment of segments) {
    if (segment.type === 'code') {
      const lang = segment.lang ? ` class="language-${esc(segment.lang)}"` : '';
      out.push(`<pre class="md-code"><code${lang}>${esc(segment.lines.join('\n'))}</code></pre>`);
      continue;
    }
    // Paragraphs: blank lines separate blocks.
    const blocks = segment.lines.join('\n').split(/\n{2,}/);
    for (const block of blocks) {
      const trimmed = block.trim();
      if (!trimmed) continue;
      // Escape BEFORE inline formatting: prose can contain raw HTML from a
      // model or tool, and the result is assigned to a trusted container.
      const html = inline(esc(trimmed)).replace(/\n/g, '<br>');
      out.push(`<p>${html}</p>`);
    }
  }
  return out.join('\n');
}

/** Inline markdown over already-escaped text. */
function inline(escapedText) {
  // Code spans and links become opaque placeholders FIRST, so the emphasis
  // passes below can never rewrite text inside generated tags or URLs.
  const held = [];
  const hold = (html) => {
    held.push(html);
    return `\u0000${held.length - 1}\u0000`;
  };
  let text = escapedText.replace(/`([^`\n]+)`/g, (_m, code) => hold(`<code>${code}</code>`));

  // Links: only http/https. Input is escaped, so & is &amp; etc.
  text = text.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, (_m, label, url) => {
    const safe = url.replace(/&amp;/g, '&');
    return hold(`<a href="${esc(safe)}" rel="noopener noreferrer" target="_blank">${label}</a>`);
  });

  text = text
    .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
    // Underscore emphasis needs a non-word char on both sides, or snake_case
    // identifiers turn into accidental italic runs.
    .replace(/(^|\W)__([^_\n]+)__(?=$|\W)/g, '$1<strong>$2</strong>')
    .replace(/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/(^|\W)_([^_\n]+)_(?=$|\W)/g, '$1<em>$2</em>');

  // Restore placeholders last.
  text = text.replace(/\u0000(\d+)\u0000/g, (_m, index) => held[Number(index)] || '');
  return text;
}

/** Map a LEO status string to a semantic tone. */
export function statusTone(status) {
  const value = String(status ?? '').toLowerCase().trim();
  if (!value) return 'neutral';

  const success = new Set([
    'ok', 'healthy', 'completed', 'complete', 'success', 'succeeded', 'approved',
    'enabled', 'configured', 'available', 'active', 'done', 'verified', 'ready',
  ]);
  const warning = new Set([
    'pending', 'running', 'waiting', 'queued', 'planning', 'verifying', 'blocked',
    'degraded', 'created', 'in_progress', 'in-progress', 'paused', 'warning', 'acknowledged',
    // A medium-risk action asks for a decision: amber, not informational blue.
    'medium',
  ]);
  const danger = new Set([
    'failed', 'error', 'denied', 'unavailable', 'dangerous', 'high', 'cancelled',
    'canceled', 'rejected', 'offline', 'critical', 'expired', 'timeout',
  ]);
  const info = new Set([
    'info', 'new', 'notice', 'streaming', 'responding', 'thinking', 'tool', 'low',
  ]);

  if (success.has(value)) return 'success';
  if (warning.has(value)) return 'warning';
  if (danger.has(value)) return 'danger';
  if (info.has(value)) return 'info';
  return 'neutral';
}
