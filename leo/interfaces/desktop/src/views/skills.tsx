/* Skills view: the skill catalog grouped by category, with local search,
 * a detail panel and a run sheet.
 *
 * Data flow:
 *   GET  /skills             -> { skills: [SkillManifest + registry fields] }
 *   POST /skills/{name}/run  -> { result }   (SkillRunRequest: { arguments })
 *
 * All filtering is local: the catalog is loaded once and searched in memory.
 * Server-derived text is always rendered as React text children, never as
 * HTML; a structured result renders as labelled fields, an opaque one as JSON
 * in a <pre>.
 */

import { Fragment, useEffect, useId, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { get, post, isAbortError } from '@/lib/api';
import { detailText, statusTone } from '@/lib/format';
import { useApi } from '@/lib/useApi';
import { useShell } from '@/shell/ViewContext';
import { Badge, EmptyState, ErrorState } from '@/shell/primitives';
import { Icon } from '@/lib/icons';
import { GlassButton } from '@/components/liquid-glass';

/** A manifest row: the documented fields plus whatever the registry adds. */
type Skill = {
  name?: string;
  description?: string;
  version?: string;
  category?: string;
  ecosystem?: string;
  source?: string;
  status?: string;
  enabled?: boolean;
  health?: string;
  permissions?: string[];
  dependencies?: string[];
  input_schema?: unknown;
  output_schema?: unknown;
  [key: string]: unknown;
};

type SkillsPayload = { skills?: Skill[] };

// Focusable elements the run sheet's Tab trap cycles through.
const FOCUSABLE = 'button:not(:disabled), input, select, textarea, [tabindex]:not([tabindex="-1"])';

/* ------------------------------------------------------------------ helpers */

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

/** Local catalog filter: name, description, category, ecosystem, perms, deps. */
export function matchesSkill(skill: Skill, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  const haystack = [
    skill?.name,
    skill?.description,
    skill?.category,
    skill?.ecosystem,
    ...(Array.isArray(skill?.permissions) ? skill.permissions : []),
    ...(Array.isArray(skill?.dependencies) ? skill.dependencies : []),
  ]
    .filter((value): value is string => typeof value === 'string')
    .join(' ')
    .toLowerCase();
  return haystack.includes(needle);
}

/** Group by category, categories sorted alphabetically; order inside stays. */
export function groupSkills(items: Skill[]): [string, Skill[]][] {
  const groups = new Map<string, Skill[]>();
  for (const skill of items) {
    const category = String(skill?.category || 'General');
    const group = groups.get(category);
    if (group) group.push(skill);
    else groups.set(category, [skill]);
  }
  return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b));
}

/** Everything but the two schemas, which get their own readable sections. */
export function genericFields(skill: Skill): Record<string, unknown> {
  const generic: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(skill)) {
    if (key === 'input_schema' || key === 'output_schema') continue;
    generic[key] = value;
  }
  return generic;
}

/** Seed the arguments editor with the schema's declared properties. */
export function seedArguments(schema: unknown): Record<string, unknown> {
  const properties = isPlainObject(schema) && isPlainObject(schema.properties) ? schema.properties : {};
  const seed: Record<string, unknown> = {};
  for (const [key, spec] of Object.entries(properties)) {
    if (!isPlainObject(spec)) continue;
    if (spec.type === 'string') seed[key] = '';
    else if (spec.type === 'number' || spec.type === 'integer') seed[key] = 0;
    else if (spec.type === 'boolean') seed[key] = false;
    else if (spec.type === 'array') seed[key] = [];
    else if (spec.type === 'object') seed[key] = {};
  }
  return seed;
}

/** Parse the editor text: a JSON object, or the sentence explaining why not. */
export function parseArguments(text: string): { args: Record<string, unknown> } | { error: string } {
  try {
    const args: unknown = text.trim() ? JSON.parse(text) : {};
    if (!isPlainObject(args)) return { error: 'Arguments must be a JSON object.' };
    return { args };
  } catch (err) {
    return { error: err instanceof SyntaxError ? 'Arguments are not valid JSON.' : (err as Error).message };
  }
}

