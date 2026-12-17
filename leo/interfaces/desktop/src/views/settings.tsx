/* Settings view: backend health and status, usage metrics, event durability,
 * the desktop shell bridge, appearance and product info.
 *
 *   GET /health              -> service health fields (also carries `version`)
 *   GET /status              -> approvals, channel verification, recent events
 *   GET /metrics?limit=100    -> { metrics, model_usage, tool_calls }
 *   GET /events/durability   -> outbox / delivery / subscription counters
 *
 * Ported from assets/views/settings.js. Read-only except Refresh and the
 * shell's health/reload actions. Every server-derived value is a React text
 * child; the shell controls only render when the preload bridge
 * (globalThis.leo.invoke) is present. Health is polled every 15 s while the
 * view is mounted. */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { get, isAbortError } from '@/lib/api';
import { formatCount, relativeTime, statusTone, type Tone } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { Icon, hasIcon, type IconName } from '@/lib/icons';
import { Badge, ErrorState, ViewSection } from '@/shell/primitives';
import { GlassButton } from '@/components/liquid-glass';
import { bridge as leoBridge } from '@/lib/bridge';

const REFRESH_MS = 15_000;
const METRICS_LIMIT = 100;

// ---- payload shapes (only the fields this view reads) ----------------------

type StatusPayload = {
  pending_approvals?: unknown;
  channel_verification?: unknown;
  recent_events?: unknown;
  health?: { status?: unknown } | null;
};

type MetricsPayload = {
  metrics?: unknown;
  model_usage?: unknown;
  tool_calls?: unknown;
};

type DurabilityPayload = Record<string, unknown>;

type ShellResult = {
  ok?: boolean;
  mode?: unknown;
  version?: unknown;
  status?: unknown;
  httpStatus?: unknown;
  reason?: unknown;
  checkedAt?: unknown;
};

type ShellApiStatus = {
  apiOrigin?: unknown;
  apiPort?: unknown;
  tokenConfigured?: unknown;
  shellVersion?: unknown;
  external?: unknown;
};

/** The preload bridge. Only `platform` is part of the shell's typed contract. */

// ---- pure helpers ---------------------------------------------------------

/** "pending_approvals" -> "Pending approvals". */
export function humanize(key: unknown): string {
  return String(key ?? '')
    .replace(/[_-]+/g, ' ')
    .replace(/\.(?!\d)/g, ' ')
    .trim()
    .replace(/^\w/, (c) => c.toUpperCase());
}

export function isStatusKey(key: unknown): boolean {
  return /status|state|health|mode/i.test(String(key));
}

/** Safe display for any JSON scalar (never stringifies an object inline). */
export function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number') return Number.isFinite(value) ? value.toLocaleString() : String(value);
  if (typeof value === 'object') {
    if (Array.isArray(value)) return value.length === 1 ? '1 item' : `${value.length} items`;
    const count = Object.keys(value as object).length;
    return count === 1 ? '1 field' : `${count} fields`;
  }
  return String(value);
}

export type SettingsRow =
  | { kind: 'row'; key: string; label: string; depth: number; status: boolean; value: unknown }
  | { kind: 'badge'; key: string; label: string; depth: number; tone: Tone; text: string };

/** One labelled row. A boolean becomes Yes/No; `status` renders a string as a tone-matched badge. */
export function rowOf(label: string, value: unknown, { depth = 0, status = false, key = label }: { depth?: number; status?: boolean; key?: string } = {}): SettingsRow {
  if (typeof value === 'boolean') return { kind: 'badge', key, label, depth, tone: value ? 'success' : 'neutral', text: value ? 'Yes' : 'No' };
  if (status && typeof value === 'string' && value.trim()) return { kind: 'badge', key, label, depth, tone: statusTone(value), text: value };
  return { kind: 'row', key, label, depth, status: false, value };
}

/**
 * Generic field flattening: every key in a payload is shown, nested objects are
 * walked one level at a time, and arrays show a count plus a few samples.
 * Nothing is hidden and nothing is invented.
 */
