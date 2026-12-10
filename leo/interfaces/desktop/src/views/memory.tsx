/* Memory view: search-first recall over the LEO memory store, plus a sheet to
 * add a durable memory.
 *
 * Data flow:
 *   - An empty query shows the recent list  (GET /memory?limit=50)
 *   - A non-empty query runs search          (GET /memory/search?q=&limit=)
 *   - "Add memory" posts                    (POST /memory)
 *
 * Every list request is cancelable: a new query aborts the previous request
 * (and unmount aborts the last one), so an older response can never overwrite
 * newer results. Server-derived text is rendered as React text children only.
 */

import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent as ReactKeyboardEvent } from 'react';
import { get, post, isAbortError } from '@/lib/api';
import { detailText, relativeTime, truncate } from '@/lib/format';
import { Icon } from '@/lib/icons';
import { Field } from '@/shell/primitives';
import { GlassButton } from '@/components/liquid-glass';

// Mirror the API's enum values (leo/contracts.py MemoryCategory/MemoryKind);
// the selects are populated from these so an invalid pair is never offered.
export const CATEGORIES = ['working', 'episodic', 'semantic', 'procedural', 'personal', 'project', 'organizational'];
export const KINDS = ['fact', 'assumption', 'temporary', 'unverified'];
const RECENT_LIMIT = 50;
const SEARCH_LIMIT = 20;
const SEARCH_DEBOUNCE_MS = 250;
// Content longer than this collapses behind "Show more" in the list.
const CONTENT_PREVIEW = 220;
// Focusable elements the sheet's Tab trap cycles through.
const FOCUSABLE = 'button:not(:disabled), input, select, textarea, [tabindex]:not([tabindex="-1"])';

type MemoryRecord = {
  content?: string;
  category?: string;
  kind?: string;
  tags?: string[];
  confidence?: number;
  created_at?: string;
};

type ListState = {
  items: MemoryRecord[];
  error: string | null;
  loading: boolean;
  /** The query this state was loaded for; drives the status line. */
  forQuery: string;
};

/** "0.72" for a confidence in [0,1]; "—" when absent. */
export function formatConfidence(value: unknown): string {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(2) : '—';
}

/** Only non-empty string tags are rendered. */
export function tagsOf(record: MemoryRecord | null | undefined): string[] {
  return Array.isArray(record?.tags) ? record.tags.filter((t): t is string => typeof t === 'string' && Boolean(t)) : [];
}

/** The polite status line above the list. */
export function countLabel(state: ListState): string {
  if (state.error) return '';
  if (state.loading) return state.forQuery ? 'Searching…' : 'Loading…';
  return state.forQuery
    ? `${state.items.length} match${state.items.length === 1 ? '' : 'es'}`
    : `${state.items.length} recent`;
}

/** One memory card; long content collapses behind a Show more/less toggle. */
function MemoryItem({ record }: { record: MemoryRecord }) {
  const content = String(record?.content ?? '');
  const expandable = content.length > CONTENT_PREVIEW;
  const [open, setOpen] = useState(false);
  const tags = tagsOf(record);

  return (
    <article className="card mv-item">
      <p className="mv-item__content">{expandable && !open ? truncate(content, CONTENT_PREVIEW) : content}</p>
      <div className="mv-item__meta">
        {record?.category && <span className="badge">{record.category}</span>}
        {record?.kind && <span className="badge badge--info">{record.kind}</span>}
        {tags.map((tag, i) => (
          <span key={`${tag}-${i}`} className="mv-tag">
            {tag}
          </span>
        ))}
        <span className="mv-item__stat">confidence {formatConfidence(record?.confidence)}</span>
        {record?.created_at && (
          <time className="mv-item__stat" dateTime={String(record.created_at)}>
            {relativeTime(record.created_at)}
          </time>
        )}
      </div>
      {expandable && (
        <button type="button" className="btn btn--plain mv-item__toggle" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
          {open ? 'Show less' : 'Show more'}
        </button>
      )}
    </article>
  );
}

/** Modal sheet for POST /memory: focus is trapped, Esc/scrim cancel, and the
 * API's 400 detail (an empty content, an invalid category or kind) is shown
 * inline as the useful sentence. */
