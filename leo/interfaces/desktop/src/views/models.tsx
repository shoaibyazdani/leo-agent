/* Models view: usage overview and the default-model switch.
 *
 *   GET  /models/usage   -> { usage: [model_usage rows] }
 *   POST /models/default -> { provider }   (ModelSelectRequest)
 *
 * A model_usage row is:
 *   { id, ts, provider, model, task_id, agent_id, input_tokens, output_tokens,
 *     latency_ms, cost, success, metadata }
 * Rows are aggregated here by provider/model; the share bar is plain CSS
 * widths, no chart library. Server text renders as React text children. */

import { useMemo, useState } from 'react';
import { get, post } from '@/lib/api';
import { formatCost, formatCount, relativeTime, detailText } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { useShell } from '@/shell/ViewContext';
import { EmptyState, ErrorState, SkeletonRows, Stat, ViewSection } from '@/shell/primitives';
import { Icon } from '@/lib/icons';

type UsageRow = { provider?: string; model?: string; input_tokens?: number; output_tokens?: number; cost?: number; success?: number | boolean; ts?: string };
type UsageEntry = { key: string; provider: string; model: string; requests: number; tokens: number; cost: number; failures: number; lastSeen: string };
type CatalogEntry = { name: string; provider?: string; model?: string };
type Health = { catalog?: CatalogEntry[]; default_provider?: string };
type DefaultResult = { persisted?: boolean; warning?: string };

/** Fold usage rows into one entry per provider/model, busiest first. */
export function aggregateUsage(rows: UsageRow[] | undefined): UsageEntry[] {
  const byKey = new Map<string, UsageEntry>();
  for (const row of Array.isArray(rows) ? rows : []) {
    if (!row || typeof row !== 'object') continue;
    const provider = String(row.provider ?? '') || 'unknown';
    const model = String(row.model ?? '');
    const key = `${provider}\u0000${model}`;
    let entry = byKey.get(key);
    if (!entry) {
      entry = { key, provider, model, requests: 0, tokens: 0, cost: 0, failures: 0, lastSeen: '' };
      byKey.set(key, entry);
    }
    entry.requests += 1;
    entry.tokens += (Number(row.input_tokens) || 0) + (Number(row.output_tokens) || 0);
    entry.cost += Number(row.cost) || 0;
    if (row.success === 0 || row.success === false) entry.failures += 1;
    const ts = String(row.ts ?? '');
    if (ts && ts > entry.lastSeen) entry.lastSeen = ts; // ISO sorts lexically
  }
  return [...byKey.values()].sort((a, b) => b.requests - a.requests || b.tokens - a.tokens);
}

