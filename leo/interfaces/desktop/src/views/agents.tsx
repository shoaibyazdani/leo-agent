/* Agents view: the agent roster, live activity, delegation and per-agent detail.
 *
 * Data flow:
 *   GET  /agents                 -> { agents: [AgentSpec] }
 *   GET  /agent-activity         -> { agents: [activity rows], total, roles, ... }
 *   GET  /agent-activity/summary -> { recent, completed, idle, total, ... }
 *   POST /agents/delegate        -> { success, task_id, error }  (DelegateRequest)
 *
 * Activity and its summary refresh every 10 s (never while the window is
 * hidden); the roster refreshes on demand. Every timer, in-flight request and
 * the open sheet is cleared on unmount. Server-derived text is always a React
 * text child, never HTML. */

import { useCallback, useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { get, post, isAbortError } from '@/lib/api';
import type { Tone } from '@/lib/format';
import { detailText, formatCount, relativeTime, statusTone, truncate } from '@/lib/format';
import { Icon } from '@/lib/icons';
import { useApi } from '@/lib/useApi';
import { Badge, EmptyState, ErrorState, SkeletonRows, Stat, ViewSection } from '@/shell/primitives';
import { GlassButton } from '@/components/liquid-glass';

const REFRESH_MS = 10_000;
const ACTIVITY_LIMIT = 25;

type AgentSpec = {
  id?: string;
  name?: string;
  purpose?: string;
  enabled?: boolean;
  capabilities?: unknown[];
  tool_permissions?: unknown[];
  context_budget?: number;
  task_limit?: number;
  model_preferences?: unknown[];
  [key: string]: unknown;
};

type ActivityRow = {
  status?: string;
  role?: string;
  last_activity_at?: string;
  prompt_excerpt?: string;
  blocker?: string;
  findings?: unknown[];
  fixes?: unknown[];
  [key: string]: unknown;
};

type ActivityList = { agents?: ActivityRow[]; total?: number };
type ActivitySummary = {
  recent?: number;
  completed?: number;
  idle?: number;
  total?: number;
  total_findings?: number;
  total_fixes?: number;
  updated_at?: string;
};

// ---------------------------------------------------------------------------
// Pure helpers (kept outside the component so they stay testable)
// ---------------------------------------------------------------------------

/** "tool_permissions" -> "Tool permissions". */
export function humanize(key: string): string {
  const words = String(key).replace(/[_-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

/** "3 findings" / "1 fix" - the count with the right plural. */
export function plural(count: number, singular: string, pluralForm = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : pluralForm}`;
}

/**
 * Parse the context textarea. An empty value means `{}`; anything that is not
 * a JSON object is an error the form reports next to the field.
 */
export function parseContext(raw: string): { context: Record<string, unknown> } | { error: string } {
  const text = raw.trim();
  if (!text) return { context: {} };
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: 'Context is not valid JSON.' };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { error: 'Context must be a JSON object.' };
  }
  return { context: parsed as Record<string, unknown> };
}

/** The one-line facts under an agent's chips: budget, task limit, models. */
export function agentStats(agent: AgentSpec): string {
  const stats: string[] = [];
  if (agent?.context_budget) stats.push(`context ${formatCount(agent.context_budget)}`);
  if (agent?.task_limit) stats.push(`tasks ${agent.task_limit}`);
  if (Array.isArray(agent?.model_preferences) && agent.model_preferences.length) {
    stats.push(agent.model_preferences.join(', '));
  }
  return stats.join(' · ');
}

// ---------------------------------------------------------------------------
// Activity feed hook: one polling list shared by the panel and the delegate
// sheet (a successful delegation refreshes it quietly).
// ---------------------------------------------------------------------------

function useActivityFeed() {
  const [list, setList] = useState<ActivityList | null>(null);
  const [summary, setSummary] = useState<ActivitySummary | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const quiet = useRef(false);
  const hasContent = useRef(false);

  // One load at a time: a newer load aborts the older one. A quiet refresh
  // keeps the last good list and never flashes the skeleton; a visible load
  // shows it. A failed quiet refresh keeps the list (the next tick retries),
  // a failed visible load shows the error with a retry.
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    const isQuiet = quiet.current && hasContent.current;

    if (!isQuiet) {
      setLoading(true);
      setError(null);
    }

    Promise.all([
      get<ActivityList>(`/agent-activity?limit=${ACTIVITY_LIMIT}`, { signal }),
      get<ActivitySummary>('/agent-activity/summary', { signal }),
    ])
      .then(([nextList, nextSummary]) => {
        if (signal.aborted) return;
        setSummary(nextSummary);
        setList(nextList);
        setError(null);
        setLoading(false);
        hasContent.current = true;
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || signal.aborted || isQuiet) return;
        setError(err instanceof Error ? err : new Error(String(err)));
        setLoading(false);
      });

    return () => controller.abort();
  }, [tick]);

  const reload = useCallback((opts: { quiet?: boolean } = {}) => {
    quiet.current = opts.quiet ?? false;
    setTick((t) => t + 1);
  }, []);

  // The live part: poll, but never while the window is hidden.
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) reload({ quiet: true });
    }, REFRESH_MS);
    return () => clearInterval(timer);
  }, [reload]);

  return { list, summary, error, loading, reload };
}

// ---------------------------------------------------------------------------
// Value rendering: a payload is always readable fields, never a raw JSON blob.
// ---------------------------------------------------------------------------

function ValueView({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') {
    return <span className="ag-kv__empty">None</span>;
  }
  if (typeof value === 'boolean') {
    return <span className={`ag-chip${value ? ' ag-chip--ok' : ''}`}>{value ? 'true' : 'false'}</span>;
  }
  if (typeof value === 'number') return <span className="ag-kv__num">{String(value)}</span>;
  if (typeof value === 'string') {
    // Multi-line strings stay text, but keep their line breaks visible.
    return <span className={/\n/.test(value) ? 'ag-kv__text ag-kv__text--block' : 'ag-kv__text'}>{value}</span>;
  }
  if (Array.isArray(value)) {
    if (!value.length) return <span className="ag-kv__empty">None</span>;
    const allScalar = value.every((item) => item === null || ['string', 'number', 'boolean'].includes(typeof item));
    if (allScalar) {
      return (
        <span className="ag-kv__chips">
          {value.map((item, i) => (
            <span key={i} className="ag-chip">
              {String(item)}
            </span>
          ))}
        </span>
      );
    }
    return (
      <ol className="ag-kv__list">
        {value.map((item, i) => (
          <li key={i}>
            <ValueView value={item} />
          </li>
        ))}
      </ol>
    );
  }
  if (typeof value === 'object') {
    const record = value as Record<string, unknown>;
    if (!Object.keys(record).length) return <span className="ag-kv__empty">None</span>;
    return <KeyValueList record={record} className="ag-kv ag-kv--nested" />;
  }
  return <span className="ag-kv__text">{String(value)}</span>;
}

/** A definition list of every entry in `record`. */
function KeyValueList({ record, className = 'ag-kv' }: { record: Record<string, unknown>; className?: string }) {
  return (
    <dl className={className}>
      {Object.entries(record).map(([key, value]) => (
        <div key={key} className="ag-kv__entry">
          <dt className="ag-kv__key">{humanize(key)}</dt>
          <dd className="ag-kv__value">
            <ValueView value={value} />
          </dd>
        </div>
      ))}
    </dl>
  );
}

// ---------------------------------------------------------------------------
// Activity panel
// ---------------------------------------------------------------------------

function SummaryStrip({ summary }: { summary: ActivitySummary | null }) {
  if (!summary || typeof summary !== 'object') return null;
  return (
    <div className="ag-summary">
      <Stat label="Recent" value={formatCount(summary.recent)} />
      <Stat label="Completed" value={formatCount(summary.completed)} />
      <Stat label="Idle" value={formatCount(summary.idle)} />
      <Stat label="Tracked" value={formatCount(summary.total)} />
      <Stat label="Findings" value={formatCount(summary.total_findings)} />
      <Stat label="Fixes" value={formatCount(summary.total_fixes)} />
    </div>
  );
}

function ActivityItem({ record }: { record: ActivityRow }) {
  const status = String(record?.status || 'idle');
  // 'recent' means activity inside the recent window: treat it like running.
  const tone: Tone = status === 'recent' ? 'warning' : statusTone(status);
  const running = status === 'recent';
  const findings = Array.isArray(record?.findings) ? record.findings.length : 0;
  const fixes = Array.isArray(record?.fixes) ? record.fixes.length : 0;

  return (
    <li className="ag-activity__row">
      <span className="ag-activity__meta">
        {record?.role && <span className="ag-activity__role">{String(record.role)}</span>}
        <span className="ag-activity__status">
          <span className="status-dot" data-tone={tone} data-pulse={running || undefined}>
            <span className="status-dot__dot" aria-hidden />
          </span>
          <span className="ag-activity__status-label">{status}</span>
        </span>
        {record?.last_activity_at && (
          <time className="ag-activity__time" dateTime={String(record.last_activity_at)}>
            {relativeTime(record.last_activity_at)}
          </time>
        )}
        {findings > 0 && <span className="ag-activity__stat">{plural(findings, 'finding')}</span>}
        {fixes > 0 && <span className="ag-activity__stat">{plural(fixes, 'fix', 'fixes')}</span>}
      </span>
      {record?.prompt_excerpt && <p className="ag-activity__excerpt">{truncate(record.prompt_excerpt, 160)}</p>}
      {record?.blocker && <p className="ag-activity__blocker">{`Blocked: ${String(record.blocker)}`}</p>}
    </li>
  );
}

function ActivityPanel({ feed }: { feed: ReturnType<typeof useActivityFeed> }) {
  const { list, summary, error, loading, reload } = feed;
  const rows = Array.isArray(list?.agents) ? list.agents : [];

  return (
    <ViewSection title="Activity" description="Refreshes every 10 s">
      <SummaryStrip summary={summary} />
      <div className="ag-activity-host" aria-busy={loading || undefined}>
        {loading ? (
          <SkeletonRows rows={3} />
        ) : error ? (
          <ErrorState title="Activity could not load" message={error.message} onRetry={() => reload()} />
        ) : !rows.length ? (
          <EmptyState icon="agents" title="No agent activity yet" hint="Runs appear here while agents work." />
        ) : (
          <>
            <ul className="ag-activity">
              {rows.map((record, i) => (
                <ActivityItem key={`${record?.role ?? ''}-${i}`} record={record} />
              ))}
            </ul>
            <p className="ag-activity__foot">
              {`${formatCount(list?.total ?? rows.length)} tracked · updated ${relativeTime(summary?.updated_at || Date.now())}`}
            </p>
          </>
        )}
      </div>
    </ViewSection>
  );
}

// ---------------------------------------------------------------------------
// Delegate sheet
// ---------------------------------------------------------------------------

const FOCUSABLE = 'button:not(:disabled), input, select, textarea, [tabindex]:not([tabindex="-1"])';

function DelegateSheet({ agents, prefillAgentId, onClose, onDelegated }: {
  agents: AgentSpec[];
  prefillAgentId: string;
  onClose: () => void;
  onDelegated: () => void;
}) {
  const [objective, setObjective] = useState('');
  const [agentId, setAgentId] = useState(prefillAgentId);
  const [contextText, setContextText] = useState('{}');
  const [verify, setVerify] = useState(true);
  const [error, setError] = useState('');
  const [outcome, setOutcome] = useState<{ text: string; bad: boolean } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const formRef = useRef<HTMLFormElement>(null);
  const objectiveRef = useRef<HTMLTextAreaElement>(null);
  const contextRef = useRef<HTMLTextAreaElement>(null);
  const previouslyFocused = useRef<HTMLElement | null>(null);
  // The delegate request of this sheet; closing the sheet aborts it.
  const request = useRef<AbortController | null>(null);

  // Focus the objective on open; restore the opener's focus on close.
  useEffect(() => {
    previouslyFocused.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    objectiveRef.current?.focus();
    return () => {
      request.current?.abort();
      // A detached opener (the row was reloaded away) cannot take focus back.
      if (previouslyFocused.current?.isConnected) previouslyFocused.current.focus();
    };
  }, []);

  // Escape closes; Tab cycles inside the sheet, never behind the scrim.
  useEffect(() => {
    const onKeydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key !== 'Tab' || !formRef.current) return;
      const focusables = [...formRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)].filter(
        (node) => !node.hidden && node.offsetParent !== null,
      );
      if (!focusables.length) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', onKeydown);
    return () => document.removeEventListener('keydown', onKeydown);
  }, [onClose]);

  async function submit(event: FormEvent) {
    event.preventDefault();
    // Enter in a field submits even when the button is disabled: guard here.
    if (submitting) return;
    setError('');
    setOutcome(null);

    const text = objective.trim();
    if (!text) {
      setError('Describe the objective before delegating.');
      objectiveRef.current?.focus();
      return;
    }

    // Context is a JSON object; parse it here so a typo is caught before the
    // request and reported next to the field.
    const parsed = parseContext(contextText);
    if ('error' in parsed) {
      setError(parsed.error);
      contextRef.current?.focus();
      return;
    }

    // Exactly the DelegateRequest fields: objective, agent_id?, context, verify.
    const body: { objective: string; context: Record<string, unknown>; verify: boolean; agent_id?: string } = {
      objective: text,
      context: parsed.context,
      verify,
    };
    if (agentId) body.agent_id = agentId;

    const controller = new AbortController();
    request.current = controller;
    setSubmitting(true);
    try {
      const response = await post<{ success?: boolean; task_id?: string; error?: string }>('/agents/delegate', body, { signal: controller.signal });
      if (controller.signal.aborted) return;
      const success = response?.success === true;
      setOutcome({
        text: success
          ? `Delegated${response?.task_id ? ` as task ${response.task_id}` : ''}.`
          : `The delegation finished without success${response?.error ? `: ${response.error}` : '.'}`,
        bad: !success,
      });
      onDelegated();
    } catch (err) {
      if (controller.signal.aborted) return;
      const e = err as { detail?: unknown; message?: string };
      setError(detailText(e?.detail) || e?.message || 'The task could not be delegated.');
    } finally {
      if (!controller.signal.aborted) setSubmitting(false);
    }
  }

  return (
    <>
      <div className="sheet-scrim" onClick={onClose} />
      <form
        ref={formRef}
        className="sheet sheet--agents pop"
        role="dialog"
        aria-modal="true"
        aria-labelledby="agents-delegate-title"
        noValidate
        onSubmit={(event) => void submit(event)}
      >
        <h2 className="sheet__title" id="agents-delegate-title">
          Delegate a task
        </h2>

        <label className="ag-field">
          <span className="ag-field__label">Objective</span>
          <textarea
            ref={objectiveRef}
            className="field"
            rows={4}
            aria-label="Objective"
            placeholder="What should the agent accomplish?"
            maxLength={8000}
            value={objective}
            onChange={(event) => setObjective(event.target.value)}
          />
        </label>

        <label className="ag-field">
          <span className="ag-field__label">Agent</span>
          <select className="field" aria-label="Agent" value={agentId} onChange={(event) => setAgentId(event.target.value)}>
            <option value="">Automatic (router chooses)</option>
            {agents.map((agent) => (
              <option key={agent.id} value={agent.id}>
                {agent.name && agent.name !== agent.id ? `${agent.name} (${agent.id})` : agent.id}
              </option>
            ))}
          </select>
        </label>

        <label className="ag-field">
          <span className="ag-field__label">Context (JSON object)</span>
          <textarea
            ref={contextRef}
            className="field ag-mono"
            rows={3}
            aria-label="Context (JSON object)"
            placeholder='{ "key": "value" }'
            spellCheck={false}
            value={contextText}
            onChange={(event) => setContextText(event.target.value)}
          />
        </label>

        <label className="ag-check">
          <input type="checkbox" checked={verify} onChange={(event) => setVerify(event.target.checked)} />
          <span>Verify the result before reporting success</span>
        </label>

        {error && (
          <p className="ag-sheet__error" role="alert">
            {error}
          </p>
        )}
        {/* The live region stays mounted: screen readers announce a change
            inside it, not a region that appears already filled. */}
        <p className={`ag-sheet__outcome${outcome?.bad ? ' ag-sheet__outcome--bad' : ''}`} role="status" aria-live="polite" hidden={!outcome}>
          {outcome?.text}
        </p>

        <div className="sheet__actions">
          <button type="button" className="btn btn--secondary" onClick={onClose}>
            Close
          </button>
          <button type="submit" className={`btn btn--primary${submitting ? ' is-loading' : ''}`} disabled={submitting}>
            Delegate
          </button>
        </div>
      </form>
    </>
  );
}

// ---------------------------------------------------------------------------
// Agent card + detail
// ---------------------------------------------------------------------------

function AgentCard({ agent, selected, onSelect }: { agent: AgentSpec; selected: boolean; onSelect: () => void }) {
  const enabled = agent?.enabled !== false;
  const capabilities = Array.isArray(agent?.capabilities) ? agent.capabilities : [];
  const permissions = Array.isArray(agent?.tool_permissions) ? agent.tool_permissions : [];
  const stats = agentStats(agent);

  return (
    <button type="button" className="card ag-card" aria-pressed={selected} onClick={onSelect}>
      <span className="ag-card__head">
        <span className="ag-card__name">{agent?.name || agent?.id || 'Unnamed agent'}</span>
        <Badge tone={enabled ? 'success' : 'neutral'}>{enabled ? 'active' : 'disabled'}</Badge>
      </span>
      {agent?.purpose && <span className="ag-card__purpose">{agent.purpose}</span>}
      {(capabilities.length > 0 || permissions.length > 0) && (
        <span className="ag-card__chips">
          {capabilities.map((capability, i) => (
            <span key={`c-${i}`} className="ag-chip">
              {String(capability)}
            </span>
          ))}
          {permissions.map((permission, i) => (
            <span key={`p-${i}`} className="ag-chip ag-chip--perm">
              {String(permission)}
            </span>
          ))}
        </span>
      )}
      {stats && <span className="ag-card__stats">{stats}</span>}
    </button>
  );
}

function AgentDetail({ agent, onClose, onDelegate }: { agent: AgentSpec; onClose: () => void; onDelegate: () => void }) {
  return (
    <aside className="ag-detail" aria-label="Agent details">
      <div className="ag-detail__head">
        <div className="ag-detail__titles">
          <h3 className="ag-detail__title">{agent.name || agent.id}</h3>
          {agent.name && agent.id && <p className="ag-detail__id">{agent.id}</p>}
        </div>
        <button type="button" className="icon-btn" aria-label="Close agent details" onClick={onClose}>
          <Icon name="close" />
        </button>
      </div>
      <KeyValueList record={agent} />
      <button type="button" className="btn btn--secondary" onClick={onDelegate}>
        <Icon name="send" /> Delegate to this agent
      </button>
    </aside>
  );
}

// ---------------------------------------------------------------------------
// View
// ---------------------------------------------------------------------------

export default function AgentsView() {
  const roster = useApi((signal) => get<{ agents?: AgentSpec[] }>('/agents', { signal }), []);
  const feed = useActivityFeed();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [sheet, setSheet] = useState<{ prefill: string } | null>(null);
  const agents: AgentSpec[] = Array.isArray(roster.data?.agents) ? roster.data.agents : [];
  const selected = agents.find((item) => item?.id === selectedId) ?? null;

  const openSheet = (prefill = '') => setSheet({ prefill });

  return (
    <div className="agents-view">
      <div className="ag-toolbar">
        <button
          type="button"
          className="icon-btn"
          aria-label="Refresh agents and activity"
          onClick={() => {
            roster.reload();
            feed.reload();
          }}
          disabled={roster.loading}
        >
          <Icon name="refresh" />
        </button>
        <GlassButton size="sm" icon={<Icon name="send" />} onClick={() => openSheet(selectedId ?? '')}>
          Delegate
        </GlassButton>
      </div>

      <ActivityPanel feed={feed} />

      <div className="ag-body">
        <section className="ag-roster" aria-labelledby="ag-roster-title">
          <h3 className="ag-panel__title" id="ag-roster-title">
            Roster
          </h3>
          <div className="ag-grid" aria-busy={roster.loading || undefined}>
            {roster.loading && !roster.data ? (
              Array.from({ length: 3 }, (_, i) => (
                <div key={i} className="card ag-skeleton" aria-hidden>
                  <div className="skeleton skeleton--text ag-skeleton__title" />
                  <div className="skeleton skeleton--text" />
                  <div className="skeleton skeleton--text ag-skeleton__short" />
                </div>
              ))
            ) : roster.error ? (
              <ErrorState title="Agents could not load" message={roster.error.message} onRetry={roster.reload} />
            ) : !agents.length ? (
              <EmptyState icon="agents" title="No agents registered" hint="Agents appear here once the registry has entries." />
            ) : (
              agents.map((agent, i) => (
                <AgentCard
                  key={agent?.id ?? i}
                  agent={agent}
                  selected={selectedId === (agent?.id ?? null)}
                  onSelect={() => setSelectedId(agent?.id ?? null)}
                />
              ))
            )}
          </div>
        </section>

        {selected && (
          <AgentDetail agent={selected} onClose={() => setSelectedId(null)} onDelegate={() => openSheet(selected.id ?? '')} />
        )}
      </div>

      {sheet && (
        <DelegateSheet
          agents={agents}
          prefillAgentId={sheet.prefill}
          onClose={() => setSheet(null)}
          onDelegated={() => {
            // New activity should show up in the panel immediately.
            feed.reload({ quiet: true });
          }}
        />
      )}
    </div>
  );
}