export function fieldRows(key: string, value: unknown, { depth = 0, path = key }: { depth?: number; path?: string } = {}): SettingsRow[] {
  const rows: SettingsRow[] = [];

  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const entries = Object.entries(value as Record<string, unknown>);
    if (!entries.length) return [rowOf(humanize(key), 'none', { depth, key: path })];
    for (const [childKey, childValue] of entries) {
      const childPath = `${path}.${childKey}`;
      if (childValue && typeof childValue === 'object') {
        rows.push(...fieldRows(childKey, childValue, { depth: depth + 1, path: childPath }));
      } else {
        rows.push(rowOf(humanize(childKey), childValue, { depth: depth + 1, status: isStatusKey(childKey), key: childPath }));
      }
    }
    return rows;
  }

  if (Array.isArray(value)) {
    rows.push(rowOf(humanize(key), value.length === 1 ? '1 item' : `${value.length} items`, { depth, key: `${path}.__count` }));
    const primitives = value.filter((item) => item === null || typeof item !== 'object');
    primitives.slice(0, 5).forEach((item, i) => rows.push(rowOf('', formatValue(item), { depth: depth + 1, key: `${path}.p${i}` })));
    if (primitives.length > 5) rows.push(rowOf('', `+${primitives.length - 5} more`, { depth: depth + 1, key: `${path}.pmore` }));

    const objects = value.filter((item) => item && typeof item === 'object' && !Array.isArray(item)) as Record<string, unknown>[];
    objects.slice(0, 3).forEach((item, i) => {
      const summary = Object.entries(item)
        .filter(([, v]) => v === null || typeof v !== 'object')
        .slice(0, 4)
        .map(([k, v]) => `${humanize(k)} ${formatValue(v)}`)
        .join(' · ');
      rows.push(rowOf('', summary || formatValue(item), { depth: depth + 1, key: `${path}.o${i}` }));
    });
    if (objects.length > 3) rows.push(rowOf('', `+${objects.length - 3} more`, { depth: depth + 1, key: `${path}.omore` }));
    return rows;
  }

  rows.push(rowOf(humanize(key), value, { depth, status: isStatusKey(key) || typeof value === 'boolean', key: path }));
  return rows;
}

/** Every top-level field of a payload, flattened. */
export function payloadRows(payload: unknown): SettingsRow[] {
  const rows: SettingsRow[] = [];
  for (const [key, value] of Object.entries((payload as Record<string, unknown>) || {})) {
    rows.push(...fieldRows(key, value));
  }
  return rows;
}

/** Sum a numeric field across an array of rows (non-numeric entries are skipped). */
export function sumField(rows: unknown, key: string): number {
  let total = 0;
  for (const row of Array.isArray(rows) ? (rows as Record<string, unknown>[]) : []) {
    const n = Number(row?.[key]);
    if (Number.isFinite(n)) total += n;
  }
  return total;
}

// ---- shared bits ----------------------------------------------------------

/** Section header with an optional hint and actions, matching the old markup. */
function Section({ id, title, hint, actions, children }: { id: string; title: string; hint?: string; actions?: ReactNode; children: ReactNode }) {
  return (
    <ViewSection title={title} description={hint} actions={actions} className="settings-section">
      <div id={id} className="settings-section__body">
        {children}
      </div>
    </ViewSection>
  );
}

function IconSpan({ name }: { name: string }) {
  // Unknown icon names degrade to nothing instead of throwing.
  return <span className="settings-icon" aria-hidden>{hasIcon(name) ? <Icon name={name as IconName} /> : null}</span>;
}

function ValueRow({ row }: { row: SettingsRow }) {
  const holder =
    row.kind === 'badge' ? (
      <Badge tone={row.tone}>{row.text}</Badge>
    ) : typeof row.value === 'boolean' ? (
      <Badge tone={row.value ? 'success' : 'neutral'}>{row.value ? 'Yes' : 'No'}</Badge>
    ) : (
      formatValue(row.value)
    );
  return (
    <div className={row.depth > 0 ? 'settings-row settings-row--nested' : 'settings-row'}>
      <span className="settings-row__label">{row.label}</span>
      <span className="settings-row__value">{holder}</span>
    </div>
  );
}

/** A numeric row with a success/warning badge. */
function CountRow({ label, value, warnAbove = 0 }: { label: string; value: unknown; warnAbove?: number }) {
  const count = Number(value);
  return (
    <div className="settings-row">
      <span className="settings-row__label">{label}</span>
      <span className="settings-row__value">
        {Number.isFinite(count) ? <Badge tone={count > warnAbove ? 'warning' : 'success'}>{count.toLocaleString()}</Badge> : formatValue(value)}
      </span>
    </div>
  );
}