export default function ModelsView() {
  const { toast } = useShell();
  const [setting, setSetting] = useState<string | null>(null);
  const usage = useApi((signal) => get<{ usage?: UsageRow[] }>('/models/usage', { signal }), []);
  // The provider catalog and current default live on /health.
  const health = useApi((signal) => get<Health>('/health', { signal }).catch(() => ({}) as Health), []);

  const entries = useMemo(() => aggregateUsage(usage.data?.usage), [usage.data]);
  const totals = useMemo(
    () => entries.reduce((acc, e) => ({ requests: acc.requests + e.requests, tokens: acc.tokens + e.tokens, cost: acc.cost + e.cost }), { requests: 0, tokens: 0, cost: 0 }),
    [entries],
  );
  const maxRequests = Math.max(...entries.map((e) => e.requests), 1);
  const providers = Array.isArray(health.data?.catalog) ? health.data.catalog.filter((p) => p && p.name) : [];
  const defaultProvider = health.data?.default_provider ?? '';

  async function managePlan(action: 'login' | 'refresh' | 'logout') {
    if (action === 'logout' && !globalThis.confirm?.('Disconnect ChatGPT for all channels? Choose another default to continue chatting.')) return;
    setSetting(action);
    try {
      const result = await post<{ models: string[] }>(`/models/chatgpt/${action}`, {}, {
        headers: { 'X-LEO-Operator': 'chatgpt' },
      });
      health.reload();
      window.dispatchEvent(new Event('leo:models-changed'));
      toast(action === 'logout' ? 'Disconnected' : result.models.length
        ? 'Choose a ChatGPT model under Default model.' : 'No eligible models available.', { kind: 'info' });
    } catch (err) {
      const e = err as { detail?: unknown; message?: string };
      toast(detailText(e.detail) || e.message || 'ChatGPT connection failed.', { kind: 'danger' });
    } finally {
      setSetting(null);
    }
  }

  async function setDefault(name: string) {
    // Confirm before switching: it changes what every next turn runs on.
    if (!globalThis.confirm?.(`Make "${name}" the default model? New messages will use it immediately.`)) return;
    setSetting(name);
    try {
      const result = await post<DefaultResult>('/models/default', { provider: name });
      const warning = result?.warning ? ` (${result.warning})` : '';
      toast(result?.persisted === false ? `Default is now ${name} for this session${warning}` : `Default model set to ${name}`, {
        kind: result?.persisted === false ? 'warning' : 'success',
      });
      usage.reload();
      health.reload();
      window.dispatchEvent(new Event('leo:models-changed'));
    } catch (err) {
      const e = err as { detail?: unknown; message?: string };
      toast(detailText(e?.detail) || e?.message || 'The default model could not be changed.', { kind: 'danger' });
    } finally {
      setSetting(null);
    }
  }

  return (
    <div className="models-view">
      <ViewSection title="ChatGPT plan" description="Selecting a ChatGPT model shares your plan usage across all enabled channels and background tasks. Only connect trusted channels.">
        <div className="card models-default">
          <div className="models-default__current">
            <button type="button" className="btn btn--primary" disabled={setting !== null} onClick={() => void managePlan('login')}>
              {setting === 'login' ? 'Finish sign-in in your browser…' : 'Continue with ChatGPT'}
            </button>
            <button type="button" className="btn btn--secondary" disabled={setting !== null} onClick={() => void managePlan('refresh')}>Refresh models</button>
            <button type="button" className="btn btn--secondary" disabled={setting !== null} onClick={() => void managePlan('logout')}>Disconnect</button>
          </div>
        </div>
      </ViewSection>
      <ViewSection
        title="Default model"
        description={defaultProvider ? undefined : 'The current default is not reported by this API yet. Pick one below to set it.'}
        actions={
          <button type="button" className="btn btn--secondary" onClick={() => { usage.reload(); health.reload(); }} disabled={usage.loading}>
            <Icon name="refresh" /> Refresh
          </button>
        }
      >
        {health.loading && !health.data ? (
          <SkeletonRows rows={2} />
        ) : (
          <div className="card models-default">
            {defaultProvider && (
              <p className="models-default__current">
                <span className="badge badge--success">default</span>
                <span className="models-default__name">{defaultProvider}</span>
                {(() => {
                  const model = providers.find((p) => p.name === defaultProvider)?.model;
                  return model && model !== defaultProvider ? <span className="muted">{model}</span> : null;
                })()}
              </p>
            )}
            {!providers.length ? (
              <p className="card__body">No selectable providers were reported. Usage below still shows what ran.</p>
            ) : (
              <ul className="models-providers">
                {providers.map((provider) => {
                  const isDefault = provider.name === defaultProvider;
                  const label = provider.provider?.startsWith('ChatGPT · ') ? provider.provider : provider.name;
                  const detail = provider.model && provider.model !== label ? provider.model : '';
                  return (
                    <li key={provider.name} className="models-provider">
                      <div className="models-provider__label">
                        <span className="models-provider__name">{label}</span>
                        {detail && <span className="muted">{detail}</span>}
                      </div>
                      <button
                        type="button"
                        className={`btn ${isDefault ? 'btn--secondary' : 'btn--primary'}${setting === provider.name ? ' is-loading' : ''}`}
                        disabled={isDefault || setting !== null}
                        aria-label={isDefault ? `${provider.name} is the default` : `Set ${provider.name} as default`}
                        onClick={() => void setDefault(provider.name)}
                      >
                        {isDefault ? 'Current' : 'Set default'}
                      </button>
                    </li>
                  );
                })}
              </ul>
            )}
          </div>
        )}
      </ViewSection>

      <ViewSection title="Usage">
        <div className="stat-grid models-summary">
          <Stat label="Requests" value={formatCount(totals.requests)} />
          <Stat label="Tokens" value={formatCount(totals.tokens)} />
          <Stat label="Cost" value={formatCost(totals.cost)} />
          <Stat label="Models" value={formatCount(entries.length)} />
        </div>

        {usage.loading && !usage.data ? (
          <SkeletonRows rows={3} />
        ) : usage.error ? (
          <ErrorState title="Usage could not load" message={usage.error.message} onRetry={usage.reload} />
        ) : !entries.length ? (
          <EmptyState icon="models" title="No usage yet" hint="Model calls are recorded here once LEO answers a message." />
        ) : (
          <div className="table-wrap">
            <table className="data-table">
              <caption className="sr-only">Requests per model</caption>
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col">Requests</th>
                  <th scope="col">Tokens</th>
                  <th scope="col">Cost</th>
                  <th scope="col">Last used</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <tr key={entry.key}>
                    <td className="data-table__model">
                      <span className="models-table__provider">{entry.provider}</span>
                      {entry.model && <span className="models-table__name">{entry.model}</span>}
                      <div className="models-share" role="img" aria-label={`${entry.requests} of ${totals.requests} requests`}>
                        <span className="models-share__fill" style={{ width: `${Math.max(2, Math.round((entry.requests / maxRequests) * 100))}%` }} />
                      </div>
                    </td>
                    <td className="num">{formatCount(entry.requests)}</td>
                    <td className="num">{formatCount(entry.tokens)}</td>
                    <td className="num">{formatCost(entry.cost)}</td>
                    <td className="muted">{entry.lastSeen ? relativeTime(entry.lastSeen) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </ViewSection>
    </div>
  );
}
