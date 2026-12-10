/* Tools view: the tool catalog with search, a per-tool parameter form and an
 * execute panel.
 *
 * Data flow:
 *   GET  /tools                    -> { tools: [ToolSpec] }
 *   POST /tools/{name}/execute     -> ToolResult
 *        body: { arguments, dry_run, approval_id? }
 *
 * Error mapping for execute:
 *   409  approval required  - the detail text names the approval id; show an
 *        inline card that links to the Approvals view. The id is remembered
 *        and sent back only because the server gave it to us, and only for the
 *        exact call (arguments + dry-run flag) it was issued for.
 *   429  rate limited       - Retry-After is not readable through the JSON
 *        wrapper, so the wait is derived from metadata.quota.reset_at; the
 *        Execute button stays disabled until the wait ends.
 *   404  unknown tool / 400 invalid arguments - shown inline.
 *
 * Server-derived text is always rendered as React text children, never HTML.
 */

import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from 'react';
import { get, post, isAbortError } from '@/lib/api';
import { detailText, statusTone, type Tone } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { useShell } from '@/shell/ViewContext';
import { Badge, EmptyState, ErrorState } from '@/shell/primitives';
import { Icon } from '@/lib/icons';
import { GlassButton } from '@/components/liquid-glass';

/* ------------------------------------------------------------------ types */

export type Tool = {
  name?: string;
  description?: string;
  category?: string;
  risk?: string;
  version?: string;
  input_schema?: unknown;
  [key: string]: unknown;
};

type ToolsPayload = { tools?: Tool[] };

type FieldValue = string | boolean;
type ArgumentValues = Record<string, FieldValue>;
type ArgumentErrors = Record<string, string>;

export type ArgumentSpec = { name: string; required: boolean; type: string };

export type CollectResult =
  | { ok: true; args: Record<string, unknown> }
  | { ok: false; errors: ArgumentErrors; firstBad: string };

type Outcome =
  | { kind: 'idle' }
  | { kind: 'pending' }
  | { kind: 'result'; payload: unknown; wasDryRun: boolean }
  | { kind: 'approval'; message: string; approvalId: string }
  | { kind: 'notice'; tone: 'warning' | 'danger'; title: string; message: string };

/* ---------------------------------------------------------------- helpers */

