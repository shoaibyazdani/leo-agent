import { ChatImage } from '@/components/ChatImage';
/* Chat view: conversation sidebar + streaming thread + composer.
 *
 * Data flow:
 *   sidebar     GET /conversations, GET /conversations/{id}
 *   turn        POST /chat/stream (SSE), POST /conversations/{id}/stop
 *   composer    GET /commands, POST /attachments
 *   approvals   GET /approvals, POST /approvals/{id}/ack, /resolve
 *
 * Stream rules (docs/desktop/CONTRACT.md):
 *   - seq is per run: dedupe on (run_id, seq).
 *   - run.started supersedes the previous run; seal its panels.
 *   - message.finished with status !== "completed" or pending tool calls is
 *     INCOMPLETE, never success.
 *   - the stream ends with run.finished.
 *
 * A run is a reducer (emptyRun / startRun / applyEvent / finishMessage ...):
 * the event handlers are plain functions over a mutable run record, and React
 * state only holds what is rendered. Model output goes through MarkdownLite
 * (safe React nodes, never HTML); every other server string is a text child.
 * Sandboxed Electron renderer: no node APIs.
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { get, post, streamSSE, isAbortError, type ApiError } from '@/lib/api';
import {
  formatBytes,
  formatCount,
  relativeTime,
  statusTone,
  truncate,
  type Tone,
} from '@/lib/format';
import { MarkdownLite } from '@/lib/markdown';
import { Icon, type IconName } from '@/lib/icons';
import { describeApproval, describeToolCall } from '@/lib/activity';
import { useApi } from '@/lib/useApi';
import { useShell } from '@/shell/ViewContext';
import { GlassButton } from '@/components/liquid-glass';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

type ConversationRow = {
  id?: string;
  title?: string;
  subject?: string;
  preview?: string;
  updated_at?: string;
  created_at?: string;
  message_count?: number;
};

type Attachment = { id: string; name: string; mime: string; size: number };

type Command = { name?: string; help?: string; args_hint?: string; aliases?: string[]; allowed_for_caller?: boolean };

type Turn = { text: string; attachmentIds: string[]; files?: Attachment[] };

type ToolHandle = {
  /** Tool state as the row shows it. */
  state: 'running' | 'done' | 'failed' | 'blocked';
  /** The result the row has been given (undefined until one arrives). */
  result: unknown;
  hasResult: boolean;
  /** True when the row opened itself (a failure the operator must see). */
  open: boolean;
};

type Run = {
  id: string;
  seen: Set<unknown>;
  sealed: boolean;
  finished: boolean;
  /** The assistant bubble exists once something was streamed for this run. */
  answerStarted: boolean;
  answerBuffer: string;
  meta: string;
  reasoningState: 'streaming' | 'seen' | 'final' | 'done' | 'hidden';
  /** Reasoning segments in order; the last one is the live panel. */
  reasoningSegments: string[];
  tools: Map<string, ToolHandle>;
};

type RunStatus = { kind: string; text: string } | null;

type PaletteState = { open: boolean; matches: Command[]; index: number };

/** One rendered thread entry. */
type Entry =
  | { key: number; kind: 'message'; role: 'user' | 'assistant'; content: string; meta: string; time: string; files?: Attachment[]; streaming?: boolean }
  | { key: number; kind: 'notice'; text: string; tone: 'info' | 'warning' | 'danger'; retry?: boolean }
  | { key: number; kind: 'reasoning'; text: string; state: string }
  | { key: number; kind: 'tool'; toolCallId: string; name: string; risk: string; args: string; state: ToolHandle['state']; result: string; hasResult: boolean; open: boolean }
  | { key: number; kind: 'approval'; approvalId: string; name: string; action?: string; risk?: string; reason: string; resource?: string; metadata?: unknown };

// ---------------------------------------------------------------------------
// Pure helpers (testable without React)
// ---------------------------------------------------------------------------

/** Starter prompts for an empty conversation. */
export const SUGGESTIONS = [
  'What can you help me with?',
  'Summarize what is waiting in my approvals.',
  'Check system health and recent events.',
  'Explain how you decide when to use a tool.',
];

const STATUS_LABELS: Record<string, string> = {
  thinking: 'Thinking…',
  tool: 'Calling a tool…',
  responding: 'Responding…',
  cancelled: 'Cancelled',
};

/** Map a semantic tone to the shared badge modifier. */
export function badgeModifier(tone: Tone | string): string {
  const map: Record<string, string> = {
    success: 'badge--success',
    warning: 'badge--warning',
    danger: 'badge--danger',
    info: 'badge--info',
  };
  return map[tone] || '';
}

/** FastAPI detail may be a string, a validation array or an object. */
export function detailText(detail: unknown): string {
  if (typeof detail === 'string') return detail.trim();
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d === 'object' && typeof (d as { msg?: unknown }).msg === 'string' ? (d as { msg: string }).msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object') {
    const d = detail as { message?: unknown; decline_message?: unknown };
    if (typeof d.message === 'string' && d.message.trim()) return d.message.trim();
    if (typeof d.decline_message === 'string' && d.decline_message.trim()) return d.decline_message.trim();
  }
  return '';
}

/** Render any tool/result value as readable text (never HTML). */
export function toText(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** Count pending tool calls from the several shapes the API may send. */
export function pendingCount(value: unknown): number {
  if (Array.isArray(value)) return value.length;
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (value === true) return 1;
  return 0;
}

/** A deny-shaped choice gets the destructive button style. */
export function badgeLike(value: unknown): boolean {
  return /deny|decline|reject|cancel/i.test(String(value));
}

/** The final meta line of an assistant turn (provider / model / usage / memories). */
export function metaLine(event: { provider?: unknown; model?: unknown; usage?: { input_tokens?: unknown; output_tokens?: unknown }; memories_used?: unknown }): string {
  const meta: string[] = [];
  if (event?.provider) meta.push(String(event.provider));
  if (event?.model) meta.push(String(event.model));
  const usage = event?.usage || {};
  if (Number.isFinite(Number(usage.input_tokens)) || Number.isFinite(Number(usage.output_tokens))) {
    meta.push(`${formatCount(usage.input_tokens || 0)} in / ${formatCount(usage.output_tokens || 0)} out`);
  }
  if (Number(event?.memories_used) > 0) {
    meta.push(`${formatCount(event.memories_used)} memor${Number(event.memories_used) === 1 ? 'y' : 'ies'}`);
  }
  return meta.join(' · ');
}

/** A fresh run record for run_id (seq dedupe starts empty). */
export function emptyRun(id = ''): Run {
  return {
    id,
    seen: new Set(),
    sealed: false,
    finished: false,
    answerStarted: false,
    answerBuffer: '',
    meta: '',
    reasoningState: 'streaming',
    reasoningSegments: [],
    tools: new Map(),
  };
}

/**
 * Start a run, sealing whatever run was live first. A run.started supersedes
 * the previous run: its reasoning panel closes and its tools stop "running".
 * Returns the new run and the sealed one's final records.
 */
export function startRun(previous: Run | null, event: { run_id?: unknown; seq?: unknown } | null): { run: Run; sealed: Run | null } {
  const sealed = previous && !previous.sealed ? sealRun(previous, 'superseded') : null;
  const run = emptyRun(String(event?.run_id ?? ''));
  if (event?.seq !== undefined) run.seen.add(event.seq);
  return { run, sealed };
}

/** Seal a run: no more deltas land, panels close, running tools become failed. */
export function sealRun(run: Run, terminal: string): Run {
  const tools = new Map(run.tools);
  for (const [id, tool] of tools) {
    if (tool.state === 'running') tools.set(id, { ...tool, state: 'failed', open: tool.open });
  }
  return {
    ...run,
    sealed: true,
    reasoningState: terminal === 'done' || terminal === 'incomplete' || terminal === 'superseded' || terminal === 'ended' ? (run.reasoningState === 'streaming' ? 'done' : run.reasoningState) : run.reasoningState,
    tools,
  };
}

/** Dedupe on (run_id, seq): true when this event was already applied. */
export function isDuplicate(run: Run, runId: string, seq: unknown): boolean {
  if (seq === undefined || seq === null) return false;
  // seq is per run: an event from another run is never a duplicate.
  if (runId && run.id && runId !== run.id) return false;
  if (run.seen.has(seq)) return true;
  run.seen.add(seq);
  return false;
}

/** The status line for a `status` event. */
export function statusLine(event: { status?: unknown; count?: unknown }): RunStatus {
  const status = String(event?.status || '');
  if (status === 'cancelled') return { kind: 'cancelled', text: STATUS_LABELS.cancelled };
  const label = STATUS_LABELS[status] || status || 'Working…';
  const count = Number(event?.count);
  return { kind: status || 'working', text: Number.isFinite(count) && count > 0 ? `${label} (${count})` : label };
}

/** Slash-command matches for the current first token (`/...`), filtered and capped. */
export function paletteMatchesFor(commands: Command[], value: string, limit = 8): Command[] | null {
  // Only the first token, and only while it is a bare "/..." prefix.
  if (!value.startsWith('/') || /\s/.test(value)) return null;
  const query = value.slice(1).toLowerCase();
  return commands
    .filter((c) => c && c.allowed_for_caller !== false)
    .filter((c) => {
      const name = String(c.name || '').toLowerCase();
      const aliases = Array.isArray(c.aliases) ? c.aliases.map((a) => String(a).toLowerCase()) : [];
      return !query || name.startsWith(query) || aliases.some((a) => a.startsWith(query));
    })
    .slice(0, limit);
}

/** Attach a tool handle to a run (a Map copy, so React sees the change). */
export function withTool(run: Run, id: string, tool: ToolHandle): Run {
  const tools = new Map(run.tools);
  tools.set(id, tool);
  return { ...run, tools };
}

/** True when a tool.finished payload says the call is blocked on an approval. */
export function toolBlocked(result: unknown): boolean {
  try {
    const parsed = typeof result === 'string' ? JSON.parse(result) : result;
    return Boolean(parsed && typeof parsed === 'object' && (parsed as { approval_required?: unknown }).approval_required);
  } catch {
    return false;
  }
}

/** The state a finished tool row settles into. */
export function finishedToolState({ success, isError, blocked }: { success?: unknown; isError?: unknown; blocked?: boolean }): 'done' | 'failed' | 'blocked' {
  const failed = Boolean(isError) || success === false;
  return blocked ? 'blocked' : failed ? 'failed' : 'done';
}

/** FileReader -> base64 (the data-URL prefix is stripped). */
function readFileBase64(file: File): Promise<{ data: string; mime: string }> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      const comma = result.indexOf(',');
      resolve({
        data: comma >= 0 ? result.slice(comma + 1) : result,
        mime: file.type || result.slice(5, result.indexOf(';')) || 'application/octet-stream',
      });
    };
    reader.onerror = () => reject(reader.error || new Error('Could not read the file.'));
    reader.readAsDataURL(file);
  });
}

