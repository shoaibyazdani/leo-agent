/* Integrations view: connected channels and the catalog of channels that can
 * be enabled, with truthful per-channel state.
 *
 * Data flow:
 *   - GET  /integrations                 configured channel rows
 *   - GET  /integrations/catalog         channels available to enable
 *   - GET  /integrations/catalog/{name}  one channel's credential fields
 *   - POST /integrations/{name}/enable   { values, allowlist, mode? }
 *   - POST /integrations/{name}/disable
 *   - POST /integrations/{name}/verify   offline configuration check only
 *
 * Credential VALUES are typed by the operator and sent once; they are never
 * echoed back, logged or stored in this view. "Verify" is an offline config
 * check: a degraded result is shown as degraded, never as fully verified.
 * Server-derived text renders as React text children (never HTML).
 */

import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { ApiError, get, post } from '@/lib/api';
import { detailText, relativeTime, type Tone } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { useShell } from '@/shell/ViewContext';
import { Badge, EmptyState, ErrorState, SkeletonRows, ViewSection } from '@/shell/primitives';
import { Icon } from '@/lib/icons';
import { GlassButton, GlassTabs } from '@/components/liquid-glass';

type IntegrationRow = Record<string, unknown>;
type CatalogChannel = Record<string, unknown>;
type CatalogList = { channels?: CatalogChannel[] };
type ConfiguredList = { integrations?: IntegrationRow[] };
type CredentialField = Record<string, unknown>;
type ChannelDetails = { credential_fields?: CredentialField[]; fields?: CredentialField[] };
type Filter = 'all' | 'enabled' | 'available';

const FILTERS: { value: Filter; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'enabled', label: 'Enabled' },
  { value: 'available', label: 'Available' },
];

const FILTER_OPTIONS = FILTERS.map((f) => ({ value: f.value, label: f.label }));

/** Map a stored integration row's real status to a truthful label and tone.
 *
 * The table has no `enabled` column: status is `configured`, `blocked` or
 * `error`. Only `configured` may read as enabled, and a verification field
 * that reports a problem downgrades it - a channel with no credentials must
 * never look enabled.
 */
export function stateOf(row: IntegrationRow): { label: string; tone: Tone } {
  const status = String(row.status ?? row.state ?? '').toLowerCase();
  const verification = String(row.verification ?? '').toLowerCase();
  if (row.enabled === 0 || row.enabled === false) return { label: 'Disabled', tone: 'neutral' };
  if (status === 'blocked') return { label: 'Not configured', tone: 'warning' };
  if (status === 'error' || status.includes('fail')) return { label: 'Error', tone: 'danger' };
  if (
    status.includes('degrad') || verification.includes('degrad') || verification.includes('error')
    // A protocol/capability mismatch is a real problem, never neutral.
    || status.includes('mismatch') || verification.includes('mismatch')
  ) {
    return { label: 'Degraded', tone: 'warning' };
  }
  if (status === 'configured') return { label: 'Enabled', tone: 'success' };
  return { label: status ? status[0].toUpperCase() + status.slice(1) : 'Unknown', tone: 'neutral' };
}

/** Flatten a FastAPI `detail` (string, {message, errors}, or anything else) to text. */
export function integrationDetail(detail: unknown): string {
  if (!detail) return '';
  if (typeof detail === 'string') return detail;
  if (typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string') {
    const d = detail as { message: string; errors?: unknown };
    const errors = d.errors && typeof d.errors === 'object'
      ? Object.entries(d.errors as Record<string, unknown>).map(([k, v]) => `${k}: ${v}`).join('; ')
      : '';
    return [d.message, errors].filter(Boolean).join(' - ');
  }
  // A validation array has no message of its own: format.ts knows how to read it.
  return detailText(detail);
}

/** Render a stored value as one line of text. */
export function formatValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return '--';
  if (typeof value === 'string' && /^\s*[[{]/.test(value)) {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === 'object') return formatValue(parsed);
    } catch {
      /* plain text that merely starts with a bracket */
    }
  }
  if (Array.isArray(value)) return value.length ? value.map((item) => formatValue(item)).join(', ') : '--';
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

/** The metadata rows for a configured channel: every field but the ones shown
 * as the card's header/state, plus a relative "updated" line. */
