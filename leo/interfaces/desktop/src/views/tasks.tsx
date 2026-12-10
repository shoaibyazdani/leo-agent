/* Tasks view: master/detail over the durable task engine.
 *
 *   GET  /tasks[?status=]      list + status filter chips
 *   GET  /tasks/{id}          detail: plan, timeline from `history`
 *   POST /tasks               create (objective, plan lines, deps, owner)
 *   POST /tasks/{id}/run      run now -> {success, task}
 *   POST /tasks/{id}/cancel   confirm first -> {cancelled}
 *
 * Server-derived strings (objective, plan steps, history notes, results) are
 * React text children: data, never markup. The task contract is
 * leo/contracts.py TaskRecord. */

import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { get, post } from '@/lib/api';
import { relativeTime, statusTone, truncate, type Tone } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { Icon } from '@/lib/icons';
import { Badge, EmptyState, ErrorState, SkeletonRows } from '@/shell/primitives';
import { GlassButton, GlassTabs } from '@/components/liquid-glass';

type HistoryEntry = { event?: string; at?: string; from?: string; to?: string; note?: string; error?: string; attempt?: unknown };
type Task = {
  id?: string;
  objective?: string;
  status?: string;
  plan?: string[];
  current_step?: number;
  history?: HistoryEntry[];
  dependencies?: string[];
  result?: unknown;
  errors?: string[];
  owner_agent?: string | null;
  created_at?: string;
  updated_at?: string;
  completed_at?: string | null;
};
type TaskList = { tasks?: Task[] };
type RunResult = { success?: boolean; task?: Task };
type CancelResult = { cancelled?: boolean };
type Notice = { kind: 'success' | 'danger' | 'info'; text: string };
type CreateBody = { objective: string; plan?: string[]; dependencies?: string[]; owner_agent?: string };
type CreateOutcome = { ok: true; task: Task } | { ok: false; message: string };

// Chip values are exactly the TaskStatus enum the API validates, so a chip
// can never produce a 400 "unknown task status".
const STATUSES = [
  'created', 'planning', 'ready', 'running', 'waiting',
  'blocked', 'verifying', 'completed', 'failed', 'cancelled',
] as const;
const TERMINAL = new Set<string>(['completed', 'failed', 'cancelled']);

/** One row of the status filter: the chip value, '' meaning all. */
const FILTER_OPTIONS: readonly { value: string; label: string }[] = [
  { value: '', label: 'All' },
  ...STATUSES.map((status) => ({ value: status as string, label: status })),
];

const errorText = (err: unknown, fallback: string) => (err instanceof Error && err.message ? err.message : fallback);
const badgeTone = (status: string): Tone => statusTone(status);

/** Split a textarea into trimmed, non-empty lines (plan steps). */
export function splitLines(raw: string): string[] {
  return String(raw || '')
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);
}

/** Split a comma-separated field into trimmed, non-empty items (task ids). */
export function splitComma(raw: string): string[] {
  return String(raw || '')
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean);
}

/** The create-task payload: optional parts are only sent when they have content. */
export function buildCreateBody({ objective, plan, dependencies, owner }: { objective: string; plan: string; dependencies: string; owner: string }): CreateBody | null {
  const value = objective.trim();
  if (!value) return null;
  const body: CreateBody = { objective: value };
  const planLines = splitLines(plan);
  const deps = splitComma(dependencies);
  if (planLines.length) body.plan = planLines;
  if (deps.length) body.dependencies = deps;
  const agent = owner.trim();
  if (agent) body.owner_agent = agent;
  return body;
}

// History entries are engine records: name the event in words, then any
// human-meaningful detail. Unknown keys are ignored rather than dumped.
export function describeHistory(entry: HistoryEntry | null | undefined): string {
  const event = String(entry?.event || 'event');
  const notes: string[] = [];
  if (entry?.from && entry?.to) notes.push(`${entry.from} → ${entry.to}`);
  else if (entry?.to) notes.push(String(entry.to));
  if (entry?.note) notes.push(String(entry.note));
  if (entry?.error) notes.push(String(entry.error));
  if (entry?.attempt !== undefined) notes.push(`attempt ${entry.attempt}`);
  return notes.length ? `${event}: ${notes.join(' · ')}` : event;
}

