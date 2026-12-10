/* Pure formatting helpers for the desktop renderer.
 * Every function is side-effect free and testable under node. */

const MINUTE = 60;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

/** Parse an ISO timestamp; LEO sometimes emits "YYYY-MM-DD HH:MM:SS". */
function parseDate(value: unknown): Date | null {
  if (value instanceof Date) return value;
  if (typeof value === 'number') return new Date(value);
  if (typeof value !== 'string' || !value) return null;
  const direct = Date.parse(value);
  if (!Number.isNaN(direct)) return new Date(direct);
  // SQLite-style timestamp without a zone: treat as UTC.
  const asUtc = Date.parse(`${value.replace(' ', 'T')}Z`);
  return Number.isNaN(asUtc) ? null : new Date(asUtc);
}

/** Human relative time: "just now", "3 min ago", "yesterday", else a date. */
export function relativeTime(iso: unknown, now: number = Date.now()): string {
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
export function formatBytes(n: unknown): string {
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
export function formatCount(n: unknown): string {
  const value = Number(n);
  if (!Number.isFinite(value)) return '0';
  const abs = Math.abs(value);
  const sign = value < 0 ? '-' : '';
  const trim = (v: number) => (v >= 10 ? Math.round(v).toString() : (Math.round(v * 10) / 10).toString());
  if (abs < 1000) return `${sign}${Math.round(abs)}`;
  if (abs < 1_000_000) return `${sign}${trim(abs / 1000)}k`;
  if (abs < 1_000_000_000) return `${sign}${trim(abs / 1_000_000)}M`;
  return `${sign}${trim(abs / 1_000_000_000)}B`;
}

/** Truncate on a word boundary where possible. */
export function truncate(text: unknown, n = 80): string {
  const value = String(text ?? '');
  if (value.length <= n) return value;
  if (n <= 1) return '…';
  const slice = value.slice(0, n - 1);
  const space = slice.lastIndexOf(' ');
  const cut = space > n * 0.6 ? slice.slice(0, space) : slice;
  return `${cut.trimEnd()}…`;
}

/** "3s ago" style short stamp for dense tables. */
export function shortTime(iso: unknown): string {
  const date = parseDate(iso);
  if (!date) return '—';
  return date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

/** Map a LEO status string to a semantic tone. */
export type Tone = 'success' | 'warning' | 'danger' | 'info' | 'neutral';

export function statusTone(status: unknown): Tone {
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
  const info = new Set(['info', 'new', 'notice', 'streaming', 'responding', 'thinking', 'tool', 'low']);

  if (success.has(value)) return 'success';
  if (warning.has(value)) return 'warning';
  if (danger.has(value)) return 'danger';
  if (info.has(value)) return 'info';
  return 'neutral';
}

/** Flatten a FastAPI `detail` (string, {message}, or validation array) to text. */
export function detailText(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string') {
    return (detail as { message: string }).message;
  }
  return '';
}

/** "$0.0123" - the API reports fractional cents, so keep four places. */
export function formatCost(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  if (n === 0) return '$0';
  if (n < 1) return `$${n.toFixed(4)}`;
  return `$${n.toFixed(2)}`;
}