export function metaEntries(row: IntegrationRow): [string, string][] {
  const entries: [string, string][] = [];
  for (const [key, value] of Object.entries(row)) {
    if (['name', 'channel', 'enabled', 'status', 'state', 'updated_at'].includes(key)) continue;
    if (value === null || value === undefined || value === '') continue;
    const label = key.replace(/_/g, ' ');
    const formatted = /_at$/.test(key) ? relativeTime(value) : formatValue(value);
    entries.push([label, formatted === '—' ? formatValue(value) : formatted]);
  }
  // updated_at gets the human relative line; skip it if the row already
  // carries its own "updated" field, so the label never appears twice.
  if (row.updated_at && !entries.some(([label]) => label === 'updated')) {
    entries.push(['updated', relativeTime(row.updated_at)]);
  }
  return entries;
}

/** The channel's display name. */
export function channelName(row: Record<string, unknown>): string {
  return String(row.name || row.channel || row.id || 'channel');
}

/** Summarize a verify response truthfully: a degraded result is never "ok". */
export function verifySummary(result: { ready?: boolean; missing?: unknown; verification?: { status?: string } } | null | undefined): {
  text: string;
  tone: Tone;
} {
  const ok = result?.ready === true && result?.verification?.status !== 'degraded';
  const pieces: string[] = [];
  if (result?.ready === true) pieces.push('configuration ready');
  else if (result?.ready === false) pieces.push('configuration incomplete');
  const missing = Array.isArray(result?.missing) ? result.missing : [];
  if (missing.length) pieces.push(`missing: ${missing.map(String).join(', ')}`);
  if (result?.verification?.status) pieces.push(`verification ${result.verification.status}`);
  return { text: pieces.join(' · ') || 'No verification details returned.', tone: ok ? 'success' : 'warning' };
}

/** The credential fields a catalog entry declares, whichever key carries them. */
export function credentialFields(details: ChannelDetails | null | undefined): CredentialField[] {
  if (Array.isArray(details?.credential_fields)) return details.credential_fields;
  if (Array.isArray(details?.fields)) return details.fields;
  return [];
}

/** The input kind for one credential field: choice, number, secret or text. */
export function fieldKind(field: CredentialField): 'choice' | 'textarea' | 'number' | 'secret' | 'text' {
  const key = String(field.name || field.key || '');
  const kind = String(field.kind || '').toLowerCase();
  if (kind === 'choice') return 'choice';
  if (kind === 'textarea') return 'textarea';
  if (kind === 'number') return 'number';
  if (kind === 'secret' || /secret|token|key|password/i.test(key)) return 'secret';
  return 'text';
}

// ------------------------------------------------------------------ pieces

function ResultLine({ text, tone }: { text: string; tone?: Tone }) {
  return (
    <p className="integrations__result" role="status" data-tone={tone}>
      {text}
    </p>
  );
}

function ConfiguredCard({ row, onChanged }: { row: IntegrationRow; onChanged: () => void }) {
  const { toast } = useShell();
  const name = channelName(row);
  const state = stateOf(row);
  const meta = useMemo(() => metaEntries(row), [row]);
  const [verifying, setVerifying] = useState(false);
  const [disabling, setDisabling] = useState(false);
  const [result, setResult] = useState<{ text: string; tone: Tone } | null>(null);
  // Abort the in-flight verify when the card unmounts (a reload replaces it).
  const verifyController = useRef<AbortController | null>(null);
  useEffect(() => () => verifyController.current?.abort(), []);

  async function verify() {
    const controller = new AbortController();
    verifyController.current = controller;
    setVerifying(true);
    setResult({ text: 'Checking configuration…', tone: 'info' });
    try {
      const response = await post<{ ready?: boolean; missing?: unknown; verification?: { status?: string } }>(
        `/integrations/${encodeURIComponent(name)}/verify`,
        undefined,
        { signal: controller.signal },
      );
      setResult(verifySummary(response));
    } catch (err) {
      if (controller.signal.aborted) return;
      const e = err as { detail?: unknown; message?: string };
      setResult({ text: integrationDetail(e?.detail) || e?.message || 'Verification failed.', tone: 'danger' });
    } finally {
      // Nothing to show once the card is gone (aborted on unmount).
      if (!controller.signal.aborted) setVerifying(false);
    }
  }

  async function disable() {
    if (!globalThis.confirm?.(`Disable ${name}? LEO will stop receiving messages from it.`)) return;
    setDisabling(true);
    try {
      await post(`/integrations/${encodeURIComponent(name)}/disable`);
      toast(`${name} disabled.`, { kind: 'success' });
      onChanged();
    } catch (err) {
      const e = err as { detail?: unknown; message?: string };
      toast(integrationDetail(e?.detail) || e?.message || `Could not disable ${name}.`, { kind: 'danger' });
      setDisabling(false);
    }
  }

  return (
    <article className="card integrations__card" data-channel={name}>
      <header className="integrations__card-head">
        <h3 className="integrations__name">{name}</h3>
        <Badge tone={state.tone}>{state.label}</Badge>
      </header>
      <dl className="integrations__meta">
        {meta.map(([key, value]) => (
          <MetaRow key={key} label={key} value={value} />
        ))}
      </dl>
      <div className="integrations__actions">
        <button type="button" className={`btn btn--secondary${verifying ? ' is-loading' : ''}`} disabled={verifying} onClick={() => void verify()}>
          Verify
        </button>
        <button type="button" className="btn btn--plain" disabled={disabling} onClick={() => void disable()}>
          Disable
        </button>
      </div>
      {result && <ResultLine text={result.text} tone={result.tone} />}
    </article>
  );
}