/** The API wraps the skill output in { result }; unwrap when it does. */
export function resultOf(response: unknown): unknown {
  return isPlainObject(response) && 'result' in response ? response.result : response;
}

/** A run blocked on approval is not a failure: return its approval id. */
export function approvalIdOf(result: unknown): string | null {
  if (isPlainObject(result) && result.decision === 'pending' && result.approval_id) return String(result.approval_id);
  return null;
}

/** The schema's declared properties, or null when there is nothing to list. */
function schemaProperties(schema: unknown): Record<string, unknown> | null {
  if (!isPlainObject(schema) || !isPlainObject(schema.properties)) return null;
  return schema.properties;
}

/* ------------------------------------------------------------------- render */

/** One labelled value; nested objects recurse as key/value lists. */
function ValueView({ value, depth = 0 }: { value: unknown; depth?: number }): ReactNode {
  if (value === null || value === undefined || value === '') {
    return <span className="sk-kv__empty">None</span>;
  }
  if (typeof value === 'boolean') {
    return <span className={`sk-chip${value ? ' sk-chip--ok' : ''}`}>{value ? 'true' : 'false'}</span>;
  }
  if (typeof value === 'number') return <span className="sk-kv__num">{String(value)}</span>;
  if (typeof value === 'string') return <span className="sk-kv__text">{value}</span>;
  if (Array.isArray(value)) {
    if (!value.length) return <span className="sk-kv__empty">None</span>;
    const allScalar = value.every((item) => item === null || ['string', 'number', 'boolean'].includes(typeof item));
    if (allScalar) {
      return (
        <span className="sk-kv__chips">
          {value.map((item, index) => (
            <span key={index} className="sk-chip">{String(item)}</span>
          ))}
        </span>
      );
    }
    return (
      <ol className="sk-kv__list">
        {value.map((item, index) => (
          <li key={index}><ValueView value={item} depth={depth + 1} /></li>
        ))}
      </ol>
    );
  }
  if (isPlainObject(value)) {
    const keys = Object.keys(value);
    if (!keys.length) return <span className="sk-kv__empty">None</span>;
    // Beyond a couple of levels a field list stops being readable; show JSON.
    if (depth >= 2) return <pre className="sk-pre">{prettyJson(value)}</pre>;
    return (
      <dl className="sk-kv sk-kv--nested">
        {keys.map((key) => (
          <Fragment key={key}>
            <dt className="sk-kv__key">{humanize(key)}</dt>
            <dd className="sk-kv__value"><ValueView value={value[key]} depth={depth + 1} /></dd>
          </Fragment>
        ))}
      </dl>
    );
  }
  return <span className="sk-kv__text">{String(value)}</span>;
}