/** Result may be a string, object or list: readable text, never markup. */
export function formatResult(value: unknown): string {
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** The meta line under a list row's objective. */
export function rowMeta(task: Task): string {
  const parts: string[] = [];
  if (task.owner_agent) parts.push(`owner ${task.owner_agent}`);
  parts.push(`created ${relativeTime(task.created_at)}`);
  if (task.updated_at && task.updated_at !== task.created_at) parts.push(`updated ${relativeTime(task.updated_at)}`);
  return parts.join(' · ');
}

/** The meta line under the detail header's objective. */
export function detailMeta(task: Task): string {
  const parts = [`id ${task.id}`];
  if (task.owner_agent) parts.push(`owner ${task.owner_agent}`);
  parts.push(`created ${relativeTime(task.created_at)}`);
  parts.push(`updated ${relativeTime(task.updated_at)}`);
  if (task.completed_at) parts.push(`completed ${relativeTime(task.completed_at)}`);
  return parts.join(' · ');
}

/** Where a plan step stands: done, the current one, or still ahead. */
export function planStepState(index: number, currentStep: number, terminal: boolean): 'done' | 'current' | 'todo' {
  if (index < currentStep) return 'done';
  if (index === currentStep && !terminal) return 'current';
  return 'todo';
}

/* ------------------------------------------------------------------ view */

export default function TasksView() {
  const [filter, setFilter] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<Task | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<Error | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [sheet, setSheet] = useState<'create' | 'confirm' | null>(null);
  // A run/cancel finishing after the view unmounted must not touch state.
  const mounted = useRef(true);
  // Only the latest detail request may write: a newer selection bumps it.
  const detailSeq = useRef(0);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const list = useApi((signal) => get<TaskList>(filter ? `/tasks?status=${encodeURIComponent(filter)}` : '/tasks', { signal }), [filter]);
  const tasks = useMemo(() => (Array.isArray(list.data?.tasks) ? list.data.tasks : []), [list.data]);

  // Drop a selection the list no longer contains (e.g. after a filter change
  // or a run that changed its status) instead of showing a detached detail.
  useEffect(() => {
    if (!list.data || !selectedId) return;
    if (tasks.some((task) => task.id === selectedId)) return;
    detailSeq.current += 1; // a late detail response for it is ignored
    setSelectedId(null);
    setDetail(null);
    setDetailLoading(false);
    setDetailError(null);
  }, [list.data, tasks, selectedId]);

  const loadDetail = useCallback(async (id: string) => {
    const seq = (detailSeq.current += 1);
    setDetailLoading(true);
    setDetailError(null);
    try {
      const task = await get<Task>(`/tasks/${encodeURIComponent(id)}`);
      if (!mounted.current || seq !== detailSeq.current) return;
      setDetail(task);
    } catch (err) {
      if (!mounted.current || seq !== detailSeq.current) return;
      setDetailError(err instanceof Error ? err : new Error(String(err)));
    } finally {
      if (mounted.current && seq === detailSeq.current) setDetailLoading(false);
    }
  }, []);

  const select = useCallback(
    (id: string) => {
      if (id === selectedId) return;
      setSelectedId(id);
      setDetail(null);
      setNotice(null);
      void loadDetail(id);
    },
    [loadDetail, selectedId],
  );

  async function runTask(task: Task) {
    if (busyId || !task.id) return;
    const id = task.id;
    setBusyId(id);
    setNotice(null);
    try {
      const result = await post<RunResult>(`/tasks/${encodeURIComponent(id)}/run`, {});
      if (!mounted.current) return;
      const ok = result?.success === true;
      setNotice({
        kind: ok ? 'success' : 'danger',
        text: ok
          ? `Task ${id} finished successfully.`
          : `Task ${id} finished without success (${result?.task?.status || 'unknown status'}).`,
      });
      if (result?.task) setDetail(result.task);
    } catch (err) {
      if (!mounted.current) return;
      setNotice({ kind: 'danger', text: `Run failed. ${errorText(err, 'Unknown error.')}` });
    } finally {
      if (!mounted.current) return;
      setBusyId(null);
      list.reload();
    }
  }

  function requestCancel() {
    setSheet('confirm');
  }

  async function cancelTask(task: Task) {
    setSheet(null);
    if (busyId || !task.id) return;
    const id = task.id;
    setBusyId(id);
    setNotice(null);
    try {
      const result = await post<CancelResult>(`/tasks/${encodeURIComponent(id)}/cancel`, {});
      if (!mounted.current) return;
      setNotice(
        result?.cancelled
          ? { kind: 'info', text: `Cancellation recorded for ${id}.` }
          : { kind: 'info', text: 'The task did not accept cancellation.' },
      );
    } catch (err) {
      if (!mounted.current) return;
      setNotice({ kind: 'danger', text: `Cancel failed. ${errorText(err, 'Unknown error.')}` });
    } finally {
      if (!mounted.current) return;
      setBusyId(null);
      void loadDetail(id);
      list.reload();
    }
  }

  async function createTask(body: CreateBody): Promise<CreateOutcome> {
    try {
      const created = await post<Task>('/tasks', body);
      if (!mounted.current) return { ok: false, message: 'The view was closed.' };
      setSheet(null);
      list.reload();
      if (created?.id) select(created.id);
      return { ok: true, task: created };
    } catch (err) {
      return { ok: false, message: errorText(err, 'The task could not be created.') };
    }
  }

  return (
    <div className="tasks-view">
      <div className="tasks-toolbar">
        <FilterChips value={filter} onChange={setFilter} />
        <span className="tasks-toolbar__spacer" />
        <button type="button" className="btn btn--secondary" onClick={list.reload} disabled={list.loading}>
          <Icon name="refresh" /> Refresh
        </button>
        <GlassButton size="sm" icon={<Icon name="plus" />} iconPosition="start" onClick={() => setSheet('create')}>
          New task
        </GlassButton>
      </div>

      <NoticeBar notice={notice} />

      <div className="tasks-grid">
        <TaskListPane tasks={tasks} selectedId={selectedId} loading={list.loading} error={list.error} filter={filter} onRetry={list.reload} onSelect={select} />

        <TaskDetailPane
          selectedId={selectedId}
          task={detail}
          loading={detailLoading}
          error={detailError}
          busyId={busyId}
          onRetry={() => selectedId && void loadDetail(selectedId)}
          onRun={runTask}
          onCancel={requestCancel}
        />
      </div>

      {sheet === 'create' && <CreateTaskSheet onClose={() => setSheet(null)} onCreate={createTask} />}
      {sheet === 'confirm' && detail?.id && (
        <ConfirmSheet
          title="Cancel this task?"
          message={`Task ${detail.id} will be asked to stop. Cancellation is recorded and cannot be undone.`}
          confirmLabel="Cancel task"
          onClose={() => setSheet(null)}
          onConfirm={() => void cancelTask(detail)}
        />
      )}
    </div>
  );
}

// The chip row: a segmented control whose options are fixed, so the generic
// is the option value type. It scrolls sideways rather than wrapping.
const FILTER_TABS = FILTER_OPTIONS.map((option) => ({ value: option.value, label: option.label }));

function FilterChips({ value, onChange }: { value: string; onChange: (next: string) => void }) {
  return <GlassTabs aria-label="Filter by status" className="tasks-filters" value={value} onValueChange={onChange} options={FILTER_TABS} size="sm" />;
}

function NoticeBar({ notice }: { notice: Notice | null }) {
  // role=status is always in the tree so a new notice is announced; the
  // element is empty while there is nothing to say.
  return (
    <div className={`tasks-notice${notice ? ` tasks-notice--${notice.kind}` : ''}`} role="status" aria-live="polite">
      {notice?.text}
    </div>
  );
}

function TaskListPane({ tasks, selectedId, loading, error, filter, onRetry, onSelect }: {
  tasks: Task[];
  selectedId: string | null;
  loading: boolean;
  error: Error | null;
  filter: string;
  onRetry: () => void;
  onSelect: (id: string) => void;
}) {
  return (
    <section className="tasks-pane tasks-list-pane" aria-label="Tasks">
      <div className="tasks-list" role="listbox" aria-label="Tasks" aria-busy={loading || undefined}>
        {loading ? (
          <SkeletonRows rows={5} />
        ) : error ? (
          <ErrorState title="Could not load" message={error.message} onRetry={onRetry} />
        ) : !tasks.length ? (
          <EmptyState
            icon="tasks"
            title={filter ? `No ${filter} tasks` : 'No tasks yet'}
            hint={filter ? 'Clear the filter to see every task.' : 'Create a task with an objective to start durable execution.'}
          />
        ) : (
          tasks.map((task) => (
            <TaskRow key={task.id} task={task} selected={task.id === selectedId} onSelect={onSelect} />
          ))
        )}
      </div>
    </section>
  );
}

function TaskRow({ task, selected, onSelect }: { task: Task; selected: boolean; onSelect: (id: string) => void }) {
  // Rows keep the old option role (divs, not buttons): Enter/Space selects,
  // exactly as role=option expects.
  const id = String(task.id ?? '');
  const status = String(task.status ?? 'unknown');
  return (
    <div
      className={`tasks-row${selected ? ' is-selected' : ''}`}
      role="option"
      tabIndex={0}
      aria-selected={selected}
      onClick={() => onSelect(id)}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          onSelect(id);
        }
      }}
    >
      <div className="tasks-row__main">
        <span className="tasks-row__objective">{truncate(task.objective || '(no objective)', 120)}</span>
        <span className="tasks-row__meta">{rowMeta(task)}</span>
      </div>
      <Badge tone={badgeTone(status)}>{status}</Badge>
    </div>
  );
}