function MetaRow({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </>
  );
}

function CatalogCard({ channel, onEnable }: { channel: CatalogChannel; onEnable: (name: string) => void }) {
  const name = channelName(channel);
  const description = channel.description || channel.summary || '';
  return (
    <article className="card integrations__card">
      <header className="integrations__card-head">
        <h3 className="integrations__name">{name}</h3>
        <Badge tone="info">Available</Badge>
      </header>
      {description ? <p className="integrations__desc">{String(description)}</p> : null}
      <div className="integrations__actions">
        <button type="button" className="btn btn--primary" onClick={() => onEnable(name)}>
          Enable
        </button>
      </div>
    </article>
  );
}

/** One credential input, controlled by the sheet. */
function CredentialInput({ field, value, onChange }: { field: CredentialField; value: string; onChange: (value: string) => void }) {
  const id = useId();
  const key = String(field.name || field.key || '');
  const label = String(field.label || key.replace(/_/g, ' '));
  const kind = fieldKind(field);
  const options = Array.isArray(field.options) ? field.options.map(String) : [];
  const placeholder = String(field.placeholder || '') || (field.required ? 'Required' : 'Optional');
  const hint = field.hint || field.help || field.description;
  const autoComplete = 'off';

  let input;
  if (kind === 'choice' && options.length) {
    input = (
      <select id={id} className="field" name={key} value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">{field.required ? 'Choose…' : 'Default (unset)'}</option>
        {options.map((option) => (
          <option key={option} value={option}>
            {option}
          </option>
        ))}
      </select>
    );
  } else if (kind === 'textarea') {
    input = <textarea id={id} className="field" name={key} rows={3} placeholder={placeholder} value={value} onChange={(e) => onChange(e.target.value)} />;
  } else {
    input = (
      <input
        id={id}
        className="field"
        name={key}
        type={kind === 'number' ? 'number' : kind === 'secret' ? 'password' : 'text'}
        inputMode={kind === 'number' ? 'numeric' : undefined}
        autoComplete={autoComplete}
        placeholder={placeholder}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
    );
  }

  return (
    <>
      <label className="integrations__label" htmlFor={id}>
        <span>{label}</span>
        {input}
      </label>
      {hint ? <p className="integrations__help">{String(hint)}</p> : null}
    </>
  );
}

/** Credential entry sheet. Values go to the server once and are not kept.
 *
 * Rendered as an in-app modal (not a native <dialog>) so the layout, focus
 * trap and Escape handling match the rest of the glass surface. */