// Mirrors the server limit (leo/integrations/attachments.py MAX_BYTES) so an
// oversized file is skipped before it is read into memory.
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

// The stream assigns the conversation id, but it is only known after the first
// turn. Persist the last active id so a reload resumes the same conversation.
const CONVERSATION_KEY = 'leo_chat_conversation';

function readSavedConversation(): string {
  try {
    return globalThis.localStorage?.getItem(CONVERSATION_KEY) || '';
  } catch {
    return '';
  }
}

function writeSavedConversation(id: string | null) {
  try {
    if (id) globalThis.localStorage?.setItem(CONVERSATION_KEY, id);
    else globalThis.localStorage?.removeItem(CONVERSATION_KEY);
  } catch {
    /* storage blocked: the view still works for this session */
  }
}

// ---------------------------------------------------------------------------
// Small presentational pieces
// ---------------------------------------------------------------------------

/** Icon span; a missing icon degrades to nothing instead of throwing. */
function IconSpan({ name, className = 'cv-icon' }: { name: IconName; className?: string }) {
  return (
    <span className={className} aria-hidden="true">
      <Icon name={name} />
    </span>
  );
}

function Notice({ text, tone, onRetry }: { text: string; tone: 'info' | 'warning' | 'danger'; onRetry?: () => void }) {
  return (
    <div className={`cv-notice cv-notice--${tone}`} role={tone === 'danger' ? 'alert' : 'status'}>
      <IconSpan name={tone === 'danger' ? 'alert' : 'info'} />
      <span className="cv-notice__text">{text}</span>
      {onRetry && (
        <button type="button" className="btn btn--secondary cv-notice__action" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}

function ReasoningPanel({ text, state }: { text: string; state: string }) {
  return (
    <details className="cv-reasoning">
      <summary className="cv-reasoning__toggle">
        <IconSpan name="skills" />
        <span className="cv-reasoning__label">Reasoning</span>
        <span className="cv-reasoning__state">{state}</span>
      </summary>
      <pre className="cv-reasoning__body">{text}</pre>
    </details>
  );
}

function ToolRow({ entry }: { entry: Extract<Entry, { kind: 'tool' }> }) {
  const tone = entry.state === 'done' ? 'success' : entry.state === 'blocked' ? 'warning' : entry.state === 'failed' ? 'danger' : 'info';
  const activity = describeToolCall(entry.name, entry.args);
  return (
    <details className="cv-tool" data-tool-call-id={entry.toolCallId} data-state={entry.state}>
      <summary className="cv-tool__summary" title={entry.name + " · " + entry.state}>
        <IconSpan name="tools" />
        <span className="cv-tool__action">{activity.label}</span>{' '}
        {activity.detail && (
          <span className={`cv-tool__detail${activity.code ? ' cv-tool__detail--code' : ''}`} title={activity.detail}>
            {truncate(activity.detail, 72)}
          </span>
        )}
        {entry.risk && <span className={`badge ${badgeModifier(statusTone(entry.risk))}`}>{entry.risk}</span>}
        <span className={`cv-tool__status badge ${badgeModifier(tone)}`}>{entry.state}</span>
      </summary>
      <div className="cv-tool__label">Arguments</div>
      <pre className="cv-tool__body">{entry.args}</pre>
      {entry.hasResult && (
        <>
          <div className="cv-tool__label">Result</div>
          <pre className="cv-tool__body cv-tool__result">{entry.result}</pre>
        </>
      )}
    </details>
  );
}

// ---------------------------------------------------------------------------
// Approval card: decisions fetch the row, then resolve it
// ---------------------------------------------------------------------------

type ScheduleView = { approval_id: string; kind: string; proposal_digest?: string };
type Pending = {
  id: string; action: string; reason: string; resource?: string; risk: string;
  kind?: string; conversation_id?: string; metadata?: string | Record<string, unknown>;
  schedule?: ScheduleView;
};

type ApprovalRequest = {
  id: string; action?: string; name?: string; risk?: string;
  reason?: string; resource?: string; metadata?: unknown;
};
declare global {
  interface Window {
    LEO_APPROVALS: {
      renderCard(node: HTMLElement, card: ScheduleView, options: {
        chat: true; metadata: Pending['metadata']; post: typeof post;
        onResolved: (result: { status?: string; outcome?: string }) => void;
      }): void;
    };
  }
}

function ScheduleConsent({ row }: { row: Pending }) {
  const host = useRef<HTMLDivElement>(null);
  const { toast } = useShell();
  const card = row.schedule;
  useEffect(() => {
    if (!host.current || !card) return;
    window.LEO_APPROVALS.renderCard(host.current, card, {
      chat: true, metadata: row.metadata, post,
      onResolved: result => toast(result.outcome || result.status || 'Decision recorded.', { kind: 'info' }),
    });
    // Polls return fresh objects. Keep the user's job selections and note
    // until the identity of the displayed proposal actually changes.
  }, [row.id, card?.proposal_digest]);
  return card ? <div className="schedule-consent" ref={host} data-approval-id={row.id} />
    : <p role="status">Schedule details unavailable. Review the request in Approvals.</p>;
}

function ApprovalCard({ approval }: { approval: ApprovalRequest }) {
  const { toast } = useShell();
  const [state, setState] = useState<'pending' | 'approved' | 'denied'>('pending');
  const [note, setNote] = useState('');
  const [noteTone, setNoteTone] = useState<'approved' | 'denied' | ''>('');
  const [busy, setBusy] = useState(false);
  const id = approval.id;
  const info = describeApproval({
    action: approval.action,
    name: approval.name,
    risk: approval.risk,
    reason: approval.reason,
    resource: approval.resource,
    metadata: approval.metadata,
  });
  const meta = [info.risk ? `${info.risk} risk` : '', info.toolLabel, id ? `approval ${id}` : ''].filter(Boolean).join(' · ');

  function setResolved(label: string, tone: 'approved' | 'denied') {
    setState(tone);
    setNote(label);
    setNoteTone(tone);

  }

  async function decide(approved: boolean) {
    setBusy(true);
    setNote('Loading the approval…');
    try {
      const payload = await get<{ approvals: Pending[] }>('/approvals');
      const row = payload.approvals.find(r => String(r.id) === id);
      if (!row) throw new Error('This approval is no longer pending.');
      if (row.kind?.startsWith('schedule_') || row.action?.startsWith('schedule:')) {
        setNote('Review the schedule proposal before choosing.');
        return;
      }
      await post(`/approvals/${encodeURIComponent(id)}/resolve`, {
        approved,
        confirm_action: String(row?.action ?? ''),
      });
      setResolved(approved ? 'Approved' : 'Denied', approved ? 'approved' : 'denied');
      toast(approved ? 'Approval approved.' : 'Approval denied.', { kind: approved ? 'success' : 'info' });
    } catch (err) {
      const e = err as { detail?: unknown; message?: string };
      setNote(detailText(e?.detail) || e?.message || 'The decision was not recorded.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="cv-approval" role="group" aria-label="Approval required" data-approval-id={id} data-state={state === 'pending' ? undefined : state}>
      <div className="cv-approval__head">
        <IconSpan name="approvals" />
        <span className="cv-approval__title">Approval required</span>
        <span className="badge badge--warning">blocked</span>
      </div>
      <p className="cv-approval__body">{info.sentence}</p>
      {info.command && (
        <>
          <pre className="cv-approval__command">{info.command}</pre>
          {info.commandPreview && (
            <p className="cv-approval__meta">Stored preview — the full command is not kept on this approval.</p>
          )}
        </>
      )}
      {info.facts && info.facts.length > 0 && (
        <ul className="cv-approval__facts">
          {info.facts.map((fact, index) => <li key={`${index}-${fact}`}>{fact}</li>)}
        </ul>
      )}
      {info.why && <p className="cv-approval__why">Why: {info.why}</p>}
      {meta && <p className="cv-approval__meta">{meta}</p>}
      {state === 'pending' && (
        <div className="cv-approval__actions">
          <button type="button" className="btn btn--secondary" disabled={busy} onClick={() => void decide(true)}>
            Approve
          </button>
          <button type="button" className="btn btn--danger" disabled={busy} onClick={() => void decide(false)}>
            Deny
          </button>
        </div>
      )}
      {note && <p className={`cv-approval__note${noteTone ? ` cv-approval__note--${noteTone}` : ''}`} role="status">{note}</p>}
    </div>
  );
}

// ---------------------------------------------------------------------------
// The view
// ---------------------------------------------------------------------------

/** Masked input for a protected prompt (sudo password and the like).
 *
 * The value is component-local state: it is never put in the thread, the run
 * status or a toast, and it is POSTed straight back to the tool that asked. */
function SecretPrompt({
  prompt,
  onSubmit,
  onCancel,
}: {
  prompt: string;
  onSubmit: (value: string) => Promise<void>;
  onCancel: () => Promise<void>;
}) {
  const [value, setValue] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit() {
    if (busy) return;
    setBusy(true);
    setError('');
    try {
      await onSubmit(value);
      setValue('');
    } catch (err) {
      // The server never echoes the value, so this message is safe to show.
      setError(err instanceof Error ? err.message : 'The protected request failed.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <form
      className="cv-secret glass"
      onSubmit={(event) => {
        event.preventDefault();
        void submit();
      }}
    >
      <label className="cv-secret__label">
        <span className="cv-secret__prompt">{prompt}</span>
        <input
          className="input cv-secret__input"
          type="password"
          autoFocus
          autoComplete="off"
          spellCheck={false}
          aria-label="Protected input"
          value={value}
          disabled={busy}
          onChange={(event) => setValue(event.target.value)}
        />
      </label>
      <div className="cv-secret__actions">
        <button type="submit" className="btn btn--primary btn--sm" disabled={busy}>
          Send
        </button>
        <button
          type="button"
          className="btn btn--secondary btn--sm"
          disabled={busy}
          onClick={() => void onCancel()}
        >
          Cancel
        </button>
      </div>
      <p className="cv-secret__hint">
        Protected input: it goes straight to the tool that asked, never into the
        chat, the transcript or the tool records.
      </p>
      {error && (
        <p className="cv-secret__error" role="alert">
          {error}
        </p>
      )}
    </form>
  );
}

type ModelChoice = { name: string; model: string; enabled?: boolean; provider?: string };
declare global {
  interface Window {
    openLeoModelPicker: (choices: ModelChoice[], current: string, apply: (name: string) => Promise<void>) => void;
  }
}

export default function ChatView() {
  const { toast } = useShell();

  // ---- conversation sidebar ----
  const [conversations, setConversations] = useState<ConversationRow[] | null>(null);
  const [convError, setConvError] = useState<string | null>(null);
  const [convLoading, setConvLoading] = useState(true);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState<{ id: string; message: string } | null>(null);

  // ---- thread ----
  const [entries, setEntries] = useState<Entry[]>([]);
  const [emptyState, setEmptyState] = useState(true);
  const [runStatus, setRunStatus] = useState<RunStatus>(null);
  const [streaming, setStreaming] = useState(false);

  // The default belongs to the shared backend, including other channels.
  const [switching, setSwitching] = useState(false);
  const models = useApi((signal) => get<{
    default_provider?: string;
    catalog?: ModelChoice[];
  }>('/health', { signal }), []);
  const choices = (models.data?.catalog ?? []).filter(m => m.enabled !== false && m.name && m.model);
  const selected = models.data?.default_provider ?? '';
  useEffect(() => {
    window.addEventListener('focus', models.reload);
    window.addEventListener('leo:models-changed', models.reload);
    return () => {
      window.removeEventListener('focus', models.reload);
      window.removeEventListener('leo:models-changed', models.reload);
    };
  }, [models.reload]);

  async function chooseModel(provider: string) {
    if (streamingRef.current || switching || !provider || provider === selected) return;
    setSwitching(true);
    try {
      const result = await post<{ persisted: boolean }>('/models/default', { provider });
      toast(result.persisted ? `Default model set to ${provider}` : `Using ${provider} until LEO restarts`,
        { kind: result.persisted ? 'success' : 'warning' });
    } finally {
      models.reload();
      setSwitching(false);
    }
  }

  // ---- composer ----
  const [draft, setDraft] = useState('');
  const [attached, setAttached] = useState<Attachment[]>([]);
  const [commands, setCommands] = useState<Command[]>([]);
  const [palette, setPalette] = useState<PaletteState>({ open: false, matches: [], index: 0 });
  const [dragging, setDragging] = useState(false);

  const threadRef = useRef<HTMLDivElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const paletteRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);
  const nextKey = useRef(0);
  const disposed = useRef(false);
  const controller = useRef<AbortController | null>(null);
  const stream = useRef<{ abort: () => void } | null>(null);
  const run = useRef<Run | null>(null);
  const lastTurn = useRef<Turn | null>(null);
  const saveTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const streamingRef = useRef(false);
  const conversationIdRef = useRef<string | null>(null);
  const restartPoll = useRef<ReturnType<typeof setTimeout> | null>(null);
  // Highest durable message id rendered for the active conversation: the
  // baseline that tells a fresh boot notice from an older one in the thread.
  const latestHistoryId = useRef(0);

  useEffect(() => {
    streamingRef.current = streaming;
  }, [streaming]);

  useEffect(() => {
    conversationIdRef.current = activeId;
  }, [activeId]);

  const [pending, setPending] = useState<Pending[]>([]);
  // Protected prompts from the turn (sudo password, credential), in arrival
  // order: the fields have one slot each, so a second prompt must queue, not
  // overwrite the first. Values live only in the input's local state.
  const [secretPrompts, setSecretPrompts] = useState<{ requestId: string; prompt: string }[]>([]);
  useEffect(() => {
    let closed = false;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const response = await get<{ approvals: Pending[]; cards?: ScheduleView[] }>('/approvals');
        if (!closed) setPending(response.approvals.map(row => ({ ...row, id: String(row.id ?? '') })).filter(row => {
          let meta = row.metadata;
          try { if (typeof meta === 'string') meta = JSON.parse(meta); } catch { meta = undefined; }
          const m = meta && typeof meta === 'object' ? meta : {};
          row.metadata = m;
          row.schedule = response.cards?.find(card => card.approval_id === row.id &&
            (card.kind === 'schedule_create' || card.kind === 'schedule_edit'));
          return !!activeId && (row.conversation_id || m.origin_conversation_id || m.conversation_id || String(m.task_id ?? '').replace(/^task:/, '')) === activeId;
        }));
      } catch { /* Retry transient failures while the chat is open. */ }
      if (!closed) timer = setTimeout(refresh, 3000);
    }
    setPending([]);
    if (activeId) void refresh();
    return () => { closed = true; clearTimeout(timer); };
  }, [activeId]);

  const key = () => nextKey.current++;

  // ---- entry-list helpers -------------------------------------------------

  const pushEntry = useCallback((entry: Entry) => setEntries((list) => [...list, entry]), []);

  /** Change an existing entry in place (by key), keeping the rest. */
  const patchEntry = useCallback((target: number, patch: (entry: Entry) => Entry) => {
    setEntries((list) => list.map((entry) => (entry.key === target ? patch(entry) : entry)));
  }, []);

  // ---- scrolling ----------------------------------------------------------

  const scrollToBottom = useCallback((force = false) => {
    const node = threadRef.current;
    if (!node) return;
    if (!force && !stickToBottom.current) return;
    node.scrollTop = node.scrollHeight;
  }, []);

  // After every thread change, follow the bottom while the operator is there.
  useLayoutEffect(() => {
    scrollToBottom();
  }, [entries, pending.length, scrollToBottom]);

  function onThreadScroll() {
    const node = threadRef.current;
    if (!node) return;
    const distance = node.scrollHeight - node.scrollTop - node.clientHeight;
    stickToBottom.current = distance < 48;
  }

  // ---- conversation id persistence ---------------------------------------

  const scheduleConversationSave = useCallback((id: string | null) => {
    if (saveTimer.current) clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(() => {
      saveTimer.current = null;
      writeSavedConversation(id);
    }, 300);
  }, []);

  // ---- conversation sidebar ---------------------------------------------

  const loadConversations = useCallback(async () => {
    controller.current?.abort();
    const local = new AbortController();
    controller.current = local;
    setConvLoading(true);
    setConvError(null);
    try {
      const payload = await get<{ conversations?: ConversationRow[] }>('/conversations', { signal: local.signal });
      if (disposed.current || local.signal.aborted) return;
      setConversations(Array.isArray(payload?.conversations) ? payload.conversations : []);
    } catch (err) {
      if (isAbortError(err) || local.signal.aborted || disposed.current) return;
      setConversations(null);
      setConvError((err as Error)?.message || 'Conversations could not load.');
    } finally {
      if (controller.current === local) setConvLoading(false);
    }
  }, []);

  /** Load one conversation's transcript into the thread. */
  const selectConversation = useCallback(
    async (id: string | null) => {
      if (streamingRef.current) {
        toast('Stop the current turn before switching conversations.', { kind: 'warning' });
        return;
      }
      setActiveId(id || null);
      conversationIdRef.current = id || null;
      latestHistoryId.current = 0;
      setHistoryError(null);
      setEntries([]);
      if (!id) {
        setEmptyState(true);
        return;
      }
      setEmptyState(false);
      controller.current?.abort();
      const local = new AbortController();
      controller.current = local;
      setHistoryLoading(true);
      try {
        const payload = await get<{ messages?: HistoryMessage[] }>(`/conversations/${encodeURIComponent(id)}`, { signal: local.signal });
        if (disposed.current || local.signal.aborted || conversationIdRef.current !== id) return;
        renderHistory(payload);
      } catch (err) {
        if (isAbortError(err) || local.signal.aborted || disposed.current) return;
        setHistoryError({ id, message: (err as Error)?.message || 'The conversation did not load.' });
      } finally {
        if (controller.current === local) setHistoryLoading(false);
      }
    },
    // renderHistory is a stable pure function of the payload
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [toast],
  );

  type HistoryMessage = { id?: number; role?: string; content?: unknown; created_at?: string; metadata?: Record<string, any> };

  /** Render a stored transcript; a turn that never completed is marked as such. */
  function renderHistory(payload: { messages?: HistoryMessage[] }) {
    const messages = Array.isArray(payload?.messages) ? payload.messages : [];
    if (!messages.length) {
      setEmptyState(true);
      return;
    }
    let incomplete = false;
    const next: Entry[] = [];
    const callInfo = new Map<string, { name?: string; arguments?: unknown }>();
    for (const message of messages) {
      const messageId = Number(message?.id);
      if (Number.isFinite(messageId)) {
        latestHistoryId.current = Math.max(latestHistoryId.current, messageId);
      }
      const role = String(message?.role || '');
      const time = message?.created_at ? relativeTime(message.created_at) : '';
      if (role === 'user') {
        next.push({ key: key(), kind: 'message', role: 'user', content: String(message.content ?? ''), meta: '', time, files: message.metadata?.attachments });
      } else if (role === 'assistant') {
        const meta = [message?.metadata?.provider, message?.metadata?.model].filter(Boolean).join(' / ');
        const pending = pendingCount(message?.metadata?.tool_calls_pending);
        const calls = Array.isArray(message?.metadata?.tool_calls) ? message.metadata.tool_calls : [];
        for (const call of calls) {
          const id = String(call?.id || call?.tool_call_id || '');
          if (!id) continue;
          const fn = call?.function && typeof call.function === 'object' ? call.function : {};
          callInfo.set(id, { name: call?.name || fn.name, arguments: call?.arguments ?? fn.arguments });
        }
        if (message?.metadata?.run_status === 'incomplete' || pending) incomplete = true;
        next.push({ key: key(), kind: 'message', role: 'assistant', content: String(message.content ?? ''), meta, time, files: message.metadata?.attachments });
      } else if (role === 'tool') {
        let parsed: Record<string, any> = {};
        try {
          parsed = JSON.parse(String(message.content || '{}'));
        } catch {
          parsed = {};
        }
        const blocked = Boolean(parsed?.approval_required);
        const failed = blocked || Boolean(parsed?.error) || parsed?.success === false;
        const result = parsed?.result !== undefined ? parsed.result : parsed?.output !== undefined ? parsed.output : message.content;
        const callId = String(message?.metadata?.tool_call_id || '');
        const stored = callInfo.get(callId);
        const args = message?.metadata?.arguments
          ?? message?.metadata?.tool_call?.arguments
          ?? parsed?.arguments
          ?? stored?.arguments;
        next.push({
          key: key(),
          kind: 'tool',
          toolCallId: callId,
          name: String(message?.metadata?.name || parsed?.name || parsed?.tool || stored?.name || 'tool'),
          risk: '',
          args: args !== undefined && args !== null ? toText(args) : '(no arguments)',
          state: finishedToolState({ success: !failed, isError: failed, blocked }),
          result: toText(result) || '(no output)',
          hasResult: true,
          open: failed,
        });
      }
    }
    setEmptyState(false);
    setEntries(next);
    if (incomplete) {
      // A stored turn that never completed is marked as such, never as success.
      pushEntry({ key: key(), kind: 'notice', text: 'This conversation contains an incomplete turn.', tone: 'warning' });
    }
    scrollToBottom(true);
  }

  // ---- restart announcement ------------------------------------------------

  function stopRestartPoll() {
    if (restartPoll.current) {
      clearTimeout(restartPoll.current);
      restartPoll.current = null;
    }
  }

  /** Poll the conversation until the server's boot notice lands in it. */
  function watchRestartAnnouncement(conversationId: string | null) {
    stopRestartPoll();
    if (!conversationId) return;
    // Anything already in the transcript — including a previous restart's
    // notice — cannot confirm this restart; only a notice with a newer id can.
    const baseline = latestHistoryId.current;
    let attempts = 0;
    const poll = async () => {
      restartPoll.current = null;
      if (disposed.current) return;
      attempts += 1;
      try {
        const payload = await get<{ messages?: HistoryMessage[] }>(
          `/conversations/${encodeURIComponent(conversationId)}`,
        );
        if (disposed.current) return;
        const messages = Array.isArray(payload?.messages) ? payload.messages : [];
        const announced = messages.some((message) => {
          if (message?.metadata?.restart_notice !== true) return false;
          const id = Number(message?.id);
          return Number.isFinite(id) && id > baseline;
        });
        if (announced && conversationIdRef.current === conversationId && !streamingRef.current) {
          setHistoryError(null);
          renderHistory(payload);
          void loadConversations();
          return;
        }
        // Found while another turn is streaming (or another conversation is
        // active): keep polling instead of giving up, and render once clear.
      } catch {
        /* the backend is down while it restarts; try again */
      }
      if (attempts < 60) restartPoll.current = setTimeout(() => void poll(), 1000);
    };
    restartPoll.current = setTimeout(() => void poll(), 1000);
  }

  // ---- live run ------------------------------------------------------------

  /** Keep the run ref and the rendered entries in step. */
  const commitRun = useCallback((next: Run | null) => {
    run.current = next;
  }, []);

  const showRunStatus = useCallback((status: RunStatus) => setRunStatus(status), []);

  function startLiveRun(event: { run_id?: unknown; seq?: unknown } | null) {
    const { run: next, sealed } = startRun(run.current, event);
    commitRun(next);
    if (sealed) sealEntries(sealed);
  }

  /** Reflect a sealed run's final panel states in the thread. */
  function sealEntries(sealed: Run) {
    setEntries((list) =>
      list.map((entry) => {
        if (entry.kind === 'reasoning') return { ...entry, state: 'done' };
        if (entry.kind === 'tool' && entry.state === 'running') return { ...entry, state: 'failed' };
        if (entry.kind === 'message' && entry.streaming) return { ...entry, streaming: false };
        return entry;
      }),
    );
  }

  /** Lazily create the assistant bubble for this run. */
  function ensureAnswer(): Run {
    let current = run.current;
    if (!current) {
      current = emptyRun();
      run.current = current;
    }
    if (current.answerStarted && !current.sealed) return current;
    const k = key();
    current = { ...current, answerStarted: true };
    run.current = current;
    pushEntry({ key: k, kind: 'message', role: 'assistant', content: '', meta: '', time: '', streaming: true });
    // The bubble's key lives on the run so later patches find it.
    run.current = { ...run.current, answerStarted: true };
    (run.current as Run & { answerKey?: number }).answerKey = k;
    return run.current;
  }

  function answerKeyOf(current: Run): number | undefined {
    return (current as Run & { answerKey?: number }).answerKey;
  }

  function appendAnswer(delta: unknown) {
    const current = run.current;
    if (typeof delta !== 'string' || !delta || (current && current.sealed)) return;
    const answer = ensureAnswer();
    answer.answerBuffer += delta;
    const k = answerKeyOf(answer);
    if (k !== undefined) patchEntry(k, (entry) => (entry.kind === 'message' ? { ...entry, content: answer.answerBuffer } : entry));
  }

  function ensureReasoning(): Run {
    let current = run.current;
    if (!current) {
      current = emptyRun();
      run.current = current;
    }
    // A sealed run's panel is done: later deltas open a panel for the new run.
    if (current.reasoningSegments.length && !current.sealed) return current;
    const k = key();
    current = { ...current, reasoningSegments: [...current.reasoningSegments, ''], reasoningState: 'streaming' };
    (current as Run & { reasoningKeys?: number[] }).reasoningKeys = [...((current as Run & { reasoningKeys?: number[] }).reasoningKeys || []), k];
    run.current = current;
    // Reasoning sits ABOVE the answer: insert before the answer entry when it exists.
    const answerKey = answerKeyOf(current);
    setEntries((list) => {
      const entry: Entry = { key: k, kind: 'reasoning', text: '', state: 'streaming' };
      if (answerKey === undefined) return [...list, entry];
      const at = list.findIndex((e) => e.key === answerKey);
      if (at < 0) return [...list, entry];
      return [...list.slice(0, at), entry, ...list.slice(at)];
    });
    return run.current;
  }

  function appendReasoning(delta: unknown) {
    if (typeof delta !== 'string' || !delta) return;
    // A sealed run's trailing reasoning belongs to the next run's panel.
    if (run.current && run.current.sealed) {
      run.current = { ...run.current, reasoningSegments: [] };
    }
    const current = ensureReasoning();
    const segments = [...current.reasoningSegments];
    segments[segments.length - 1] = (segments[segments.length - 1] || '') + delta;
    run.current = { ...current, reasoningSegments: segments };
    const keys = (run.current as Run & { reasoningKeys?: number[] }).reasoningKeys || [];
    const k = keys[keys.length - 1];
    if (k !== undefined) patchEntry(k, (entry) => (entry.kind === 'reasoning' ? { ...entry, text: segments[segments.length - 1] } : entry));
  }

  function startTool(event: { tool_call_id?: unknown; name?: unknown; risk?: unknown; arguments?: unknown }) {
    if (!run.current) startLiveRun(event as { run_id?: unknown });
    const current = run.current!;
    const id = String(event?.tool_call_id ?? '');
    const k = key();
    (current as Run & { toolKeys?: Map<string, number> }).toolKeys = (current as Run & { toolKeys?: Map<string, number> }).toolKeys || new Map();
    (current as Run & { toolKeys: Map<string, number> }).toolKeys.set(id, k);
    run.current = withTool(current, id, { state: 'running', result: undefined, hasResult: false, open: false });
    pushEntry({
      key: k,
      kind: 'tool',
      toolCallId: id,
      name: String(event?.name || 'tool'),
      risk: String(event?.risk || ''),
      args: event?.arguments === undefined || event?.arguments === null || event?.arguments === '' ? '(no arguments)' : toText(event.arguments),
      state: 'running',
      result: '',
      hasResult: false,
      open: false,
    });
  }

  function finishTool(event: { tool_call_id?: unknown; name?: unknown; success?: unknown; is_error?: unknown; result?: unknown }) {
    const current = run.current;
    if (!current) return;
    const id = String(event?.tool_call_id ?? '');
    const keys = (current as Run & { toolKeys?: Map<string, number> }).toolKeys;
    let k = keys?.get(id);
    const blocked = toolBlocked(event?.result);
    const state = finishedToolState({ success: event?.success, isError: event?.is_error, blocked });
    if (k === undefined) {
      // A tool.finished without a start (reconnect): show it as a completed row.
      k = key();
      keys?.set(id, k);
      pushEntry({
        key: k,
        kind: 'tool',
        toolCallId: id,
        name: String(event?.name || 'tool'),
        risk: '',
        args: '(no arguments)',
        state,
        result: toText(event?.result) || '(no output)',
        hasResult: true,
        open: state === 'failed',
      });
    } else {
      patchEntry(k, (entry) =>
        entry.kind === 'tool'
          ? { ...entry, state, result: toText(event?.result) || '(no output)', hasResult: true, open: entry.open || state === 'failed' }
          : entry,
      );
    }
    run.current = withTool(current, id, { state, result: event?.result, hasResult: true, open: state === 'failed' });
  }

  function finishMessage(event: Record<string, any>) {
    const current = run.current;
    if (!current) return;
    let answer: Run = current;
    // The final content is authoritative for the answer bubble.
    if (typeof event?.content === 'string' && event.content) {
      answer = { ...ensureAnswer(), answerBuffer: event.content };
      run.current = answer;
      const k = answerKeyOf(answer);
      if (k !== undefined) patchEntry(k, (entry) => (entry.kind === 'message' ? { ...entry, content: event.content } : entry));
    } else {
      // Nothing streamed: a turn with only tool calls still shows its bubble.
      answer = ensureAnswer();
    }
    const k = answerKeyOf(answer);
    const meta = metaLine(event);
    if (k !== undefined) patchEntry(k, (entry) => (entry.kind === 'message' ? { ...entry, streaming: false, meta } : entry));
    let next: Run = { ...current, meta };
    // A reasoning panel is only claimed when the server says it was shown.
    if (event?.reasoning_seen && next.reasoningSegments.length) {
      const state = event?.reasoning_display === false ? 'hidden' : 'done';
      next = { ...next, reasoningState: state };
      const keys = (next as Run & { reasoningKeys?: number[] }).reasoningKeys || [];
      const rk = keys[keys.length - 1];
      if (rk !== undefined) patchEntry(rk, (entry) => (entry.kind === 'reasoning' ? { ...entry, state } : entry));
    }
    const pending = pendingCount(event?.tool_calls_pending);
    const status = String(event?.status || 'completed');
    if (status !== 'completed' || pending) {
      const detail = pending ? `${pending} tool call${pending === 1 ? '' : 's'} still pending` : `status: ${status}`;
      pushEntry({ key: key(), kind: 'notice', text: `Incomplete turn — ${detail}.`, tone: 'warning' });
    }
    const sealed = sealRun(next, status === 'completed' && !pending ? 'done' : 'incomplete');
    run.current = sealed;
    sealEntries(sealed);
    // A scheduled restart is confirmed by the boot notice the server writes
    // into this conversation once the service is back; poll for it.
    if (event?.command === 'restart' && event?.command_result?.data?.scheduled === true) {
      watchRestartAnnouncement(conversationIdRef.current);
    }
  }

  function handleErrorEvent(event: { message?: unknown }) {
    const message = String(event?.message || 'The run failed.');
    pushEntry({ key: key(), kind: 'notice', text: message, tone: 'danger', retry: Boolean(lastTurn.current) });
    toast(message, { kind: 'danger' });
    if (run.current) {
      const sealed = sealRun(run.current, 'failed');
      run.current = sealed;
      sealEntries(sealed);
    }
  }

  function finishRun(event: { status?: unknown }) {
    if (run.current) {
      const sealed = sealRun(run.current, String(event?.status || 'done'));
      run.current = { ...sealed, finished: true };
      sealEntries(run.current);
    }
    // A cancelled turn already shows its notice (Stop appends one before the
    // stream closes), so run.finished only settles the status line here.
    showRunStatus(null);
    endStream();
    void loadConversations();
  }

  function applyEvent(event: Record<string, any>) {
    if (event.conversation_id && !conversationIdRef.current) {
      conversationIdRef.current = String(event.conversation_id);
      latestHistoryId.current = 0;
      setActiveId(String(event.conversation_id));
      scheduleConversationSave(String(event.conversation_id));
    }
    const type = String(event?.type || '');
    if (!type) return;
    const runId = String(event?.run_id ?? '');
    const seq = event?.seq;
    // A run.started supersedes whatever was running, then becomes current.
    if (type === 'run.started') {
      startLiveRun(event);
      showRunStatus({ kind: 'thinking', text: 'Starting…' });
      return;
    }
    if (!run.current) startLiveRun(event);
    // Dedupe by (run_id, seq): seq is per run, so a replayed run restarts.
    if (runId && run.current && run.current.id && runId !== run.current.id) startLiveRun(event);
    if (run.current && isDuplicate(run.current, runId, seq)) return;

    switch (type) {
      case 'status':
        showRunStatus(statusLine(event));
        break;
      case 'command.progress':
      case 'compaction.progress':
      case 'compaction.notice':
        showRunStatus({ kind: 'thinking', text: String(event.message) });
        break;
      case 'message.delta':
        appendAnswer(event.delta);
        break;
      case 'thinking.delta':
        appendReasoning(event.delta);
        break;
      case 'thinking.state':
        if (run.current?.reasoningSegments.length) {
          const state = event?.final ? 'final' : event?.seen ? 'seen' : 'streaming';
          run.current = { ...run.current, reasoningState: state };
          const keys = (run.current as Run & { reasoningKeys?: number[] }).reasoningKeys || [];
          const rk = keys[keys.length - 1];
          if (rk !== undefined) patchEntry(rk, (entry) => (entry.kind === 'reasoning' ? { ...entry, state } : entry));
        }
        break;
      case 'tool.started':
        startTool(event);
        break;
      case 'tool.finished':
        finishTool(event);
        break;
      case 'approval.required':
        pushEntry({
          key: key(),
          kind: 'approval',
          approvalId: String(event?.approval_id || ''),
          name: String(event?.name || ''),
          action: String(event?.action || ''),
          risk: String(event?.risk || ''),
          reason: String(event?.reason || ''),
          resource: String(event?.resource || ''),
          metadata: event?.metadata ?? {
            command: event?.command,
            risk_reason: event?.risk_reason,
          },
        });
        break;
      case 'secret.request':
        if (event?.request_id) {
          const requestId = String(event.request_id);
          const prompt = String(event?.prompt || 'Protected input requested');
          setSecretPrompts((list) =>
            list.some((item) => item.requestId === requestId) ? list : [...list, { requestId, prompt }],
          );
        }
        break;
      case 'secret.cancelled':
        setSecretPrompts((list) => list.filter((item) => item.requestId !== String(event?.request_id ?? '')));
        break;
      case 'message.finished':
        finishMessage(event);
        break;
      case 'error':
        handleErrorEvent(event);
        break;
      case 'run.finished':
        finishRun(event);
        break;
      default:
        // Unknown event types are ignored, never rendered as instructions.
        break;
    }
  }

  // ---- send / stop ---------------------------------------------------------

  const endStream = useCallback(() => {
    stream.current = null;
    run.current = null;
    setStreaming(false);
    streamingRef.current = false;
    // An orphaned protected prompt would otherwise outlive its turn.
    setSecretPrompts([]);
    textareaRef.current?.focus();
  }, []);

  const retryLastTurn = useCallback(() => {
    if (streamingRef.current || disposed.current || !lastTurn.current) return;
    replayTurn({ text: lastTurn.current.text, attachmentIds: [...lastTurn.current.attachmentIds] });
    // replayTurn is defined below in this component; the ref keeps it current.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // `handle` is assigned only after streamSSE returns, but a stream that fails
  // synchronously calls onError (and so endStream) before that: endStream
  // clears it anyway, and the assignment below overwrites the cleared value.
  function beginStream({ text, attachmentIds }: Turn) {
    setStreaming(true);
    streamingRef.current = true;
    run.current = null;
    const handle = streamSSE(
      '/chat/stream',
      {
        message: text,
        channel: 'desktop',
        conversation_id: conversationIdRef.current || undefined,
        attachment_ids: attachmentIds,
      },
      {
        onEvent: (event: Record<string, any>) => applyEvent(event),
        onError: (err: Error) => {
          if (isAbortError(err)) return;
          const status = Number((err as ApiError)?.status) || 0;
          if (status === 409) {
            pushEntry({
              key: key(),
              kind: 'notice',
              text: detailText((err as ApiError)?.detail) || 'A run is already active for this conversation. Wait for it to finish or stop it.',
              tone: 'warning',
            });
          } else {
            pushEntry({
              key: key(),
              kind: 'notice',
              text: err?.message || 'The stream failed.',
              tone: 'danger',
              retry: Boolean(lastTurn.current),
            });
            toast(err?.message || 'The stream failed.', { kind: 'danger' });
          }
          showRunStatus(null);
          endStream();
        },
        onDone: () => {
          // Defensive: a stream that closes without run.finished still unlocks.
          if (streamingRef.current) {
            if (run.current && !run.current.sealed) {
              const sealed = sealRun(run.current, 'ended');
              run.current = sealed;
              sealEntries(sealed);
            }
            endStream();
          }
        },
      },
    );
    // A stream that already failed cleared itself in onError: do not keep a
    // dead handle around (it would make `streaming` and the handle disagree).
    if (streamingRef.current) stream.current = handle;
  }

  /** Shared by send and retry: echo the turn, then start the stream. */
  function replayTurn({ text, attachmentIds, files = attached }: Turn) {
    if (switching) return;
    hidePalette();
    stickToBottom.current = true;
    lastTurn.current = { text, attachmentIds: [...attachmentIds], files };

    if (!conversationIdRef.current) {
      setEntries([]);
      setEmptyState(false);
    }
    pushEntry({ key: key(), kind: 'message', role: 'user', content: text, meta: '', time: 'just now', files });

    setDraft('');
    setAttached([]);
    showRunStatus(null);

    beginStream({ text, attachmentIds });
  }

  // ---- composer helpers ---------------------------------------------------

  const autoGrow = useCallback(() => {
    const node = textareaRef.current;
    if (!node) return;
    node.style.height = 'auto';
    // Cap the growth; past the cap the textarea scrolls instead.
    node.style.height = `${Math.min(node.scrollHeight, 200)}px`;
  }, []);

  useLayoutEffect(() => {
    autoGrow();
  }, [draft, autoGrow]);

  const sendEnabled = streaming || draft.trim().length > 0 || attached.length > 0;

  function send() {
    if (streamingRef.current || disposed.current) return;
    const text = draft.trim();
    if (!text && !attached.length) return;
    replayTurn({ text, attachmentIds: attached.map((a) => a.id).filter(Boolean) });
  }

  async function stop() {
    if (!streamingRef.current) return;
    // Abort locally first: the reader stops, so no further deltas land. The
    // server-side stop then asks the turn itself to finish.
    stream.current?.abort();
    if (run.current && !run.current.sealed) {
      const sealed = sealRun(run.current, 'cancelled');
      run.current = sealed;
      sealEntries(sealed);
    }
    pushEntry({ key: key(), kind: 'notice', text: 'Turn cancelled.', tone: 'warning' });
    showRunStatus(null);
    endStream();
    const id = conversationIdRef.current;
    if (id) {
      try {
        await post(`/conversations/${encodeURIComponent(id)}/stop`, {});
      } catch (err) {
        toast((err as Error)?.message || 'The stop request did not reach LEO.', { kind: 'warning' });
      }
    }
  }

  // ---- attachments --------------------------------------------------------

  async function handleFiles(fileList: FileList | File[] | null) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const file of files) {
      // Check size before reading: an oversized file would be fully read and
      // base64-encoded only to be rejected by the server's 10 MB limit.
      if (Number.isFinite(Number(file.size)) && Number(file.size) > MAX_ATTACHMENT_BYTES) {
        toast(`${file.name || 'File'}: too large (max ${formatBytes(MAX_ATTACHMENT_BYTES)})`, { kind: 'warning' });
        continue;
      }
      try {
        const { data, mime } = await readFileBase64(file);
        const record = await post<{ id?: string; name?: string; mime?: string; size?: number }>('/attachments', {
          name: file.name || 'attachment',
          mime,
          data_base64: data,
          conversation_id: conversationIdRef.current || undefined,
        });
        setAttached((list) => [
          ...list,
          {
            id: String(record?.id || ''),
            name: String(record?.name || file.name || 'attachment'),
            mime: String(record?.mime || mime),
            size: Number(record?.size ?? file.size),
          },
        ]);
      } catch (err) {
        toast(`${file.name || 'File'}: ${(err as Error)?.message || 'upload failed'}`, { kind: 'danger' });
      }
    }
    textareaRef.current?.focus();
  }

  // ---- slash-command palette ---------------------------------------------

  function updatePalette(value: string) {
    const matches = paletteMatchesFor(commands, value);
    if (matches === null || !matches.length) {
      hidePalette();
      return;
    }
    setPalette((state) => ({ open: true, matches, index: Math.min(state.index, matches.length - 1) }));
  }

  function hidePalette() {
    setPalette({ open: false, matches: [], index: 0 });
  }

  function chooseCommand(index: number) {
    const command = palette.matches[index];
    if (!command) return;
    setDraft(`/${command.name} `);
    hidePalette();
    textareaRef.current?.focus();
  }

  // Keep the highlighted option visible.
  useEffect(() => {
    if (!palette.open) return;
    paletteRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [palette]);

  function onComposerKeyDown(event: ReactKeyboardEvent<HTMLTextAreaElement>) {
    if (palette.open) {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        setPalette((s) => ({ ...s, index: (s.index + 1) % s.matches.length }));
        return;
      }
      if (event.key === 'ArrowUp') {
        event.preventDefault();
        setPalette((s) => ({ ...s, index: (s.index - 1 + s.matches.length) % s.matches.length }));
        return;
      }
      if (event.key === 'Enter' && !event.shiftKey && !event.metaKey && !event.ctrlKey) {
        event.preventDefault();
        chooseCommand(palette.index);
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        hidePalette();
        return;
      }
      if (event.key === 'Tab') {
        event.preventDefault();
        chooseCommand(palette.index);
        return;
      }
    }
    if (event.key === 'Enter') {
      // Enter sends; Shift+Enter is a newline; Cmd/Ctrl+Enter also sends.
      if (event.shiftKey) return;
      event.preventDefault();
      if (streamingRef.current) return;
      send();
    }
  }

  // ---- boot ----------------------------------------------------------------

  const booted = useRef(false);
  const selectRef = useRef(selectConversation);
  selectRef.current = selectConversation;
  const loadConvsRef = useRef(loadConversations);
  loadConvsRef.current = loadConversations;

  useEffect(() => {
    if (booted.current) return;
    booted.current = true;
    disposed.current = false;
    void get<{ commands?: Command[] }>('/commands')
      .then((payload) => !disposed.current && setCommands(Array.isArray(payload?.commands) ? payload.commands : []))
      .catch(() => !disposed.current && setCommands([]));
    void loadConvsRef.current().then(() => {
      if (disposed.current) return;
      const saved = readSavedConversation();
      if (saved) void selectRef.current(saved);
    });
    textareaRef.current?.focus();
    return () => {
      // ---- teardown ----
      disposed.current = true;
      stream.current?.abort();
      stream.current = null;
      streamingRef.current = false;
      run.current = null;
      controller.current?.abort();
      controller.current = null;
      if (saveTimer.current) clearTimeout(saveTimer.current);
      saveTimer.current = null;
      stopRestartPoll();
    };
  }, []);

  // ---- render ---------------------------------------------------------------

  const activeConv = activeId ? conversations?.find((c) => String(c.id) === activeId) : undefined;

  return (
    <div className="chat-view">
      <aside className="cv-sidebar glass--thin">
        <div className="cv-sidebar__head">
          <GlassButton size="sm" icon={<Icon name="plus" />} iconPosition="start" className="cv-new" onClick={() => void selectConversation(null)}>
            New chat
          </GlassButton>
        </div>
        <p className="cv-convs__status" role="status" aria-live="polite">
          {convLoading ? 'Loading…' : convError ? '' : conversations ? `${conversations.length} conversation${conversations.length === 1 ? '' : 's'}` : ''}
        </p>
        <nav className="cv-convs" aria-label="Conversations">
          {convError ? (
            <div className="cv-convs__error" role="alert">
              <span>{convError}</span>
              <button type="button" className="btn btn--plain" onClick={() => void loadConversations()}>
                Retry
              </button>
            </div>
          ) : conversations && !conversations.length ? (
            <p className="cv-convs__empty">No conversations yet.</p>
          ) : (
            (conversations || []).map((row) => {
              const id = String(row?.id ?? '');
              return (
                <button key={id} type="button" className="cv-conv row" aria-selected={id === activeId} data-id={id} onClick={() => void selectConversation(id)}>
                  <span className="cv-conv__body">
                    <span className="cv-conv__title">{truncate(row?.title || row?.subject || 'Untitled conversation', 48)}</span>
                    <span className="cv-conv__preview">{truncate(row?.preview || '', 64)}</span>
                  </span>
                  <span className="cv-conv__meta">
                    <span>{relativeTime(row?.updated_at || row?.created_at)}</span>
                    {Number(row?.message_count) ? <span className="cv-conv__count">{String(row.message_count)}</span> : null}
                  </span>
                </button>
              );
            })
          )}
        </nav>
      </aside>

      <section className="cv-main">
        <div className="cv-thread scroll" role="log" aria-live="polite" aria-label="Conversation" ref={threadRef} onScroll={onThreadScroll}>
          {emptyState ? (
            <div className="cv-empty">
              <div className="cv-empty__icon">
                <IconSpan name="chat" />
              </div>
              <h2 className="cv-empty__title">How can I help?</h2>
              <p className="cv-empty__hint">Start a conversation, or pick one below.</p>
              <div className="cv-suggestions">
                {SUGGESTIONS.map((text) => (
                  <button
                    key={text}
                    type="button"
                    className="btn btn--secondary cv-suggestion"
                    onClick={() => {
                      setDraft(text);
                      textareaRef.current?.focus();
                    }}
                  >
                    {text}
                  </button>
                ))}
              </div>
            </div>
          ) : historyLoading && !entries.length ? (
            <div className="cv-loading">
              <div className="skeleton skeleton--text" />
              <div className="skeleton skeleton--text" />
              <div className="skeleton skeleton--text cv-loading__short" />
            </div>
          ) : historyError ? (
            <div className="empty cv-thread-error" role="alert">
              <div className="empty__icon">
                <IconSpan name="alert" />
              </div>
              <span className="empty__title">This conversation could not load</span>
              <span className="empty__hint">{historyError.message}</span>
              <button type="button" className="btn btn--secondary" onClick={() => void selectConversation(historyError.id)}>
                Retry
              </button>
            </div>
          ) : (
            groupToolCalls(entries).map((entry) => {
              if (Array.isArray(entry)) {
                const latest = entry[entry.length - 1];
                const running = entry.some(tool => tool.state === 'running');
                const failed = entry.filter(tool => tool.state === 'failed').length;
                const blocked = entry.filter(tool => tool.state === 'blocked').length;
                const activeTool = [...entry].reverse().find(tool => tool.state === 'running') || latest;
                const active = describeToolCall(activeTool.name, activeTool.args);
                const doing = active.detail ? `${active.label} ${truncate(active.detail, 48)}` : active.label;
                return <details key={entry[0].key} className="cv-tool-group">
                  <summary title={latest.name}>{running ? `Working · ${doing}` : 'Tool activity'} · {entry.length} {entry.length === 1 ? 'call' : 'calls'}{blocked ? ' · ' + blocked + ' blocked' : ''}{failed > 0 && <span className="tool-failures"> · {failed} failed</span>}</summary>
                  {entry.map(tool => <ToolRow key={tool.key} entry={tool} />)}
                </details>;
              }
              if (entry.kind === 'approval') {
                const row = pending.find(item => item.id === entry.approvalId);
                if (row?.schedule || row?.kind?.startsWith('schedule_') || /^schedule[:_](create|edit)$/.test(entry.name)) return null;
                if (row) return <ApprovalCard key={entry.key} approval={row} />;
              }
              return <ThreadEntry key={entry.key} entry={entry} onRetry={retryLastTurn} />;
            })
          )}
        {pending.filter(row => row.schedule || row.kind?.startsWith('schedule_') ||
          !entries.some(e => e.kind === 'approval' && e.approvalId === row.id)).map(row => row.schedule || row.kind?.startsWith('schedule_') || row.action?.startsWith('schedule:')
          ? <ScheduleConsent key={row.id} row={row} />
          : <ApprovalCard key={row.id} approval={row} />)}
        </div>

        {runStatus && (
          <div className="cv-run-status" role="status" aria-live="polite" data-state={runStatus.kind}>
            <span className={`status-dot ${runStatus.kind === 'cancelled' ? 'status-dot--warning' : 'is-running'}`} aria-hidden />
            <span>{runStatus.text}</span>
          </div>
        )}

        {secretPrompts.length > 0 && (
          <SecretPrompt
            key={secretPrompts[0].requestId}
            prompt={secretPrompts[0].prompt}
            onSubmit={async (value) => {
              const requestId = secretPrompts[0].requestId;
              await post('/secret/respond', { request_id: requestId, secret: value });
              // Remove by id, never by position: a cancellation event may
              // already have shifted the queue while the POST was in flight.
              setSecretPrompts((list) => list.filter((item) => item.requestId !== requestId));
            }}
            onCancel={async () => {
              const requestId = secretPrompts[0].requestId;
              // An empty answer is the documented decline; a gone request is
              // already closed, so the prompt clears either way.
              await post('/secret/respond', { request_id: requestId, secret: '' }).catch(
                () => undefined,
              );
              setSecretPrompts((list) => list.filter((item) => item.requestId !== requestId));
            }}
          />
        )}

        <div
          className={`cv-composer glass${dragging ? ' is-dragover' : ''}`}
          onPaste={(event) => {
            const clipboard = event.clipboardData;
            const files = Array.from(clipboard.files);
            if (!files.length) {
              for (const item of Array.from(clipboard.items)) {
                const file = item.kind === 'file' && item.getAsFile();
                if (file) files.push(file);
              }
            }
            if (!files.length) return;
            // Keep native text insertion when the clipboard offers text too.
            if (!clipboard.getData('text/plain')) event.preventDefault();
            void handleFiles(files);
          }}
          onDragOver={(event) => {
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragging(false);
            if (event.dataTransfer?.files?.length) void handleFiles(event.dataTransfer.files);
          }}
        >
          {attached.length > 0 && (
            <div className="cv-chips" aria-label="Attached files">
              {attached.map((file, index) => (
                <span key={`${file.id}-${index}`} className="cv-chip">
                  {file.mime?.startsWith("image/") ? <ChatImage className="cv-image-thumb" src={attachmentUrl(file)} alt={file.name} /> : <IconSpan name="paperclip" />}
                  <span className="cv-chip__name">{truncate(file.name || 'file', 28)}</span>
                  {Number.isFinite(Number(file.size)) && <span className="cv-chip__size">{formatBytes(file.size)}</span>}
                  <button
                    type="button"
                    className="icon-btn cv-chip__remove"
                    aria-label={`Remove ${file.name || 'file'}`}
                    onClick={() => setAttached((list) => list.filter((_, i) => i !== index))}
                  >
                    <span aria-hidden="true">×</span>
                  </button>
                </span>
              ))}
            </div>
          )}

          <textarea
            ref={textareaRef}
            className="cv-composer__input"
            rows={1}
            placeholder="Message LEO…"
            aria-label="Message"
            aria-describedby="cv-composer-shortcuts"
            aria-autocomplete="list"
            aria-controls="cv-palette"
            aria-expanded={palette.open}
            aria-activedescendant={palette.open ? `cv-palette-${palette.index}` : undefined}
            value={draft}
            onChange={(event) => {
              const value = event.target.value;
              setDraft(value);
              updatePalette(value);
            }}
            onKeyDown={onComposerKeyDown}
          />

          <div className="cv-composer__toolbar">
            <button type="button" className="btn cv-attach" aria-label="Attach files" onClick={() => fileInputRef.current?.click()}>
              <IconSpan name="paperclip" />
              Attach
            </button>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              hidden
              aria-hidden="true"
              tabIndex={-1}
              onChange={(event) => {
                void handleFiles(event.target.files);
                event.target.value = '';
              }}
            />
            {models.error ? (
              <button type="button" className="btn cv-model" onClick={models.reload}>Retry models</button>
            ) : (
              <button type="button" className="cv-model" aria-haspopup="dialog"
                title="Choose the default model for all chats and channels"
                disabled={streaming || switching || models.loading}
                onClick={() => window.openLeoModelPicker(choices, selected, chooseModel)}>
                <span>{choices.find(m => m.name === selected)?.model || selected || 'Choose model'}</span>
                <span aria-hidden="true">⌄</span>
              </button>
            )}
            <p className="cv-composer__hint" id="cv-composer-shortcuts">
              <span><kbd>/</kbd> commands</span>
              <span><kbd>Shift+Enter</kbd> new line</span>
            </p>
            <button
              type="button"
              className={`btn cv-send${streaming ? ' cv-send--stop' : ''}`}
              aria-label={streaming ? 'Stop' : 'Send message'}
              title={streaming ? 'Stop response' : 'Send message (Enter)'}
              disabled={!streaming && (switching || !sendEnabled)}
              onClick={() => (streaming ? void stop() : send())}
            >
              {streaming ? 'Stop' : 'Send'}
              <IconSpan name={streaming ? 'stop' : 'arrow-up'} />
            </button>
          </div>

          {palette.open && (
            <div ref={paletteRef} className="cv-palette glass--sheet" id="cv-palette" role="listbox" aria-label="Slash commands">
              {palette.matches.map((command, index) => (
                <button
                  key={`${command.name}-${index}`}
                  type="button"
                  role="option"
                  id={`cv-palette-${index}`}
                  className="cv-palette__item"
                  aria-selected={index === palette.index}
                  onMouseDown={(event) => {
                    event.preventDefault(); // keep focus in the textarea
                    chooseCommand(index);
                  }}
                >
                  <span className="cv-palette__name">/{command.name}</span>
                  <span className="cv-palette__help">{truncate(command.help || '', 64)}</span>
                  {command.args_hint && <span className="cv-palette__args">{command.args_hint}</span>}
                </button>
              ))}
            </div>
          )}
        </div>
      </section>

      {/* The conversation title is context for the thread, not a second header. */}
      {activeConv && <span className="sr-only">Conversation: {String(activeConv.title || activeConv.subject || activeId)}</span>}
    </div>
  );
}

// ---------------------------------------------------------------------------
// One thread entry
// ---------------------------------------------------------------------------

function groupToolCalls(entries: Entry[]): (Entry | Extract<Entry, { kind: 'tool' }>[])[] {
  const groups: (Entry | Extract<Entry, { kind: 'tool' }>[])[] = [];
  for (const entry of entries) {
    if (entry.kind === 'message' && entry.role === 'assistant' && !entry.content.trim() && !entry.meta && !entry.time && !entry.files?.length) continue;
    const last = groups[groups.length - 1];
    if (entry.kind === 'tool' && Array.isArray(last)) last.push(entry);
    else groups.push(entry.kind === 'tool' ? [entry] : entry);
  }
  return groups;
}

function attachmentUrl(file: Attachment) {
  return '/attachments/' + encodeURIComponent(file.id) + '/content';
}

function ThreadEntry({ entry, onRetry }: { entry: Entry; onRetry: () => void }) {
  switch (entry.kind) {
    case 'message':
      return (
        <article className={`cv-msg cv-msg--${entry.role}`}>
          <div className="cv-msg__head" title={entry.meta || undefined}>
            {entry.time && <span className="cv-msg__time">{entry.time}</span>}
            <span className="cv-msg__role">{entry.role === 'user' ? 'You' : 'LEO'}</span>
          </div>
          <div className={`cv-msg__content${entry.streaming ? ' is-streaming' : ''}`}>
            <MarkdownLite text={entry.content} />
            {Array.isArray(entry.files) && entry.files.filter(file => file?.id).map(file =>
              file.mime?.startsWith('image/') ? <ChatImage key={file.id} className="cv-message-image" src={attachmentUrl(file)} alt={file.name || 'Attached image'} /> :
                <span key={file.id} className="cv-chip">{file.name || 'Attachment'}</span>
            )}
          </div>
        </article>
      );
    case 'notice':
      return <Notice text={entry.text} tone={entry.tone} onRetry={entry.retry ? onRetry : undefined} />;
    case 'reasoning':
      return <ReasoningPanel text={entry.text} state={entry.state} />;
    case 'tool':
      return <ToolRow entry={entry} />;
    case 'approval':
      return <ApprovalCard approval={{ id: entry.approvalId, name: entry.name, action: entry.action, risk: entry.risk, reason: entry.reason, resource: entry.resource, metadata: entry.metadata }} />;
    default:
      return null;
  }
}