function TaskDetailPane({ selectedId, task, loading, error, busyId, onRetry, onRun, onCancel }: {
  selectedId: string | null;
  task: Task | null;
  loading: boolean;
  error: Error | null;
  busyId: string | null;
  onRetry: () => void;
  onRun: (task: Task) => void;
  onCancel: () => void;
}) {
  const titleId = useId();
  return (
    <section className="tasks-pane tasks-detail-pane" aria-label="Task detail" aria-busy={(selectedId && loading) || undefined}>
      {!selectedId ? (
        <EmptyState icon="tasks" title="No task selected" hint="Pick a task to see its plan and timeline." />
      ) : loading ? (
        <div className="tasks-detail-skeleton" aria-hidden>
          {[60, 90, 80, 40].map((width) => (
            <div key={width} className="skeleton skeleton--text" style={{ width: `${width}%` }} />
          ))}
        </div>
      ) : error ? (
        <ErrorState title="Could not load" message={error.message} onRetry={onRetry} />
      ) : task ? (
        <TaskDetail key={task.id ?? 'detail'} task={task} busy={busyId === task.id} titleId={titleId} onRun={onRun} onCancel={onCancel} />
      ) : null}
    </section>
  );
}

function TaskDetail({ task, busy, titleId, onRun, onCancel }: { task: Task; busy: boolean; titleId: string; onRun: (task: Task) => void; onCancel: () => void }) {
  const status = String(task.status ?? 'unknown');
  const terminal = TERMINAL.has(status);
  const plan = Array.isArray(task.plan) ? task.plan : [];
  const history = Array.isArray(task.history) ? task.history : [];
  const currentStep = task.current_step || 0;

  return (
    <div aria-labelledby={titleId}>
      <header className="tasks-detail-header">
        <div className="tasks-detail-title-row">
          <h2 className="tasks-detail-title" id={titleId}>
            {task.objective || '(no objective)'}
          </h2>
          <Badge tone={badgeTone(status)}>{status}</Badge>
        </div>
        <p className="tasks-detail-meta">{detailMeta(task)}</p>
        <div className="tasks-detail-actions">
          <button
            type="button"
            className={`btn btn--primary${busy ? ' is-loading' : ''}`}
            disabled={busy || terminal}
            title={terminal ? 'A finished task cannot be run again.' : undefined}
            onClick={() => onRun(task)}
          >
            Run
          </button>
          <button
            type="button"
            className={`btn btn--danger${busy ? ' is-loading' : ''}`}
            disabled={busy || terminal}
            title={terminal ? 'A finished task cannot be cancelled.' : undefined}
            onClick={onCancel}
          >
            Cancel
          </button>
        </div>
      </header>

      <DetailSection title="Plan">
        {plan.length ? (
          <ol className="tasks-plan">
            {plan.map((step, index) => {
              const state = planStepState(index, currentStep, terminal);
              return (
                <li key={index} className={`tasks-plan-step${state === 'done' ? ' is-done' : state === 'current' ? ' is-current' : ''}`}>
                  <span className="tasks-plan-marker" aria-hidden />
                  <span>{String(step)}</span>
                </li>
              );
            })}
          </ol>
        ) : (
          <Hint>No plan steps were recorded.</Hint>
        )}
      </DetailSection>

      <DetailSection title="Timeline">
        {history.length ? (
          <ol className="tasks-timeline">
            {/* Newest last, matching how the engine appends. */}
            {history.map((entry, index) => (
              <li key={index} className="tasks-timeline-item">
                <span className="tasks-timeline-dot" aria-hidden />
                <div className="tasks-timeline-body">
                  <span className="tasks-timeline-label">{describeHistory(entry)}</span>
                  <span className="tasks-timeline-time">{relativeTime(entry?.at)}</span>
                </div>
              </li>
            ))}
          </ol>
        ) : (
          <Hint>No history has been recorded yet.</Hint>
        )}
      </DetailSection>

      {task.result !== null && task.result !== undefined && (
        <DetailSection title="Result">
          <pre className="tasks-result">{formatResult(task.result)}</pre>
        </DetailSection>
      )}

      {Array.isArray(task.errors) && task.errors.length > 0 && (
        <DetailSection title="Errors">
          <ul className="tasks-errors">
            {task.errors.map((message, index) => (
              <li key={index}>{String(message)}</li>
            ))}
          </ul>
        </DetailSection>
      )}

      {Array.isArray(task.dependencies) && task.dependencies.length > 0 && (
        <DetailSection title="Dependencies">
          <ul className="tasks-deps">
            {task.dependencies.map((dep, index) => (
              <li key={index}>{String(dep)}</li>
            ))}
          </ul>
        </DetailSection>
      )}
    </div>
  );
}