function EnableSheet({ name, onClose, onEnabled }: { name: string; onClose: () => void; onEnabled: () => void }) {
  const [details, setDetails] = useState<ChannelDetails | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [reloadTick, setReloadTick] = useState(0);
  const [values, setValues] = useState<Record<string, string>>({});
  const [allowlist, setAllowlist] = useState('');
  const [error, setError] = useState<{ text: string; tone: Tone } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const sheetRef = useRef<HTMLDivElement>(null);
  const titleId = useId();

  // Load the channel's credential fields (again on retry).
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadError('');
    get<ChannelDetails>(`/integrations/catalog/${encodeURIComponent(name)}`, { signal: controller.signal })
      .then((result) => {
        if (controller.signal.aborted) return;
        setDetails(result);
        // Prefill a non-secret default only: a secret default is never echoed.
        // A choice default is seeded only when it is one of the offered options.
        const fields = credentialFields(result);
        const seeded: Record<string, string> = {};
        for (const field of fields) {
          const key = String(field.name || field.key || '');
          if (!key) continue;
          const kind = fieldKind(field);
          const fallback = field.default;
          if (fallback === undefined || fallback === null || fallback === '') continue;
          if (kind === 'secret') continue;
          if (kind === 'choice') {
            const options = Array.isArray(field.options) ? field.options.map(String) : [];
            if (options.includes(String(fallback))) seeded[key] = String(fallback);
            continue;
          }
          seeded[key] = String(fallback);
        }
        setValues(seeded);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        const e = err as { detail?: unknown; message?: string };
        setLoadError(integrationDetail(e?.detail) || e?.message || 'Could not load channel details.');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [name, reloadTick]);

  // Remember what had focus so dismissing the modal restores it.
  const restoreFocus = useRef<HTMLElement | null>(null);
  useEffect(() => {
    restoreFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const first = sheetRef.current?.querySelector<HTMLElement>('input, select, textarea, button');
    first?.focus();
    return () => {
      const previous = restoreFocus.current;
      if (previous && previous.isConnected) previous.focus();
    };
  }, []);

  // Escape closes; Tab is trapped inside the modal so focus never escapes.
  const onKeyDown = useCallback(
    (event: React.KeyboardEvent<HTMLDivElement>) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const sheet = sheetRef.current;
      if (!sheet) return;
      const focusable = sheet.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    },
    [onClose],
  );

  async function submit() {
    const payloadValues: Record<string, string> = {};
    for (const [key, value] of Object.entries(values)) {
      const trimmed = value.trim();
      if (trimmed) payloadValues[key] = trimmed;
    }
    const allow = allowlist.split(',').map((s) => s.trim()).filter(Boolean);
    setSubmitting(true);
    setError({ text: 'Enabling…', tone: 'info' });
    try {
      await post(`/integrations/${encodeURIComponent(name)}/enable`, { values: payloadValues, allowlist: allow });
      onClose();
      onEnabled();
    } catch (err) {
      // A rejected form (400) is the operator's to fix: warn, not alarm.
      const tone: Tone = err instanceof ApiError && err.status === 400 ? 'warning' : 'danger';
      const e = err as { detail?: unknown; message?: string };
      setError({ text: integrationDetail(e?.detail) || e?.message || 'Could not enable the channel.', tone });
      setSubmitting(false);
    }
  }

  const fields = credentialFields(details);

  return (
    <div className="integrations__overlay" onKeyDown={onKeyDown}>
      <div className="sheet-scrim" onClick={onClose} aria-hidden />
      <div ref={sheetRef} className="sheet pop integrations__sheet" role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <header className="integrations__sheet-head">
          <h2 id={titleId} className="integrations__name">{`Enable ${name}`}</h2>
          <button type="button" className="icon-btn" aria-label="Close" onClick={onClose}>
            <Icon name="close" />
          </button>
        </header>

        {loading ? (
          <SkeletonRows rows={3} />
        ) : loadError ? (
          <ErrorState title="Could not load channel details" message={loadError} onRetry={() => setReloadTick((t) => t + 1)} />
        ) : (
          <>
            {!fields.length && (
              <p className="integrations__muted">This channel needs no credentials in the catalog. Enable it directly.</p>
            )}
            {/* The allowlist is always offered, credentials or not: the enable
                call always sends it, so hiding it would silently wipe it. */}
            <div className="integrations__form">
              {fields.map((field) => {
                const key = String(field.name || field.key || '');
                if (!key) return null;
                return <CredentialInput key={key} field={field} value={values[key] ?? ''} onChange={(value) => setValues((current) => ({ ...current, [key]: value }))} />;
              })}
              <label className="integrations__label">
                <span>Allowlist</span>
                <input
                  className="field"
                  type="text"
                  placeholder="Optional: comma-separated senders allowed to reach LEO"
                  value={allowlist}
                  onChange={(e) => setAllowlist(e.target.value)}
                />
              </label>
            </div>

            {error && (
              <p className="integrations__result" role="alert" data-tone={error.tone}>
                {error.text}
              </p>
            )}

            <footer className="integrations__sheet-foot">
              <GlassButton size="sm" onClick={() => void submit()} disabled={submitting}>
                Enable channel
              </GlassButton>
            </footer>
          </>
        )}
      </div>
    </div>
  );
}