export function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/** "input_schema" -> "Input schema"; "" for an empty key. */
export function humanize(key: string): string {
  const words = String(key).replace(/[_-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

/** Pretty JSON for an opaque value; never throws on cycles. */
export function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** JSON-schema type of one property, as a short label. */
export function typeOf(spec: unknown): string {
  if (!isPlainObject(spec)) return '';
  if (Array.isArray(spec.type)) return spec.type.filter((t): t is string => typeof t === 'string').join(' | ');
  if (typeof spec.type === 'string') return spec.type;
  if (spec.enum) return 'enum';
  return '';
}

export function schemaProperties(schema: unknown): Record<string, unknown> {
  return isPlainObject(schema) && isPlainObject(schema.properties) ? schema.properties : {};
}

export function requiredNames(schema: unknown): string[] {
  return isPlainObject(schema) && Array.isArray(schema.required)
    ? schema.required.filter((n): n is string => typeof n === 'string')
    : [];
}

/** Local catalog filter: name, description, category, risk and parameter names. */
export function matchesTool(tool: Tool, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const haystack = [
    tool?.name,
    tool?.description,
    tool?.category,
    tool?.risk,
    ...Object.keys(schemaProperties(tool?.input_schema)),
  ]
    .filter((v): v is string => typeof v === 'string')
    .join(' ')
    .toLowerCase();
  return haystack.includes(needle);
}

/** Semantic tone for a ToolResult decision. */
export function decisionTone(decision: string, success: boolean): Tone {
  const value = String(decision || '').toLowerCase();
  if (/deny|denied|block|error|fail|unknown/.test(value)) return 'danger';
  if (/rate|limit|pending|approval|wait/.test(value)) return 'warning';
  if (/allow|ok|success|complete|dry/.test(value) || !value) return success ? 'success' : 'danger';
  return success ? 'success' : 'danger';
}

export function formatDuration(ms: unknown): string {
  const value = Number(ms);
  if (!Number.isFinite(value)) return '';
  return value < 1000 ? `${Math.round(value)} ms` : `${(value / 1000).toFixed(1)} s`;
}

/** The approval id named in a 409 message, or "". */
export function approvalIdFromMessage(message: string): string {
  const match = /approval required:\s*([^\s,;]+)/i.exec(String(message || ''));
  return match ? match[1] : '';
}

/**
 * Seconds to wait after a 429. The body is the ToolResult itself, so the wait
 * comes from metadata.quota.reset_at (seconds since the epoch); 30s otherwise.
 */
export function retrySeconds(detail: unknown, now: number = Date.now()): number {
  const quota = isPlainObject(detail) && isPlainObject(detail.metadata) && isPlainObject(detail.metadata.quota)
    ? detail.metadata.quota
    : null;
  const resetAt = quota ? Number(quota.reset_at) : NaN;
  if (Number.isFinite(resetAt)) return Math.max(1, Math.ceil(resetAt - now / 1000));
  return 30;
}

/** Seed the argument editor from the schema's declared properties. */
export function initialArguments(schema: unknown): ArgumentValues {
  const values: ArgumentValues = {};
  for (const [name, spec] of Object.entries(schemaProperties(schema))) {
    values[name] = typeOf(spec) === 'boolean' ? false : '';
  }
  return values;
}

/** Parse one editor value according to its schema type. */
export function readField(type: string, raw: FieldValue): { ok: boolean; value?: unknown; error?: string } {
  if (type === 'boolean') return { ok: true, value: Boolean(raw) };
  const text = String(raw ?? '').trim();
  if (type === 'number' || type === 'integer') {
    if (!text) return { ok: true, value: undefined };
    const num = Number(text);
    if (!Number.isFinite(num)) return { ok: false, error: 'Enter a number.' };
    return { ok: true, value: num };
  }
  if (type === 'array' || type === 'object') {
    if (!text) return { ok: true, value: undefined };
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      return { ok: false, error: 'Enter valid JSON.' };
    }
    if (type === 'array' && !Array.isArray(parsed)) return { ok: false, error: 'Expected a JSON array.' };
    if (type === 'object' && !isPlainObject(parsed)) return { ok: false, error: 'Expected a JSON object.' };
    return { ok: true, value: parsed };
  }
  // string (and anything unrecognized): the raw text, untrimmed.
  return { ok: true, value: String(raw ?? '') };
}

/**
 * Read the form into an arguments object. Reports every bad field at once and
 * names the first one so the caller can focus it.
 */
export function collectArguments(specs: ArgumentSpec[], values: ArgumentValues): CollectResult {
  const args: Record<string, unknown> = {};
  const errors: ArgumentErrors = {};
  let firstBad = '';
  for (const spec of specs) {
    const outcome = readField(spec.type, values[spec.name]);
    if (!outcome.ok) {
      errors[spec.name] = outcome.error || 'Invalid value.';
      firstBad = firstBad || spec.name;
      continue;
    }
    const value = outcome.value;
    const missing = value === undefined
      || (typeof value === 'string' && !value.trim())
      || (Array.isArray(value) && !value.length);
    if (spec.required && missing) {
      errors[spec.name] = `${spec.name} is required.`;
      firstBad = firstBad || spec.name;
      continue;
    }
    if (missing) continue; // optional and untouched
    args[spec.name] = value;
  }
  if (firstBad) return { ok: false, errors, firstBad };
  return { ok: true, args };
}

/* --------------------------------------------------------------- rendering */

/** One value for a human: primitives as text, objects as key/value rows,
 * long text as a scrollable <pre>. Depth is capped so a deep tree cannot
 * explode the panel. */
function ValueView({ value, depth = 0 }: { value: unknown; depth?: number }): ReactNode {
  if (value === null || value === undefined) return <span className="tl-empty">None</span>;
  if (typeof value === 'boolean') {
    return <span className={`tl-chip${value ? ' tl-chip--ok' : ''}`}>{value ? 'true' : 'false'}</span>;
  }
  if (typeof value === 'number') return <span className="tl-num">{String(value)}</span>;
  if (typeof value === 'string') {
    if (value.length > 280 || (value.match(/\n/g) || []).length > 4) {
      return <pre className="tl-pre" tabIndex={0}>{value}</pre>;
    }
    return <span className="tl-text">{value}</span>;
  }
  if (Array.isArray(value)) {
    if (!value.length) return <span className="tl-empty">Empty list</span>;
    const allScalar = value.every((item) => item === null || ['string', 'number', 'boolean'].includes(typeof item));
    const allShort = value.every((item) => typeof item !== 'string' || item.length < 60);
    if (allScalar && allShort) {
      return (
        <span className="tl-chips">
          {value.map((item, index) => (
            <span key={index} className="tl-chip">{String(item)}</span>
          ))}
        </span>
      );
    }
    return (
      <ol className="tl-ordered">
        {value.map((item, index) => (
          <li key={index}><ValueView value={item} depth={depth + 1} /></li>
        ))}
      </ol>
    );
  }
  if (isPlainObject(value)) {
    const keys = Object.keys(value);
    if (!keys.length) return <span className="tl-empty">Empty object</span>;
    if (depth >= 2) return <pre className="tl-pre" tabIndex={0}>{prettyJson(value)}</pre>;
    return (
      <dl className="tl-kv">
        {keys.map((key) => (
          <KeyValue key={key} label={humanize(key)}>
            <ValueView value={value[key]} depth={depth + 1} />
          </KeyValue>
        ))}
      </dl>
    );
  }
  return <span className="tl-text">{String(value)}</span>;
}

/** A dt/dd pair; a fragment keeps the dl's grid rows adjacent. */
function KeyValue({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="tl-kv__key">{label}</dt>
      <dd className="tl-kv__value">{children}</dd>
    </>
  );
}

/** A boolean switch; `.switch` styling comes from components.css. */
function SwitchControl({
  id,
  label,
  checked,
  onChange,
  registerFocus,
}: {
  id?: string;
  label: string;
  checked: boolean;
  onChange: (next: boolean) => void;
  registerFocus?: (el: HTMLButtonElement | null) => void;
}) {
  return (
    <span className="tl-switch-row">
      <button
        ref={registerFocus}
        id={id}
        type="button"
        className="switch"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        onClick={() => onChange(!checked)}
      />
      <span className="tl-switch__state" aria-hidden>{checked ? 'on' : 'off'}</span>
    </span>
  );
}

/** One generated argument field. */
function ArgumentField({
  name,
  spec,
  required,
  value,
  error,
  onChange,
  registerFocus,
}: {
  name: string;
  spec: unknown;
  required: boolean;
  value: FieldValue;
  error?: string;
  onChange: (next: FieldValue) => void;
  registerFocus: (el: HTMLElement | null) => void;
}) {
  const id = useId();
  const errorId = `${id}-error`;
  const type = typeOf(spec);
  const description = isPlainObject(spec) && typeof spec.description === 'string' ? spec.description : '';
  const text = typeof value === 'boolean' ? '' : value;
  const shared = {
    id,
    'aria-invalid': error ? true : undefined,
    'aria-describedby': error ? errorId : undefined,
  } as const;

  let control: ReactNode;
  if (type === 'boolean') {
    control = (
      <SwitchControl
        id={id}
        label={name}
        checked={Boolean(value)}
        onChange={onChange}
        registerFocus={registerFocus}
      />
    );
  } else if (type === 'number' || type === 'integer') {
    control = (
      <input
        {...shared}
        ref={registerFocus}
        className="field"
        type="number"
        step={type === 'integer' ? '1' : 'any'}
        autoComplete="off"
        value={text}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  } else if (type === 'array' || type === 'object') {
    control = (
      <textarea
        {...shared}
        ref={registerFocus}
        className="field tl-mono"
        rows={3}
        spellCheck={false}
        placeholder={type === 'array' ? 'JSON array, e.g. ["a", "b"]' : 'JSON object, e.g. {"key": "value"}'}
        value={text}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  } else {
    control = (
      <input
        {...shared}
        ref={registerFocus}
        className="field"
        type="text"
        autoComplete="off"
        value={text}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  }

  return (
    <div className="tl-field">
      <div className="tl-field__label">
        <label className="tl-field__name" htmlFor={id}>{name}</label>
        {required ? <span className="tl-field__req">required</span> : null}
        {type ? <span className="tl-chip tl-chip--type">{type}</span> : null}
      </div>
      {control}
      {description ? <p className="tl-field__hint">{description}</p> : null}
      {error ? <p className="tl-field__error" id={errorId} role="alert">{error}</p> : null}
    </div>
  );
}

/** The schema's parameters as a compact table. */
function ParameterTable({ schema }: { schema: unknown }) {
  const properties = schemaProperties(schema);
  const required = useMemo(() => new Set(requiredNames(schema)), [schema]);
  const entries = Object.entries(properties);
  if (!entries.length) return <p className="tl-muted">This tool takes no parameters.</p>;
  return (
    <table className="tl-table">
      <caption className="tl-table__caption">Parameters</caption>
      <thead>
        <tr>
          <th scope="col">Name</th>
          <th scope="col">Type</th>
          <th scope="col">Required</th>
          <th scope="col">Description</th>
        </tr>
      </thead>
      <tbody>
        {entries.map(([name, spec]) => (
          <tr key={name}>
            <td><code className="tl-code">{name}</code></td>
            <td><span className="tl-chip tl-chip--type">{typeOf(spec) || 'any'}</span></td>
            <td>
              {required.has(name)
                ? <Badge tone="warning">required</Badge>
                : <span className="tl-muted">optional</span>}
            </td>
            <td className="tl-table__desc">
              {isPlainObject(spec) && typeof spec.description === 'string' ? spec.description : '—'}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** One catalog entry: a pressed-state button with name, risk and chips. */
function ToolCard({ tool, pressed, onSelect }: { tool: Tool; pressed: boolean; onSelect: () => void }) {
  const name = String(tool?.name || '');
  const params = schemaProperties(tool?.input_schema);
  const chips: ReactNode[] = [];
  if (tool?.category) chips.push(<span key="category" className="tl-chip">{String(tool.category)}</span>);
  for (const [param, spec] of Object.entries(params)) {
    const type = typeOf(spec);
    chips.push(
      <span key={`param:${param}`} className="tl-chip tl-chip--type">{type ? `${param}: ${type}` : param}</span>,
    );
  }
  const risk = String(tool?.risk || 'low');
  const tone = statusTone(risk);
  return (
    <button
      type="button"
      className="card tl-card"
      aria-pressed={pressed}
      data-tool-name={name}
      onClick={onSelect}
    >
      <span className="tl-card__head">
        <span className="tl-card__name">{name || 'Unnamed tool'}</span>
        <Badge tone={tone}>{`${risk} risk`}</Badge>
      </span>
      <span className="tl-card__desc">{tool?.description ? String(tool.description) : 'No description.'}</span>
      {chips.length ? <span className="tl-chips">{chips}</span> : null}
    </button>
  );
}

/** A finished ToolResult: decision, timing, output and metadata. */
function ResultOutcome({ payload, wasDryRun }: { payload: unknown; wasDryRun: boolean }) {
  if (!isPlainObject(payload)) {
    return (
      <>
        <h4 className="tl-result__title">Result</h4>
        <ValueView value={payload} />
      </>
    );
  }
  const decision = String(payload.decision || (payload.success ? 'completed' : 'failed'));
  const success = payload.success !== false;
  const tone = decisionTone(decision, success);
  const duration = formatDuration(payload.duration_ms);

  return (
    <>
      <h4 className="tl-result__title">Result</h4>
      <div className="tl-result__head">
        <Badge tone={tone}>{decision.replace(/_/g, ' ')}</Badge>
        {wasDryRun ? <Badge tone="info">dry run</Badge> : null}
        {duration ? <span className="tl-result__meta">{duration}</span> : null}
      </div>
      {payload.error ? <p className="tl-error-text">{String(payload.error)}</p> : null}
      {'output' in payload && (
        <div className="tl-result__block">
          <h5 className="tl-result__label">Output</h5>
          <ValueView value={payload.output} />
        </div>
      )}
      {isPlainObject(payload.metadata) && Object.keys(payload.metadata).length > 0 && (
        <details className="tl-meta">
          <summary className="tl-meta__summary">Metadata</summary>
          <ValueView value={payload.metadata} />
        </details>
      )}
      {payload.call_id ? <p className="tl-result__meta">{`call ${String(payload.call_id)}`}</p> : null}
    </>
  );
}

/** The execute panel's outcome region, driven by the last request's result. */
function OutcomeView({ outcome, onOpenApprovals }: { outcome: Outcome; onOpenApprovals: () => void }) {
  switch (outcome.kind) {
    case 'idle':
      return null;
    case 'pending':
      return (
        <div className="tl-pending" aria-busy="true">
          <span className="skeleton skeleton--text" />
          <span className="skeleton skeleton--text tl-skeleton__short" />
        </div>
      );
    case 'result':
      return <ResultOutcome payload={outcome.payload} wasDryRun={outcome.wasDryRun} />;
    case 'approval':
      return (
        <div className="card tl-approval" role="alert">
          <div className="tl-approval__head">
            <Icon name="approvals" />
            <span className="tl-approval__title">Approval required</span>
          </div>
          <p className="tl-approval__text">
            {outcome.message || 'A human must approve this tool call before it can run.'}
          </p>
          {outcome.approvalId && (
            <p className="tl-approval__id">
              <span className="tl-kv__key">Approval</span>
              <code className="tl-code">{outcome.approvalId}</code>
            </p>
          )}
          <p className="tl-approval__hint">Review and resolve it in Approvals, then run the tool again.</p>
          <button type="button" className="btn btn--primary" onClick={onOpenApprovals}>Open Approvals</button>
        </div>
      );
    case 'notice':
      return (
        <div className={`card tl-notice tl-notice--${outcome.tone}`} role="alert">
          <div className="tl-notice__head">
            <Icon name={outcome.tone === 'danger' ? 'alert' : 'warning'} />
            <span className="tl-notice__title">{outcome.title}</span>
          </div>
          {outcome.message ? <p className="tl-notice__text">{outcome.message}</p> : null}
        </div>
      );
    default:
      return null;
  }
}

/* --------------------------------------------------------------- detail */

type ApprovalCache = Map<string, { id: string; signature: string }>;

/**
 * The selected tool: its parameters, the argument form, dry-run switch and
 * the execute panel. Mounted with `key={name}` so every selection starts from
 * a clean form and aborts the previous request.
 */
function ToolDetail({
  tool,
  dryRun,
  onDryRunChange,
  rateLimitedUntil,
  onRateLimited,
  approvalIds,
  onOpenApprovals,
}: {
  tool: Tool;
  dryRun: boolean;
  onDryRunChange: (next: boolean) => void;
  rateLimitedUntil: number;
  onRateLimited: (until: number) => void;
  approvalIds: ApprovalCache;
  onOpenApprovals: () => void;
}) {
  const name = String(tool.name);
  const schema = tool.input_schema;
  const specs = useMemo<ArgumentSpec[]>(
    () =>
      Object.entries(schemaProperties(schema)).map(([param, spec]) => ({
        name: param,
        required: requiredNames(schema).includes(param),
        type: typeOf(spec),
      })),
    [schema],
  );

  const [values, setValues] = useState<ArgumentValues>(() => initialArguments(schema));
  const [errors, setErrors] = useState<ArgumentErrors>({});
  const [outcome, setOutcome] = useState<Outcome>({ kind: 'idle' });
  const [executing, setExecuting] = useState(false);
  const [clock, setClock] = useState(() => Date.now());

  const execRef = useRef<AbortController | null>(null);
  const busy = useRef(false);
  const mounted = useRef(true);
  const controls = useRef(new Map<string, HTMLElement | null>());

  // Abort the in-flight execute on unmount; ignore late responses.
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      execRef.current?.abort();
    };
  }, []);

  // Tick once a second while a rate limit counts down.
  useEffect(() => {
    if (!rateLimitedUntil || rateLimitedUntil <= Date.now()) return;
    const id = setInterval(() => {
      const now = Date.now();
      setClock(now);
      if (now >= rateLimitedUntil) clearInterval(id);
    }, 1000);
    return () => clearInterval(id);
  }, [rateLimitedUntil]);

  const secondsLeft = rateLimitedUntil > clock ? Math.ceil((rateLimitedUntil - clock) / 1000) : 0;

  async function run() {
    if (busy.current) return;
    const collected = collectArguments(specs, values);
    if (!collected.ok) {
      setErrors(collected.errors);
      controls.current.get(collected.firstBad)?.focus();
      return;
    }
    setErrors({});

    execRef.current?.abort();
    const controller = new AbortController();
    execRef.current = controller;
    busy.current = true;
    setExecuting(true);
    setOutcome({ kind: 'pending' });

    const wasDryRun = dryRun;
    const body: Record<string, unknown> = { arguments: collected.args, dry_run: wasDryRun };
    // An approval id is bound to the EXACT call it was issued for. Reuse it
    // only when the arguments (and dry-run flag) are unchanged; otherwise a
    // retry with edited arguments would present a stale, digest-bound id.
    const signature = JSON.stringify([collected.args, wasDryRun]);
    const cached = approvalIds.get(name);
    const approvalId = cached && cached.signature === signature ? cached.id : '';
    if (cached && !approvalId) approvalIds.delete(name); // arguments changed
    if (approvalId) body.approval_id = approvalId;

    try {
      const payload = await post<unknown>(`/tools/${encodeURIComponent(name)}/execute`, body, {
        signal: controller.signal,
      });
      if (!mounted.current || controller.signal.aborted) return;
      approvalIds.delete(name); // the call got through; the id is spent
      setOutcome({ kind: 'result', payload, wasDryRun });
    } catch (err) {
      if (!mounted.current || controller.signal.aborted || isAbortError(err)) return;
      const e = err as { status?: number; detail?: unknown; message?: string };
      const status = Number(e?.status) || 0;
      const detail = e?.detail;
      if (status === 409) {
        const message = detailText(detail) || e?.message || '';
        const approvalId = approvalIdFromMessage(message);
        // Remember only an id the server actually sent.
        if (approvalId) approvalIds.set(name, { id: approvalId, signature });
        setOutcome({ kind: 'approval', message, approvalId });
      } else if (status === 429) {
        const seconds = retrySeconds(detail);
        onRateLimited(Date.now() + seconds * 1000);
        setOutcome({
          kind: 'notice',
          tone: 'warning',
          title: 'Rate limited',
          message: `The tool budget is exhausted. Try again in ${seconds}s.`,
        });
      } else if (status === 404) {
        setOutcome({
          kind: 'notice',
          tone: 'danger',
          title: 'Unknown tool',
          message: 'This tool is no longer available. Refresh the list and pick another.',
        });
      } else if (status === 400) {
        setOutcome({
          kind: 'notice',
          tone: 'danger',
          title: 'Invalid arguments',
          message: detailText(detail) || e?.message || 'The tool rejected the arguments.',
        });
      } else {
        setOutcome({
          kind: 'notice',
          tone: 'danger',
          title: 'Execution failed',
          message: e?.message || 'The tool did not complete.',
        });
      }
    } finally {
      busy.current = false;
      if (mounted.current && !controller.signal.aborted) setExecuting(false);
    }
  }

  return (
    <>
      <div className="tl-detail__head">
        <div className="tl-detail__titles">
          <h3 className="tl-detail__title">{name}</h3>
          <div className="tl-detail__meta">
            <Badge tone={statusTone(String(tool.risk || 'low'))}>{`${String(tool.risk || 'low')} risk`}</Badge>
            {tool.version ? <span className="tl-muted">{`v${String(tool.version)}`}</span> : null}
            {tool.category ? <span className="tl-chip">{String(tool.category)}</span> : null}
          </div>
        </div>
        {tool.description ? <p className="tl-detail__sub">{String(tool.description)}</p> : null}
      </div>

      <form
        className="tl-form"
        noValidate
        onSubmit={(event) => {
          event.preventDefault();
          void run();
        }}
      >
        {specs.length ? (
          specs.map((spec) => (
            <ArgumentField
              key={spec.name}
              name={spec.name}
              spec={schemaProperties(schema)[spec.name]}
              required={spec.required}
              value={values[spec.name] ?? ''}
              error={errors[spec.name]}
              onChange={(next) => setValues((current) => ({ ...current, [spec.name]: next }))}
              registerFocus={(el) => controls.current.set(spec.name, el)}
            />
          ))
        ) : (
          <p className="tl-muted">No arguments needed.</p>
        )}

        <ParameterTable schema={schema} />

        <div className="tl-actions">
          <span className="tl-dry">
            <SwitchControl label="Dry run" checked={dryRun} onChange={onDryRunChange} />
            <span className="tl-dry__label" aria-hidden>Dry run</span>
          </span>
          <GlassButton
            type="submit"
            size="sm"
            icon={<Icon name="play" />}
            iconPosition="start"
            disabled={executing || secondsLeft > 0}
          >
            Execute
          </GlassButton>
        </div>

        <p className="tl-rate" role="status" aria-live="polite">
          {secondsLeft > 0 ? `Rate limited. Execute re-enables in ${secondsLeft}s.` : ''}
        </p>
      </form>

      <section className="tl-result" aria-label="Tool result" aria-live="polite">
        <OutcomeView outcome={outcome} onOpenApprovals={onOpenApprovals} />
      </section>
    </>
  );
}

/* ------------------------------------------------------------------ view */

export default function ToolsView() {
  const catalog = useApi((signal) => get<ToolsPayload>('/tools', { signal }), []);
  const { go } = useShell();

  const [query, setQuery] = useState('');
  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [dryRun, setDryRun] = useState(false);
  const [rateLimitedUntil, setRateLimitedUntil] = useState(0);
  // Approval ids keyed by tool name; filled only from a server 409.
  const approvalIds = useRef<ApprovalCache>(new Map());

  const tools = useMemo(() => (Array.isArray(catalog.data?.tools) ? catalog.data.tools : []), [catalog.data]);
  const filtered = useMemo(() => tools.filter((tool) => matchesTool(tool, query)), [tools, query]);
  const selected = useMemo(
    () => tools.find((tool) => String(tool?.name || '') === selectedName) ?? null,
    [tools, selectedName],
  );

  // Keep a selection only if the tool survived a reload.
  useEffect(() => {
    if (selectedName && !tools.some((tool) => String(tool?.name || '') === selectedName)) {
      setSelectedName(null);
    }
  }, [tools, selectedName]);

  const trimmed = query.trim();
  const countLabel = catalog.error
    ? ''
    : catalog.loading && !catalog.data
      ? ''
      : trimmed
        ? `${filtered.length} of ${tools.length} tools`
        : `${tools.length} tool${tools.length === 1 ? '' : 's'}`;

  return (
    <div className="tools-view">
      <div className="tl-toolbar">
        <h2 className="tl-toolbar__title">Tools</h2>
        <div className="tl-search">
          <span className="tl-icon" aria-hidden><Icon name="search" /></span>
          <input
            className="field tl-search__input"
            type="search"
            placeholder="Search tools…"
            aria-label="Search tools"
            autoComplete="off"
            spellCheck={false}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Escape' && query) {
                event.stopPropagation();
                setQuery('');
              }
            }}
          />
        </div>
        <button type="button" className="icon-btn" aria-label="Refresh tools" onClick={catalog.reload}>
          <Icon name="refresh" />
        </button>
      </div>

      <p className="tl-count" role="status" aria-live="polite">{countLabel}</p>

      <div className="tl-body">
        <section className="tl-list-host" aria-label="Tool catalog">
          <div className="tl-catalog" aria-busy={catalog.loading}>
            {catalog.loading ? (
              <>
                {[0, 1, 2, 3].map((index) => (
                  <div key={index} className="card tl-skeleton" aria-hidden>
                    <div className="skeleton skeleton--text tl-skeleton__title" />
                    <div className="skeleton skeleton--text" />
                    <div className="skeleton skeleton--text tl-skeleton__short" />
                  </div>
                ))}
              </>
            ) : catalog.error ? (
              <ErrorState title="Tools could not load" message={catalog.error.message} onRetry={catalog.reload} />
            ) : !tools.length ? (
              <EmptyState
                icon="tools"
                title="No tools registered"
                hint="Tools appear here once the LEO registry has entries."
              />
            ) : !filtered.length ? (
              <EmptyState
                icon="search"
                title="No matching tools"
                hint={`Nothing matches “${trimmed}”. Try a broader term.`}
              />
            ) : (
              filtered.map((tool, index) => {
                const name = String(tool?.name || '');
                return (
                  <ToolCard
                    // Names should be unique; the index keeps a duplicate safe anyway.
                    key={`${name}:${index}`}
                    tool={tool}
                    pressed={selectedName === name}
                    onSelect={() => setSelectedName(name)}
                  />
                );
              })
            )}
          </div>
        </section>

        <aside className="tl-detail" aria-label="Tool details">
          {selected ? (
            <ToolDetail
              key={String(selected.name)}
              tool={selected}
              dryRun={dryRun}
              onDryRunChange={setDryRun}
              rateLimitedUntil={rateLimitedUntil}
              onRateLimited={setRateLimitedUntil}
              approvalIds={approvalIds.current}
              onOpenApprovals={() => go('approvals')}
            />
          ) : (
            <EmptyState
              icon="tools"
              title="Select a tool"
              hint="Pick a tool from the list to inspect its parameters and run it."
            />
          )}
        </aside>
      </div>
    </div>
  );
}