function DetailSection({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="tasks-section" aria-label={title}>
      <h3 className="tasks-section-title">{title}</h3>
      {children}
    </section>
  );
}

function Hint({ children }: { children: ReactNode }) {
  return <p className="tasks-hint">{children}</p>;
}

/* --------------------------------------------------------------- sheets */

/**
 * The shared modal frame: scrim + sheet, Esc and a scrim click close it,
 * focus moves in and returns to where it was on close. The markup is always
 * mounted; `open` only toggles it, so focus handling runs on the change.
 */
function Sheet({ open, title, onClose, initialFocus, children }: { open: boolean; title: string; onClose: () => void; initialFocus?: React.RefObject<HTMLElement | null>; children: ReactNode }) {
  const sheetRef = useRef<HTMLDivElement>(null);
  const previousFocus = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  useEffect(() => {
    if (!open) return;
    previousFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCloseRef.current();
      }
    };
    document.addEventListener('keydown', onKey);
    // Move focus into the sheet: the requested control, else the first one.
    const requested = initialFocus?.current;
    const first = sheetRef.current?.querySelector<HTMLElement>('button, input, textarea, [tabindex]:not([tabindex="-1"])');
    (requested ?? first)?.focus();
    return () => {
      document.removeEventListener('keydown', onKey);
      previousFocus.current?.focus();
    };
  }, [open, initialFocus]);
  return (
    <div className="tasks-sheet-host">
      <div className="sheet-scrim" onClick={onClose} aria-hidden />
      {/* Never pass the MouseEvent as `reason`: a truthy value would read as a confirm. */}
      <div ref={sheetRef} className="sheet pop tasks-sheet" role="dialog" aria-modal="true" aria-label={title}>
        <h2 className="sheet__title">{title}</h2>
        {children}
      </div>
    </div>
  );
}