function Group({ rows }: { rows: SettingsRow[] }) {
  return (
    <div className="settings-group">
      {rows.map((row) => <ValueRow key={row.key} row={row} />)}
    </div>
  );
}

function Tile({ label, value }: { label: string; value: unknown }) {
  return (
    <div className="settings-tile">
      <span className="settings-tile__value">{formatValue(value)}</span>
      <span className="settings-tile__label">{label}</span>
    </div>
  );
}

function RecentItem({ name, meta }: { name: string; meta: string }) {
  return (
    <div className="settings-recent__item">
      <span className="settings-recent__name">{name}</span>
      <span className="settings-recent__meta">{meta}</span>
    </div>
  );
}

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="settings-block">
      <h3 className="settings-block__title">{title}</h3>
      <div className="settings-group">{children}</div>
    </div>
  );
}

function Note({ children, danger = false }: { children: ReactNode; danger?: boolean }) {
  return <p className={`settings-note${danger ? ' settings-note--danger' : ''}`}>{children}</p>;
}

/** Loading placeholder that keeps the final row layout. */
function RowsSkeleton({ rows = 4 }: { rows?: number }) {
  return (
    <div className="settings-group" aria-busy="true">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="settings-row">
          <span className="skeleton skeleton--text settings-skeleton__label" />
          <span className="skeleton skeleton--text settings-skeleton__value" />
        </div>
      ))}
    </div>
  );
}

// ---- backend health -------------------------------------------------------