/** Result body: an object becomes labelled fields, anything else a <pre>. */
function ResultView({ result }: { result: unknown }) {
  if (isPlainObject(result)) {
    return (
      <dl className="sk-kv sk-kv--result">
        {Object.entries(result).map(([key, value]) => (
          <Fragment key={key}>
            <dt className="sk-kv__key">{humanize(key)}</dt>
            <dd className="sk-kv__value"><ValueView value={value} /></dd>
          </Fragment>
        ))}
      </dl>
    );
  }
  if (typeof result === 'string' && !/^\s*[[{]/.test(result)) {
    return <p className="sk-result__text">{result}</p>;
  }
  // A string that looks like JSON is shown as-is; objects/arrays are pretty.
  return <pre className="sk-pre sk-pre--result">{typeof result === 'string' ? result : prettyJson(result)}</pre>;
}

/** Schema properties as name + type chip + description, or nothing. */
function SchemaSection({ title, schema }: { title: string; schema: unknown }) {
  const properties = schemaProperties(schema);
  if (!properties) return null;
  return (
    <section className="sk-detail__section">
      <h4 className="sk-detail__section-title">{title}</h4>
      <ul className="sk-schema">
        {Object.entries(properties).map(([name, spec]) => {
          const type = isPlainObject(spec) ? spec.type : undefined;
          const description = isPlainObject(spec) && typeof spec.description === 'string' ? spec.description : '';
          return (
            <li key={name} className="sk-schema__item">
              <span className="sk-schema__name">{name}</span>
              {type ? <span className="sk-chip">{String(type)}</span> : null}
              {description ? <span className="sk-schema__desc">{description}</span> : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function SkillCard({ skill, pressed, onSelect }: { skill: Skill; pressed: boolean; onSelect: () => void }) {
  const name = String(skill?.name || '');
  const version = skill?.version ? String(skill.version) : '';
  const status = String(skill?.status || (skill?.enabled === false ? 'disabled' : ''));
  const health = skill?.health ? String(skill.health) : '';
  const ecosystem = skill?.ecosystem ? String(skill.ecosystem) : '';
  const source = skill?.source ? String(skill.source) : '';
  const permissions = Array.isArray(skill?.permissions) ? skill.permissions.map(String) : [];

  const chips: ReactNode[] = [];
  if (status) {
    chips.push(
      <Badge key="status" tone={statusTone(skill?.enabled === false ? 'disabled' : status)}>
        {skill?.enabled === false ? 'disabled' : status}
      </Badge>,
    );
  }
  if (health) {
    chips.push(<Badge key="health" tone={statusTone(health)}>{health}</Badge>);
  }
  if (ecosystem) chips.push(<span key="ecosystem" className="sk-chip">{ecosystem}</span>);
  if (source) chips.push(<span key="source" className="sk-chip">{source}</span>);
  // A skill may list the same permission twice: the index keeps keys unique.
  permissions.forEach((permission, index) => {
    chips.push(<span key={`perm:${index}:${permission}`} className="sk-chip sk-chip--perm">{permission}</span>);
  });

  return (
    <button
      type="button"
      className="card sk-card"
      aria-pressed={pressed}
      data-skill-name={name}
      onClick={onSelect}
    >
      <span className="sk-card__head">
        <span className="sk-card__name">{name || 'Unnamed skill'}</span>
        <span className="sk-card__version">{version ? `v${version}` : ''}</span>
      </span>
      <span className="sk-card__desc">{skill?.description ? String(skill.description) : 'No description.'}</span>
      {chips.length ? <span className="sk-card__chips">{chips}</span> : null}
    </button>
  );
}

/* ---------------------------------------------------------------- run sheet */

type RunState =
  | { kind: 'idle' }
  | { kind: 'pending' }
  | { kind: 'result'; result: unknown }
  | { kind: 'approval'; approvalId: string };

/** Run one skill: arguments editor, request, and the result region.
 *
 * Rendered inline as a scrim + fixed sheet, like every other sheet in the
 * shell (a view owns no shell DOM). Focus is trapped inside, Escape and the
 * scrim dismiss, and the opener regains focus. */
function RunSheet({ skill, onClose }: { skill: Skill; onClose: () => void }) {
  const { go } = useShell();
  const name = String(skill?.name || '');
  const titleId = useId();
  const formRef = useRef<HTMLFormElement>(null);
  const argsRef = useRef<HTMLTextAreaElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  const request = useRef<AbortController | null>(null);

  const [argsText, setArgsText] = useState(() => prettyJson(seedArguments(skill?.input_schema)));
  const [error, setError] = useState('');
  const [run, setRun] = useState<RunState>({ kind: 'idle' });
  const [submitting, setSubmitting] = useState(false);

  // Focus the editor on open; restore the opener's focus on close. An
  // in-flight run is aborted when the sheet goes away.
  useEffect(() => {
    returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    argsRef.current?.focus();
    return () => {
      request.current?.abort();
      const previous = returnFocus.current;
      if (previous?.isConnected) previous.focus();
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

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    // Enter can submit before the disabled button commits: guard here.
    if (submitting) return;
    setError('');

    const parsed = parseArguments(argsText);
    if ('error' in parsed) {
      setError(parsed.error);
      argsRef.current?.focus();
      return;
    }

    // A newer run supersedes the older one: its response must not land later.
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setSubmitting(true);
    setRun({ kind: 'pending' });
    try {
      // SkillRunRequest is exactly { arguments }.
      const response = await post<unknown>(
        `/skills/${encodeURIComponent(name)}/run`,
        { arguments: parsed.args },
        { signal: controller.signal },
      );
      if (controller.signal.aborted) return;
      const result = resultOf(response);
      const approvalId = approvalIdOf(result);
      setRun(approvalId ? { kind: 'approval', approvalId } : { kind: 'result', result });
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted) return;
      const e = err as { detail?: unknown; message?: string };
      setRun({ kind: 'idle' });
      setError(detailText(e?.detail) || e?.message || 'The skill did not complete.');
    } finally {
      if (!controller.signal.aborted) setSubmitting(false);
    }
  }

  return (
    <>
      <div className="sheet-scrim" onClick={onClose} aria-hidden />
      <form
        ref={formRef}
        className="sheet sheet--skills pop"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        noValidate
        onSubmit={(event) => void submit(event)}
      >
        <h2 className="sheet__title" id={titleId}>{`Run ${name}`}</h2>
        {skill?.description ? <p className="sk-sheet__desc">{String(skill.description)}</p> : null}

        <label className="sk-field">
          <span className="sk-field__label">Arguments (JSON object)</span>
          <textarea
            ref={argsRef}
            className="field sk-mono"
            rows={6}
            aria-label="Arguments (JSON object)"
            spellCheck={false}
            value={argsText}
            onChange={(event) => setArgsText(event.target.value)}
          />
        </label>

        {error ? <p className="sk-sheet__error" role="alert">{error}</p> : null}

        <div className="sk-result" role="region" aria-label="Skill result">
          {run.kind === 'pending' && (
            <div className="sk-result__pending" aria-hidden>
              <div className="skeleton skeleton--text sk-skeleton__title" />
              <div className="skeleton skeleton--text" />
            </div>
          )}
          {run.kind === 'approval' && (
            <>
              <h4 className="sk-result__title">Approval required</h4>
              <p className="sk-result__waiting">{`This skill needs your decision (approval ${run.approvalId}).`}</p>
              <GlassButton
                size="sm"
                onClick={() => {
                  onClose();
                  go('approvals');
                }}
              >
                Review in Approvals
              </GlassButton>
            </>
          )}
          {run.kind === 'result' && (
            <>
              <h4 className="sk-result__title">Result</h4>
              <ResultView result={run.result} />
            </>
          )}
        </div>

        <div className="sheet__actions">
          <button type="button" className="btn btn--secondary" onClick={onClose}>Close</button>
          <GlassButton type="submit" size="sm" disabled={submitting}>
            {submitting ? 'Running…' : 'Run'}
          </GlassButton>
        </div>
      </form>
    </>
  );
}

/* --------------------------------------------------------------------- view */

export default function SkillsView() {
  const catalog = useApi((signal) => get<SkillsPayload>('/skills', { signal }), []);
  const [query, setQuery] = useState('');
  const [selectedName, setSelectedName] = useState<string | null>(null);
  const [runTarget, setRunTarget] = useState<Skill | null>(null);

  const skills = useMemo(() => (Array.isArray(catalog.data?.skills) ? catalog.data.skills : []), [catalog.data]);
  const filtered = useMemo(() => skills.filter((skill) => matchesSkill(skill, query)), [skills, query]);
  const groups = useMemo(() => groupSkills(filtered), [filtered]);
  // The detail panel follows the full catalog, as in the vanilla view: a
  // filter that hides the selected card does not close it.
  const selected = useMemo(
    () => skills.find((skill) => String(skill?.name || '') === selectedName) ?? null,
    [skills, selectedName],
  );

  const trimmedQuery = query.trim();
  const countLabel = catalog.error
    ? ''
    : catalog.loading && !catalog.data
      ? ''
      : trimmedQuery
        ? `${filtered.length} of ${skills.length} skills`
        : `${skills.length} skill${skills.length === 1 ? '' : 's'}`;

  return (
    <div className="skills-view">
      <div className="sk-toolbar">
        <h2 className="sk-toolbar__title">Skills</h2>
        <div className="sk-search">
          <span className="sk-icon" aria-hidden><Icon name="search" /></span>
          <input
            className="field sk-search__input"
            type="search"
            placeholder="Filter skills…"
            aria-label="Filter skills"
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
        <button type="button" className="icon-btn" aria-label="Refresh skills" onClick={catalog.reload}>
          <Icon name="refresh" />
        </button>
      </div>

      <p className="sk-count" role="status" aria-live="polite">{countLabel}</p>

      <div className="sk-body">
        <section className="sk-list-host" aria-label="Skill catalog">
          <div className="sk-catalog" aria-busy={catalog.loading}>
            {catalog.loading ? (
              <>
                {[0, 1, 2, 3].map((index) => (
                  <div key={index} className="card sk-skeleton" aria-hidden>
                    <div className="skeleton skeleton--text sk-skeleton__title" />
                    <div className="skeleton skeleton--text" />
                    <div className="skeleton skeleton--text sk-skeleton__short" />
                  </div>
                ))}
              </>
            ) : catalog.error ? (
              <ErrorState title="Skills could not load" message={catalog.error.message} onRetry={catalog.reload} />
            ) : !skills.length ? (
              <EmptyState
                icon="skills"
                title="No skills installed"
                hint="Skills appear here once the registry has entries."
              />
            ) : !filtered.length ? (
              <EmptyState
                icon="search"
                title="No matching skills"
                hint={`Nothing matches “${trimmedQuery}”. Try a broader term.`}
              />
            ) : (
              groups.map(([category, group]) => (
                <section key={category} className="sk-group">
                  <h3 className="sk-group__title">{category}</h3>
                  <div className="sk-grid">
                    {group.map((skill, index) => {
                      const name = String(skill?.name || '');
                      return (
                        <SkillCard
                          // Names should be unique; the index keeps a duplicate safe anyway.
                          key={`${name}:${index}`}
                          skill={skill}
                          pressed={selectedName === name}
                          onSelect={() => setSelectedName(name)}
                        />
                      );
                    })}
                  </div>
                </section>
              ))
            )}
          </div>
        </section>

        <aside className="sk-detail" aria-label="Skill details" hidden={!selected}>
          {selected && (
            <>
              <div className="sk-detail__head">
                <div className="sk-detail__titles">
                  <h3 className="sk-detail__title">{String(selected.name || '')}</h3>
                  {selected.version ? <p className="sk-detail__sub">{`version ${String(selected.version)}`}</p> : null}
                </div>
                <button
                  type="button"
                  className="icon-btn"
                  aria-label="Close skill details"
                  onClick={() => setSelectedName(null)}
                >
                  <Icon name="close" />
                </button>
              </div>

              <GlassButton
                size="sm"
                icon={<Icon name="play" />}
                iconPosition="start"
                onClick={() => setRunTarget(selected)}
              >
                Run skill
              </GlassButton>

              <dl className="sk-kv">
                {Object.entries(genericFields(selected)).map(([key, value]) => (
                  <Fragment key={key}>
                    <dt className="sk-kv__key">{humanize(key)}</dt>
                    <dd className="sk-kv__value"><ValueView value={value} /></dd>
                  </Fragment>
                ))}
              </dl>

              <SchemaSection title="Arguments" schema={selected.input_schema} />
              <SchemaSection title="Output" schema={selected.output_schema} />
            </>
          )}
        </aside>
      </div>

      {runTarget && <RunSheet skill={runTarget} onClose={() => setRunTarget(null)} />}
    </div>
  );
}