function CreateTaskSheet({ onClose, onCreate }: { onClose: () => void; onCreate: (body: CreateBody) => Promise<CreateOutcome> }) {
  const [objective, setObjective] = useState('');
  const [plan, setPlan] = useState('');
  const [dependencies, setDependencies] = useState('');
  const [owner, setOwner] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const objectiveRef = useRef<HTMLTextAreaElement>(null);
  const ids = { objective: useId(), plan: useId(), dependencies: useId(), owner: useId(), error: useId() };

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError('');
    const body = buildCreateBody({ objective, plan, dependencies, owner });
    if (!body) {
      setError('An objective is required.');
      objectiveRef.current?.focus();
      return;
    }
    setSubmitting(true);
    const outcome = await onCreate(body);
    if (!outcome.ok) {
      setError(outcome.message);
      setSubmitting(false);
    }
  }

  return (
    <Sheet open title="New task" onClose={onClose} initialFocus={objectiveRef}>
      <form className="tasks-form" noValidate onSubmit={(event) => void onSubmit(event)}>
        <div className="tasks-field">
          <label className="tasks-label" htmlFor={ids.objective}>Objective</label>
          <textarea
            id={ids.objective}
            ref={objectiveRef}
            className="field"
            rows={3}
            required
            placeholder="What should LEO accomplish?"
            value={objective}
            aria-invalid={error === 'An objective is required.' || undefined}
            aria-describedby={error ? ids.error : undefined}
            onChange={(event) => setObjective(event.target.value)}
          />
        </div>
        <div className="tasks-field">
          <label className="tasks-label" htmlFor={ids.plan}>Plan steps (one per line, optional)</label>
          <textarea
            id={ids.plan}
            className="field"
            rows={4}
            placeholder={'Inspect the repository\nWrite the change\nRun the tests'}
            value={plan}
            onChange={(event) => setPlan(event.target.value)}
          />
        </div>
        <div className="tasks-field">
          <label className="tasks-label" htmlFor={ids.dependencies}>Dependencies (comma-separated task ids, optional)</label>
          <input
            id={ids.dependencies}
            className="field"
            type="text"
            placeholder="task_abc123, task_def456"
            value={dependencies}
            onChange={(event) => setDependencies(event.target.value)}
          />
        </div>
        <div className="tasks-field">
          <label className="tasks-label" htmlFor={ids.owner}>Owner agent (optional)</label>
          <input
            id={ids.owner}
            className="field"
            type="text"
            placeholder="e.g. reviewer"
            value={owner}
            onChange={(event) => setOwner(event.target.value)}
          />
        </div>
        {error && (
          <p className="tasks-form-error" role="alert" id={ids.error}>
            {error}
          </p>
        )}
        <div className="sheet__actions">
          <button type="button" className="btn btn--plain" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className={`btn btn--primary${submitting ? ' is-loading' : ''}`} disabled={submitting}>
            Create task
          </button>
        </div>
      </form>
    </Sheet>
  );
}

function ConfirmSheet({ title, message, confirmLabel, onClose, onConfirm }: { title: string; message: string; confirmLabel: string; onClose: () => void; onConfirm: () => void }) {
  const confirmRef = useRef<HTMLButtonElement>(null);
  return (
    <Sheet open title={title} onClose={onClose} initialFocus={confirmRef}>
      <p className="tasks-confirm-text">{message}</p>
      <div className="sheet__actions">
        <button type="button" className="btn btn--plain" onClick={onClose}>
          Keep task
        </button>
        <button ref={confirmRef} type="button" className="btn btn--danger" onClick={onConfirm}>
          {confirmLabel}
        </button>
      </div>
    </Sheet>
  );
}