function AddMemorySheet({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const [content, setContent] = useState('');
  const [category, setCategory] = useState('semantic');
  const [kind, setKind] = useState('fact');
  const [tags, setTags] = useState('');
  const [confidence, setConfidence] = useState(0.7);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  const formRef = useRef<HTMLFormElement>(null);
  const contentRef = useRef<HTMLTextAreaElement>(null);
  // The parent may re-render with a new onClose; the key listener stays bound once.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    const previously = document.activeElement;
    contentRef.current?.focus();

    const onKeydown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      // Focus trap: Tab cycles inside the sheet, never behind the scrim.
      if (event.key !== 'Tab' || !formRef.current) return;
      const focusables = [...formRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((node) => !node.hidden && node.offsetParent !== null);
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
    return () => {
      document.removeEventListener('keydown', onKeydown);
      // Return focus where the sheet was opened from.
      if (previously instanceof HTMLElement) previously.focus();
    };
  }, []);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError('');

    const text = content.trim();
    if (!text) {
      setError('Memory content must not be empty.');
      contentRef.current?.focus();
      return;
    }

    const body = {
      content: text,
      category,
      kind,
      tags: tags
        .split(',')
        .map((t) => t.trim())
        .filter(Boolean),
      confidence: Number(confidence.toFixed(2)),
    };

    setSaving(true);
    try {
      await post('/memory', body);
      onSaved();
    } catch (err) {
      const e = err as { detail?: unknown; message?: string };
      setError(detailText(e?.detail) || e?.message || 'The memory could not be saved.');
    } finally {
      setSaving(false);
    }
  }

  // No portal: .sheet and .sheet-scrim are position: fixed, and a view never
  // reaches into the shell's DOM (test_views_own_no_shell_files).
  return (
    <>
      <div className="sheet-scrim" onClick={onClose} aria-hidden="true" />
      <form
        ref={formRef}
        className="sheet sheet--memory pop"
        role="dialog"
        aria-modal="true"
        aria-labelledby="memory-sheet-title"
        noValidate
        onSubmit={submit}
      >
        <h2 className="sheet__title" id="memory-sheet-title">
          Add memory
        </h2>

        <Field label="Content" htmlFor="memory-content">
          <textarea
            id="memory-content"
            ref={contentRef}
            className="field"
            rows={3}
            placeholder="What should LEO remember?"
            maxLength={4000}
            value={content}
            onChange={(e) => setContent(e.target.value)}
          />
        </Field>

        <div className="mv-field-row">
          <Field label="Category" htmlFor="memory-category">
            <select id="memory-category" className="field mv-select" value={category} onChange={(e) => setCategory(e.target.value)}>
              {CATEGORIES.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Kind" htmlFor="memory-kind">
            <select id="memory-kind" className="field mv-select" value={kind} onChange={(e) => setKind(e.target.value)}>
              {KINDS.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </Field>
        </div>

        <Field label="Tags" htmlFor="memory-tags">
          <input
            id="memory-tags"
            className="field"
            type="text"
            placeholder="comma, separated, tags"
            autoComplete="off"
            value={tags}
            onChange={(e) => setTags(e.target.value)}
          />
        </Field>

        <div className="mv-field">
          <label className="mv-field__label" htmlFor="memory-confidence">
            Confidence <output className="mv-confidence__value">{confidence.toFixed(2)}</output>
          </label>
          <input
            id="memory-confidence"
            className="mv-slider"
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={confidence}
            onChange={(e) => setConfidence(Number(e.target.value))}
          />
        </div>

        {error && (
          <p className="mv-sheet__error" role="alert">
            {error}
          </p>
        )}

        <div className="sheet__actions">
          <button type="button" className="btn btn--secondary" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className={`btn btn--primary${saving ? ' is-loading' : ''}`} disabled={saving}>
            Save memory
          </button>
        </div>
      </form>
    </>
  );
}

export default function MemoryView() {
  const [input, setInput] = useState('');
  const query = input.trim();
  const [state, setState] = useState<ListState>({ items: [], error: null, loading: true, forQuery: '' });
  const [sheetOpen, setSheetOpen] = useState(false);

  const requestRef = useRef<AbortController | null>(null);
  // Mount loads at once; later query changes wait for the debounce.
  const firstRun = useRef(true);

  const load = useCallback((nextQuery: string) => {
    requestRef.current?.abort();
    const controller = new AbortController();
    requestRef.current = controller;

    setState({ items: [], error: null, loading: true, forQuery: nextQuery });

    const path = nextQuery
      ? `/memory/search?q=${encodeURIComponent(nextQuery)}&limit=${SEARCH_LIMIT}`
      : `/memory?limit=${RECENT_LIMIT}`;

    get<{ memories?: MemoryRecord[]; results?: MemoryRecord[] }>(path, { signal: controller.signal })
      .then((payload) => {
        if (controller.signal.aborted) return;
        const records = nextQuery ? payload?.results : payload?.memories;
        setState({ items: Array.isArray(records) ? records : [], error: null, loading: false, forQuery: nextQuery });
      })
      .catch((err: unknown) => {
        if (isAbortError(err) || controller.signal.aborted) return;
        const message = err instanceof Error && err.message ? err.message : 'The memory service did not answer.';
        setState({ items: [], error: message, loading: false, forQuery: nextQuery });
      });
  }, []);

  useEffect(() => {
    const delay = firstRun.current ? 0 : SEARCH_DEBOUNCE_MS;
    firstRun.current = false;
    const timer = setTimeout(() => load(query), delay);
    // A newer query (or unmount) cancels both the pending debounce and the
    // in-flight request, so stale results can never land.
    return () => {
      clearTimeout(timer);
      requestRef.current?.abort();
    };
  }, [query, load]);

  function onSearchKeydown(event: ReactKeyboardEvent<HTMLInputElement>) {
    // Escape clears the field and returns to the recent list.
    if (event.key === 'Escape' && input) {
      event.stopPropagation();
      setInput('');
    }
  }

  function onSaved() {
    setSheetOpen(false);
    // A new memory should appear in the recent list: clear any search.
    setInput('');
    load('');
  }

  return (
    <div className="memory-view">
      <div className="mv-toolbar">
        <div className="mv-search">
          <span className="mv-icon" aria-hidden="true">
            <Icon name="search" />
          </span>
          <input
            className="field mv-search__input"
            type="search"
            placeholder="Search memory…"
            aria-label="Search memory"
            autoComplete="off"
            spellCheck={false}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={onSearchKeydown}
          />
        </div>
        <GlassButton size="sm" icon={<Icon name="plus" />} onClick={() => setSheetOpen(true)}>
          Add memory
        </GlassButton>
      </div>

      <p className="mv-count" role="status" aria-live="polite">
        {countLabel(state)}
      </p>

      <div className="mv-list" aria-busy={state.loading}>
        {state.loading ? (
          Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="mv-skeleton">
              <div className="skeleton skeleton--text mv-skeleton__line" />
              <div className="skeleton skeleton--text mv-skeleton__line mv-skeleton__line--short" />
            </div>
          ))
        ) : state.error ? (
          <div className="empty mv-error" role="alert">
            <span className="empty__icon">
              <Icon name="alert" />
            </span>
            <span className="empty__title">Memory could not load</span>
            <span className="empty__hint">{state.error}</span>
            <button type="button" className="btn btn--secondary" onClick={() => load(state.forQuery)}>
              Retry
            </button>
          </div>
        ) : !state.items.length ? (
          <div className="empty">
            <span className="empty__icon">
              <Icon name="memory" />
            </span>
            <span className="empty__title">{query ? 'Nothing recalled' : 'Memory is empty'}</span>
            <span className="empty__hint">
              {query ? 'No memory matched those terms. Try broader keywords.' : 'Add a durable fact to give LEO long-term context.'}
            </span>
            {!query && (
              <button type="button" className="btn btn--secondary" onClick={() => setSheetOpen(true)}>
                Add memory
              </button>
            )}
          </div>
        ) : (
          state.items.map((record, i) => (
            // Records carry no id: key on content so an expanded card never
            // leaks its open state onto a different record after a search.
            <MemoryItem key={`${record.content ?? ''}\u0000${record.created_at ?? ''}\u0000${i}`} record={record} />
          ))
        )}
      </div>

      {sheetOpen && <AddMemorySheet onClose={() => setSheetOpen(false)} onSaved={onSaved} />}
    </div>
  );
}