// -------------------------------------------------------------------- view

export default function IntegrationsView() {
  const [filter, setFilter] = useState<Filter>('all');
  const [notice, setNotice] = useState<{ text: string; tone: Tone } | null>(null);
  const [sheetName, setSheetName] = useState<string | null>(null);

  const configured = useApi((signal) => get<ConfiguredList>('/integrations', { signal }), []);
  const catalog = useApi(
    // The catalog is optional: its failure must not hide the configured list.
    (signal) => get<CatalogList>('/integrations/catalog', { signal }).catch(() => ({ channels: [] }) as CatalogList),
    [],
  );

  const configuredRows = useMemo(() => (Array.isArray(configured.data?.integrations) ? configured.data!.integrations! : []), [configured.data]);
  const catalogChannels = useMemo(() => (Array.isArray(catalog.data?.channels) ? catalog.data!.channels! : []), [catalog.data]);
  const loading = configured.loading && !configured.data;
  const error = configured.error;
  const errorMessage = error ? integrationDetail((error as { detail?: unknown }).detail) || error.message : '';

  const reload = useCallback(() => {
    configured.reload();
    catalog.reload();
  }, [configured, catalog]);

  function onEnabled(name: string) {
    setNotice({ text: `${name} enabled.`, tone: 'success' });
    reload();
  }

  function openSheet(name: string) {
    setSheetName(name);
  }

  return (
    <div className="integrations">
      <div className="integrations__tabs">
        <GlassTabs aria-label="Filter channels" value={filter} onValueChange={setFilter} options={FILTER_OPTIONS} size="sm" />
      </div>

      {notice && (
        <div className={`integrations__notice integrations__notice--${notice.tone}`} role="status" aria-live="polite">
          {notice.text}
        </div>
      )}

      {error ? (
        <section className="integrations__section" aria-label="Configured channels">
          <ErrorState title="Could not load integrations" message={errorMessage || 'The LEO service did not respond.'} onRetry={reload} />
        </section>
      ) : (
        <>
          {loading ? (
            <>
              <ViewSection title="Connected">
                <SkeletonRows rows={3} className="integrations__skeleton-stack" />
              </ViewSection>
              <ViewSection title="Available">
                <SkeletonRows rows={2} className="integrations__skeleton-stack" />
              </ViewSection>
            </>
          ) : (
            <>
              {filter !== 'available' && (
                <ViewSection title={`Connected (${configuredRows.length})`}>
                  {!configuredRows.length ? (
                    <EmptyState icon="integrations" title="No integrations yet" hint="Enable a channel from the list below to connect LEO to a messaging surface." />
                  ) : (
                    <div className="integrations__grid">
                      {configuredRows.map((row, index) => (
                        <ConfiguredCard key={channelName(row) || index} row={row} onChanged={reload} />
                      ))}
                    </div>
                  )}
                </ViewSection>
              )}

              {filter !== 'enabled' && (
                <ViewSection title="Available">
                  {!catalogChannels.length ? (
                    <p className="integrations__muted">The catalog is empty or unavailable.</p>
                  ) : (
                    <div className="integrations__grid">
                      {catalogChannels.map((channel, index) => (
                        <CatalogCard key={channelName(channel) || index} channel={channel} onEnable={openSheet} />
                      ))}
                    </div>
                  )}
                </ViewSection>
              )}
            </>
          )}
        </>
      )}

      {sheetName && (
        <EnableSheet
          name={sheetName}
          onClose={() => setSheetName(null)}
          onEnabled={() => {
            onEnabled(sheetName);
            setSheetName(null);
          }}
        />
      )}
    </div>
  );
}