function useHealthPolling() {
  const health = useApi((signal) => get<Record<string, unknown>>('/health', { signal }), []);
  const [statusData, setStatusData] = useState<StatusPayload | null>(null);
  const [statusError, setStatusError] = useState<Error | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [tick, setTick] = useState(0);

  // /status is loaded alongside /health; the interval below reloads both.
  useEffect(() => {
    const controller = new AbortController();
    let live = true;
    setStatusLoading(true);
    get<StatusPayload>('/status', { signal: controller.signal })
      .then((value) => {
        if (live) {
          setStatusData(value);
          setStatusError(null);
        }
      })
      .catch((err: unknown) => {
        if (!live || isAbortError(err) || controller.signal.aborted) return;
        setStatusError(err instanceof Error ? err : new Error(String(err)));
      })
      .finally(() => {
        if (live) setStatusLoading(false);
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [tick]);

  // A poll reloads both halves together; the manual button does too.
  const reload = useCallback(() => {
    health.reload();
    setTick((t) => t + 1);
  }, [health.reload]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    const timer = setInterval(reload, REFRESH_MS);
    return () => clearInterval(timer);
  }, [reload]);

  const loading = (health.loading && !health.data) || (statusLoading && !statusData);
  const error = health.error ?? statusError;
  const refreshing = health.loading || statusLoading;
  return { health: health.data, status: statusData, loading, error, reload, refreshing };
}

function HealthSection() {
  const { health, status, loading, error, reload, refreshing } = useHealthPolling();
  const rows = useMemo(() => (health ? payloadRows(health) : []), [health]);

  const statusRows = useMemo(() => {
    if (!status) return [];
    const out: ReactNode[] = [];
    const pending = Array.isArray(status.pending_approvals) ? status.pending_approvals.length : Number(status.pending_approvals);
    out.push(<CountRow key="pending" label="Pending approvals" value={Number.isFinite(pending) ? pending : 0} />);

    const channels = Array.isArray(status.channel_verification) ? status.channel_verification : [];
    out.push(<CountRow key="degraded" label="Degraded channels" value={channels.length} />);
    channels.slice(0, 8).forEach((item, i) => {
      const row = (item ?? {}) as Record<string, unknown>;
      const name = String(row.channel ?? row.name ?? 'channel');
      out.push(<ValueRow key={`ch${i}`} row={rowOf(name, String(row.status ?? 'degraded'), { depth: 1, status: true })} />);
    });

    const events = Array.isArray(status.recent_events) ? status.recent_events : [];
    out.push(<CountRow key="events" label="Recent events" value={events.length} />);
    events.slice(0, 3).forEach((event, i) => {
      const row = (event ?? {}) as Record<string, unknown>;
      out.push(<ValueRow key={`ev${i}`} row={rowOf(String(row.topic ?? 'event'), relativeTime(row.created_at), { depth: 1 })} />);
    });

    const reported = status.health?.status;
    if (typeof reported === 'string' && reported) {
      out.push(<ValueRow key="reported" row={rowOf('Reported health', reported, { status: true })} />);
    }
    return out;
  }, [status]);

  const offline = !(error as { status?: number } | null)?.status;
  const title = error ? (offline ? 'Backend offline' : 'Health check failed') : '';

  return (
    <Section
      id="settings-backend"
      title="Backend"
      hint="Health and status reported by the local LEO service."
      actions={
        <GlassButton icon={<Icon name="refresh" />} onClick={() => reload()} disabled={refreshing} size="sm">
          Refresh
        </GlassButton>
      }
    >
      {loading ? (
        <>
          <RowsSkeleton rows={4} />
          <RowsSkeleton rows={2} />
        </>
      ) : error ? (
        <ErrorState title={title} message={error.message || 'The LEO service did not answer.'} onRetry={() => reload()} />
      ) : (
        <>
          {rows.length ? <Group rows={rows} /> : <Note>The service returned no health fields.</Note>}
          {status && <div className="settings-group">{statusRows}</div>}
        </>
      )}
    </Section>
  );
}

// ---- usage metrics --------------------------------------------------------

function MetricsSection() {
  const metrics = useApi((signal) => get<MetricsPayload>(`/metrics?limit=${METRICS_LIMIT}`, { signal }), []);
  const payload = metrics.data;
  const samples = Array.isArray(payload?.metrics) ? payload.metrics : [];
  const usage = Array.isArray(payload?.model_usage) ? payload.model_usage : [];
  const tools = Array.isArray(payload?.tool_calls) ? payload.tool_calls : [];
  const failedTools = tools.filter((row: Record<string, unknown>) => row?.success === 0 || row?.success === false).length;
  const hasAny = samples.length > 0 || usage.length > 0 || tools.length > 0;

  return (
    <Section id="settings-metrics" title="Usage metrics" hint={`Newest samples per stream (limit ${METRICS_LIMIT}).`}>
      {metrics.loading && !payload ? (
        <RowsSkeleton rows={3} />
      ) : metrics.error ? (
        <ErrorState title="Metrics unavailable" message={metrics.error.message || 'The service did not return metrics.'} onRetry={metrics.reload} />
      ) : !hasAny ? (
        <div className="empty">
          <span className="empty__icon"><IconSpan name="info" /></span>
          <span className="empty__title">No usage recorded yet</span>
          <span className="empty__hint">Metrics appear after the first model request or tool call.</span>
        </div>
      ) : (
        <>
          <div className="settings-tiles">
            <Tile label="Metric samples" value={samples.length} />
            <Tile label="Tool calls" value={tools.length} />
            <Tile label="Model calls" value={usage.length} />
            <Tile label="Input tokens" value={sumField(usage, 'input_tokens')} />
            <Tile label="Output tokens" value={sumField(usage, 'output_tokens')} />
            <Tile label="Failed tools" value={failedTools} />
          </div>
          {tools.length > 0 && (
            <Block title="Recent tool calls">
              {tools.slice(0, 5).map((raw: Record<string, unknown>, i: number) => {
                const failed = raw?.success === 0 || raw?.success === false;
                const meta = [raw?.decision, failed ? 'failed' : null, relativeTime(raw?.created_at)].filter(Boolean).join(' · ');
                return <RecentItem key={i} name={String(raw?.tool ?? 'tool')} meta={meta} />;
              })}
            </Block>
          )}
          {samples.length > 0 && (
            <Block title="Recent metrics">
              {samples.slice(0, 5).map((raw: Record<string, unknown>, i: number) => (
                <RecentItem key={i} name={String(raw?.name ?? 'metric')} meta={`${formatValue(raw?.value)} · ${relativeTime(raw?.ts)}`} />
              ))}
            </Block>
          )}
          {usage.length > 0 && (
            <Block title="Recent model usage">
              {usage.slice(0, 5).map((raw: Record<string, unknown>, i: number) => {
                const name = [raw?.provider, raw?.model].filter(Boolean).join(' · ') || 'model';
                const tokens = Number(raw?.input_tokens || 0) + Number(raw?.output_tokens || 0);
                return <RecentItem key={i} name={name} meta={`${formatCount(tokens)} tokens · ${relativeTime(raw?.ts)}`} />;
              })}
            </Block>
          )}
        </>
      )}
    </Section>
  );
}

// ---- events durability ----------------------------------------------------

function DurabilitySection() {
  const durability = useApi((signal) => get<DurabilityPayload>('/events/durability', { signal }), []);
  const payload = durability.data;

  const tiles: { key: string; label: string; value: number }[] = [];
  let statsError = '';
  for (const [key, value] of Object.entries(payload || {})) {
    if (typeof value === 'number') tiles.push({ key, label: humanize(key), value });
    else if (key === 'stats_error') statsError = String(value);
  }

  return (
    <Section id="settings-durability" title="Events durability" hint="Outbox, delivery and subscription counters from the event store.">
      {durability.loading && !payload ? (
        <RowsSkeleton rows={3} />
      ) : durability.error ? (
        <ErrorState title="Durability stats unavailable" message={durability.error.message || 'The event store did not answer.'} onRetry={durability.reload} />
      ) : (
        <>
          {tiles.length ? (
            <div className="settings-tiles">
              {tiles.map((tile) => <Tile key={tile.key} label={tile.label} value={tile.value} />)}
            </div>
          ) : (
            <Note>The event store returned no counters.</Note>
          )}
          {statsError && <Note danger>Event store stats unavailable: {statsError}</Note>}
        </>
      )}
    </Section>
  );
}

// ---- shell bridge ---------------------------------------------------------

function shellResultRows(result: ShellResult | null): SettingsRow[] {
  if (!result) return [];
  const rows: SettingsRow[] = [];
  const mode = typeof result.mode === 'string' ? result.mode : result.ok ? 'online' : 'offline';
  rows.push(rowOf('Mode', mode, { status: true, key: 'mode' }));
  if (result.version) rows.push(rowOf('Version', result.version, { key: 'version' }));
  if (result.status) rows.push(rowOf('Reported status', result.status, { status: true, key: 'status' }));
  if (result.httpStatus !== null && result.httpStatus !== undefined) rows.push(rowOf('HTTP status', result.httpStatus, { key: 'http' }));
  if (result.reason) rows.push(rowOf('Detail', result.reason, { key: 'reason' }));
  if (result.checkedAt) rows.push(rowOf('Checked', relativeTime(result.checkedAt), { key: 'checked' }));
  return rows;
}

function ShellSection() {
  // The preload bridge (src/lib/bridge.ts): invoke is limited to the four
  // channels the preload allowlists.
  const bridge = leoBridge();
  const hasBridge = Boolean(bridge && typeof bridge.invoke === 'function');

  const [apiInfo, setApiInfo] = useState<ShellApiStatus | null>(null);
  const [apiError, setApiError] = useState('');
  const [apiLoading, setApiLoading] = useState(hasBridge);
  const [checking, setChecking] = useState(false);
  const [healthResult, setHealthResult] = useState<ShellResult | null>(null);
  const [healthError, setHealthError] = useState('');
  const [reloading, setReloading] = useState(false);
  const [reloadResult, setReloadResult] = useState<ShellResult | null>(null);
  const [reloadError, setReloadError] = useState('');
  const disposed = useRef(false);

  useEffect(() => {
    disposed.current = false;
    return () => {
      disposed.current = true;
    };
  }, []);

  // API origin / port / token state, loaded once when the bridge exists.
  useEffect(() => {
    if (!hasBridge) return;
    let live = true;
    bridge!
      .invoke('leo:api-status')
      .then((info) => {
        if (live) setApiInfo((info ?? {}) as ShellApiStatus);
      })
      .catch((err: unknown) => {
        if (live) setApiError(err instanceof Error ? err.message : 'Shell status is unavailable.');
      })
      .finally(() => {
        if (live) setApiLoading(false);
      });
    return () => {
      live = false;
    };
  }, [hasBridge, bridge]);

  async function checkHealth() {
    if (!bridge) return;
    setHealthError('');
    setHealthResult(null);
    setChecking(true);
    try {
      const result = (await bridge.invoke('leo:health')) as ShellResult;
      if (!disposed.current) setHealthResult(result ?? null);
    } catch (err) {
      if (!disposed.current) setHealthError(err instanceof Error ? err.message : 'The shell health check failed.');
    } finally {
      if (!disposed.current) setChecking(false);
    }
  }

  async function reloadBackend() {
    if (!bridge) return;
    // Confirm first: this restarts the backend and interrupts open work.
    if (!globalThis.confirm?.('Restart the local LEO backend? Open work will be interrupted.')) return;
    setReloadError('');
    setReloadResult(null);
    setReloading(true);
    try {
      const result = (await bridge.invoke('leo:reload')) as ShellResult;
      if (!disposed.current) setReloadResult(result ?? null);
    } catch (err) {
      if (!disposed.current) setReloadError(err instanceof Error ? err.message : 'The backend could not be reloaded.');
    } finally {
      if (!disposed.current) setReloading(false);
    }
  }

  if (!hasBridge) {
    return (
      <Section id="settings-shell" title="Shell" hint="Desktop bridge details. The API token itself is never exposed.">
        <Note>Shell controls require the LEO desktop app. In a browser the backend sections above still work.</Note>
      </Section>
    );
  }

  const infoRows: SettingsRow[] = apiInfo
    ? [
        rowOf('API origin', String(apiInfo.apiOrigin ?? 'unknown'), { key: 'origin' }),
        rowOf('API port', apiInfo.apiPort ?? 'unknown', { key: 'port' }),
        // The token row is a status badge: its value is never shown, only whether it is set.
        { kind: 'badge', key: 'token', label: 'API token', depth: 0, tone: apiInfo.tokenConfigured ? 'success' : 'neutral', text: apiInfo.tokenConfigured ? 'Configured' : 'Not configured' },
        rowOf('Shell version', String(apiInfo.shellVersion ?? 'unknown'), { key: 'shellVersion' }),
        rowOf('External backend', Boolean(apiInfo.external), { key: 'external' }),
      ]
    : [];

  return (
    <Section id="settings-shell" title="Shell" hint="Desktop bridge details. The API token itself is never exposed.">
      <div className="settings-group">
        <ValueRow row={rowOf('Platform', String(bridge?.platform || 'unknown'))} />
      </div>

      {apiLoading ? (
        <RowsSkeleton rows={4} />
      ) : apiError ? (
        <Note danger>{apiError}</Note>
      ) : (
        <Group rows={infoRows} />
      )}

      <div className="settings-actions">
        <GlassButton icon={<Icon name="check" />} onClick={() => void checkHealth()} disabled={checking} size="sm">
          Check health
        </GlassButton>
        <GlassButton icon={<Icon name="refresh" />} onClick={() => void reloadBackend()} disabled={reloading} size="sm">
          Reload backend
        </GlassButton>
      </div>

      {healthError ? <Note danger>{healthError}</Note> : healthResult && <Group rows={shellResultRows(healthResult)} />}
      {reloadError ? <Note danger>{reloadError}</Note> : reloadResult && <Group rows={shellResultRows(reloadResult)} />}
    </Section>
  );
}

// ---- static sections ------------------------------------------------------

function AppearanceSection() {
  return (
    <Section id="settings-appearance" title="Appearance">
      <div className="settings-group">
        <div className="settings-row settings-row--stacked">
          <span className="settings-row__label">Theme</span>
          <span className="settings-row__note">Light and dark follow the toggle in the titlebar. There is no separate control here.</span>
        </div>
      </div>
    </Section>
  );
}

function AboutSection({ version }: { version: string }) {
  return (
    <Section id="settings-about" title="About">
      <div className="settings-group">
        <div className="settings-row">
          <span className="settings-row__label">Product</span>
          <span className="settings-row__value">LEO Agent</span>
        </div>
        <div className="settings-row">
          <span className="settings-row__label">Version</span>
          <span className="settings-row__value">{version || 'Unavailable'}</span>
        </div>
        <div className="settings-row settings-row--stacked">
          <span className="settings-row__label">About</span>
          <span className="settings-row__note">LEO Agent is a local-first agent platform. It runs on this machine and talks only to its local service.</span>
        </div>
      </div>
    </Section>
  );
}

// ---- view -----------------------------------------------------------------

export default function SettingsView() {
  // The version comes from /health; the about section reads it independently so
  // it is not tied to the Backend section's polling state.
  const version = useApi((signal) => get<{ version?: unknown }>('/health', { signal }), []);
  const versionText = version.data?.version ? String(version.data.version) : '';

  return (
    <div className="settings-view">
      <HealthSection />
      <MetricsSection />
      <DurabilitySection />
      <ShellSection />
      <AppearanceSection />
      <AboutSection version={versionText} />
    </div>
  );
}
