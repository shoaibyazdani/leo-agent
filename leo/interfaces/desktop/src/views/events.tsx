/* Events view: durable event history with keyset paging, a live SSE feed and
 * the delivery-durability panel.
 *
 * Data flow:
 *   GET  /events?topic=&source=&limit=&cursor=&direction=before|after
 *        -> { events, total, next_cursor, prev_cursor, has_more }
 *   POST /events/stream-token -> single-use token (60 s)
 *   GET  /events/stream?token=... (SSE via EventSource)
 *   GET  /events/durability   -> outbox/delivery counters
 *   POST /events/durability/drain (after a confirm)
 *
 * The live feed starts at the current tail server-side, so connecting never
 * replays history. While the document is hidden events are still consumed by
 * EventSource but dropped instead of rendered, and the live list is capped so
 * a long session cannot grow without bound. Teardown closes the stream, the
 * token timer and every in-flight request.
 *
 * Server-derived text is always a React text child; payloads are rendered as
 * key/value rows, never as an HTML string. */

import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { get, post, isAbortError } from '@/lib/api';
import { formatCount, relativeTime, truncate, detailText } from '@/lib/format';
import { Icon } from '@/lib/icons';
import { GlassButton, GlassCard } from '@/components/liquid-glass';
// GlassInput is part of the kit but not re-exported by its index.ts.
import { GlassInput } from '@/components/liquid-glass';
import { EmptyState, ErrorState, SkeletonRows, ViewSection } from '@/shell/primitives';

const PAGE_LIMIT = 50;
const LIVE_CAP = 200;
// A stream token is valid for 60 s; reconnect well inside that window.
const TOKEN_REFRESH_MS = 45_000;
const DURABILITY_REFRESH_MS = 15_000;
const SUMMARY_LENGTH = 120;

type LeoEvent = {
  id?: string;
  topic?: string;
  source?: string;
  created_at?: string;
  correlation_id?: string;
  payload?: Record<string, unknown>;
};

type HistoryPage = {
  events: LeoEvent[];
  total: number;
  next: string | null;
  prev: string | null;
  hasMore: boolean;
};

type Filters = { topic: string; source: string };
type LiveNotice = { message: string; tone: '' | 'warning' | 'danger' };
type LiveItem = { key: number; event: LeoEvent };

const EMPTY_PAGE: HistoryPage = { events: [], total: 0, next: null, prev: null, hasMore: false };

/** "outbox.pending" -> "Outbox pending". */
export function humanize(key: unknown): string {
  const words = String(key ?? '').replace(/[._-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

/** Stable string key of a payload value, used for the one-line summary. */
export function stringify(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

function topicOf(event: LeoEvent | undefined): string {
  return String(event?.topic ?? 'event');
}

function payloadOf(event: LeoEvent | undefined): Record<string, unknown> {
  return event?.payload && typeof event.payload === 'object' ? event.payload : {};
}

/** One-line summary: `message`/`summary`/`status` text, else the payload. */
export function summaryOf(event: LeoEvent | undefined): string {
  const payload = payloadOf(event);
  for (const key of ['message', 'summary', 'status', 'error', 'reason']) {
    const value = payload[key];
    if (typeof value === 'string' && value.trim()) return truncate(value.trim(), SUMMARY_LENGTH);
  }
  const entries = Object.entries(payload);
  if (entries.length) {
    return truncate(entries.map(([k, v]) => `${k}: ${stringify(v)}`).join(' · '), SUMMARY_LENGTH);
  }
  return topicOf(event);
}

/** `/events?...` for one page of history. */
export function historyPath(
  filters: Filters,
  { cursor = null, direction = 'before' }: { cursor?: string | null; direction?: string } = {},
): string {
  const params = new URLSearchParams();
  if (filters.topic) params.set('topic', filters.topic);
  if (filters.source) params.set('source', filters.source);
  params.set('limit', String(PAGE_LIMIT));
  if (cursor) {
    params.set('cursor', cursor);
    params.set('direction', direction);
  }
  return `/events?${params.toString()}`;
}

/** Normalize the /events response into the page the view keeps. */
export function adoptPage(payload: unknown): HistoryPage {
  const p = (payload ?? {}) as {
    events?: unknown;
    total?: unknown;
    next_cursor?: unknown;
    prev_cursor?: unknown;
    has_more?: unknown;
  };
  return {
    events: Array.isArray(p.events) ? (p.events as LeoEvent[]) : [],
    total: Number(p.total) || 0,
    next: typeof p.next_cursor === 'string' && p.next_cursor ? p.next_cursor : null,
    prev: typeof p.prev_cursor === 'string' && p.prev_cursor ? p.prev_cursor : null,
    hasMore: Boolean(p.has_more),
  };
}

/** The one-line count under the filters: total, whether filtered, more pages. */
export function summaryText(page: HistoryPage, filters: Filters): string {
  const filtersOn = Boolean(filters.topic || filters.source);
  return `${formatCount(page.total)} event${page.total === 1 ? '' : 's'}${filtersOn ? ' matched' : ' stored'}${
    page.hasMore ? ' · more available' : ''
  }`;
}

/**
 * Cursor stack rule. Keyset cursors are exclusive bounds, so a page is only
 * reached again by walking back through the cursors we came from. Only a real
 * cursor is pushed: the first page has none, and seeding with null would make
 * the first "Load newer" re-fetch the newest page.
 */
export function nextStack(stack: string[], cursor: string | null, direction: string): string[] {
  if (direction === 'after') return [...stack];
  return cursor ? [...stack, cursor] : [...stack];
}

/** Object entries of durability counters, dropping nested objects. */
export function statEntries(stats: Record<string, unknown> | null | undefined): [string, unknown][] {
  return Object.entries(stats || {}).filter(([, value]) => typeof value !== 'object');
}

/**
 * One labelled value. Objects recurse into nested key/value lists so a payload
 * is always readable fields, never a raw JSON blob.
 */
function ValueNode({ value }: { value: unknown }) {
  if (value === null || value === undefined || value === '') {
    return <span className="ev-kv__empty">None</span>;
  }
  if (typeof value === 'boolean') {
    return <span className={`ev-chip${value ? ' ev-chip--ok' : ''}`}>{value ? 'true' : 'false'}</span>;
  }
  if (typeof value === 'number') return <span className="ev-kv__num">{String(value)}</span>;
  if (typeof value === 'string') {
    return /\n/.test(value) ? (
      <span className="ev-kv__text ev-kv__text--block">{value}</span>
    ) : (
      <span className="ev-kv__text">{value}</span>
    );
  }
  if (Array.isArray(value)) {
    if (!value.length) return <span className="ev-kv__empty">None</span>;
    const allScalar = value.every((item) => item === null || ['string', 'number', 'boolean'].includes(typeof item));
    if (allScalar) {
      return (
        <span className="ev-kv__chips">
          {value.map((item, i) => (
            <span key={i} className="ev-chip">
              {String(item)}
            </span>
          ))}
        </span>
      );
    }
    return (
      <ol className="ev-kv__list">
        {value.map((item, i) => (
          <li key={i}>
            <ValueNode value={item} />
          </li>
        ))}
      </ol>
    );
  }
  if (typeof value === 'object') {
    const record = value as Record<string, unknown>;
    if (!Object.keys(record).length) return <span className="ev-kv__empty">None</span>;
    return <KeyValueList record={record} className="ev-kv ev-kv--nested" />;
  }
  return <span className="ev-kv__text">{String(value)}</span>;
}

/** A definition list of every entry in `record`. */
function KeyValueList({ record, className = 'ev-kv' }: { record: Record<string, unknown>; className?: string }) {
  return (
    <dl className={className}>
      {Object.entries(record).map(([key, value]) => (
        <Fragment key={key}>
          <dt className="ev-kv__key">{humanize(key)}</dt>
          <dd className="ev-kv__value">
            <ValueNode value={value} />
          </dd>
        </Fragment>
      ))}
    </dl>
  );
}

/**
 * One event row: topic, source, relative time, summary, correlation id and a
 * disclosure that renders the payload as labelled key/value rows.
 */
function EventRow({ event, live = false, enter = false }: { event: LeoEvent; live?: boolean; enter?: boolean }) {
  const payload = payloadOf(event);
  const hasPayload = Object.keys(payload).length > 0;
  return (
    <article className={`card ev-row${enter ? ' ev-row--enter' : ''}`}>
      <div className="ev-row__meta">
        <span className="ev-row__topic">{topicOf(event)}</span>
        <span className="badge">{String(event?.source ?? 'leo')}</span>
        {live && <span className="badge badge--success">live</span>}
        {event?.created_at && (
          <time className="ev-row__time" dateTime={String(event.created_at)} title={String(event.created_at)}>
            {relativeTime(event.created_at)}
          </time>
        )}
      </div>
      <p className="ev-row__summary">{summaryOf(event)}</p>
      {(hasPayload || event?.correlation_id) && (
        <details className="ev-row__details">
          <summary className="ev-row__disclosure">Payload</summary>
          <div className="ev-row__body">{hasPayload && <KeyValueList record={payload} />}</div>
          {event?.correlation_id && (
            <div className="ev-row__correlation">
              <span className="ev-row__correlation-label">Correlation</span>
              <code className="ev-row__correlation-id">{String(event.correlation_id)}</code>
            </div>
          )}
        </details>
      )}
    </article>
  );
}

export default function EventsView() {
  // Set on unmount so late responses and stream callbacks touch nothing.
  const disposed = useRef(false);

  // ---- history ----------------------------------------------------------
  const [filters, setFilters] = useState<Filters>({ topic: '', source: '' });
  const [reloadTick, setReloadTick] = useState(0);
  const [topicDraft, setTopicDraft] = useState('');
  const [sourceDraft, setSourceDraft] = useState('');
  const [page, setPage] = useState<HistoryPage>(EMPTY_PAGE);
  // Cursors of the pages visited from the first page forward: the last entry
  // is the current page's own cursor, so "newer" pops one and asks for what
  // followed it.
  const [pageStack, setPageStack] = useState<string[]>([]);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyError, setHistoryError] = useState<{ title: string; message: string; retry: () => void } | null>(null);
  const historyController = useRef<AbortController | null>(null);

  const loadHistory = useCallback(
    async ({
      cursor = null,
      direction = 'before',
      stack = [] as string[],
    }: { cursor?: string | null; direction?: string; stack?: string[] } = {}) => {
      historyController.current?.abort();
      const controller = new AbortController();
      historyController.current = controller;
      const { signal } = controller;
      // A failed load keeps the request it came from so Retry repeats it exactly.
      const repeat = () => void loadHistory({ cursor, direction, stack });
      setHistoryLoading(true);
      setHistoryError(null);
      try {
        const payload = await get<unknown>(historyPath(filters, { cursor, direction }), { signal });
        if (disposed.current || signal.aborted) return;
        setPage(adoptPage(payload));
        setPageStack(nextStack(stack, cursor, direction));
      } catch (err) {
        if (isAbortError(err) || signal.aborted || disposed.current) return;
        const e = err as { detail?: unknown; message?: string };
        setHistoryError({
          title: 'Events could not load',
          message: detailText(e?.detail) || e?.message || 'The LEO service did not answer.',
          retry: repeat,
        });
      } finally {
        if (!signal.aborted && !disposed.current) setHistoryLoading(false);
      }
    },
    [filters],
  );

  // First page on mount; again whenever Apply/Clear changes the filters or asks
  // for a reload of the same ones.
  useEffect(() => {
    void loadHistory();
  }, [loadHistory, reloadTick]);

  const applyFilters = (event: FormEvent) => {
    event.preventDefault();
    setPageStack([]);
    setFilters({ topic: topicDraft.trim(), source: sourceDraft.trim() });
    setReloadTick((t) => t + 1);
  };

  const clearFilters = () => {
    setTopicDraft('');
    setSourceDraft('');
    setPageStack([]);
    setFilters({ topic: '', source: '' });
    setReloadTick((t) => t + 1);
  };

  const loadOlder = () => {
    if (page.next) void loadHistory({ cursor: page.next, direction: 'before', stack: pageStack });
  };

  const loadNewer = () => {
    // The previous page's next_cursor is the exact newer boundary; the current
    // page's prev_cursor would repeat its first row.
    if (!pageStack.length) return;
    const stack = [...pageStack];
    const cursor = stack.pop() ?? null;
    void loadHistory({ cursor, direction: 'after', stack });
  };

  // ---- live feed --------------------------------------------------------
  const [liveOn, setLiveOn] = useState(false);
  const [starting, setStarting] = useState(false);
  const [liveItems, setLiveItems] = useState<LiveItem[]>([]);
  const [liveCountText, setLiveCountText] = useState('');
  const [liveNotice, setLiveNotice] = useState<LiveNotice | null>(null);
  const sourceRef = useRef<EventSource | null>(null);
  const refreshTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startingRef = useRef(false);
  const droppedWhileHidden = useRef(0);
  const liveCount = useRef(0);
  const nextKey = useRef(0);

  /** Count label: "Listening…" while connected with nothing new, else "N new". */
  const updateLiveCount = useCallback(() => {
    if (!liveCount.current) {
      setLiveCountText(sourceRef.current ? 'Listening…' : '');
      return;
    }
    const capped = liveCount.current >= LIVE_CAP ? ` · capped at ${LIVE_CAP}` : '';
    setLiveCountText(`${formatCount(liveCount.current)} new${capped}`);
  }, []);

  const showLiveNotice = useCallback((message: string, tone: LiveNotice['tone']) => {
    setLiveNotice({ message, tone });
  }, []);

  const closeSource = useCallback(() => {
    if (sourceRef.current) {
      sourceRef.current.close();
      sourceRef.current = null;
    }
    if (refreshTimer.current) {
      clearTimeout(refreshTimer.current);
      refreshTimer.current = null;
    }
  }, []);

  const appendLive = useCallback(
    (event: LeoEvent) => {
      // While the tab is hidden, keep the list from growing; count instead.
      if (document.hidden) {
        droppedWhileHidden.current += 1;
        return;
      }
      const key = nextKey.current++;
      setLiveItems((list) => [{ key, event }, ...list].slice(0, LIVE_CAP));
      liveCount.current += 1;
      updateLiveCount();
    },
    [updateLiveCount],
  );

  const startLive = useCallback(async () => {
    if (startingRef.current || sourceRef.current) return;
    startingRef.current = true;
    setStarting(true);
    try {
      // A short-lived, single-use token: EventSource cannot send an auth header.
      const minted = await post<{ token?: string }>('/events/stream-token', {});
      if (disposed.current) return;
      const token = minted?.token;
      if (!token) throw new Error('The service did not return a stream token.');

      const url = `/events/stream?token=${encodeURIComponent(String(token))}`;
      const next = new EventSource(url);
      sourceRef.current = next;
      next.onopen = () => {
        if (disposed.current || sourceRef.current !== next) return;
        setLiveOn(true);
        setLiveNotice(null);
        updateLiveCount();
      };
      next.onmessage = (message) => {
        if (disposed.current || sourceRef.current !== next) return;
        let event: LeoEvent;
        try {
          event = JSON.parse(message.data);
        } catch {
          return; // a malformed frame never kills the feed
        }
        appendLive(event);
      };
      next.onerror = () => {
        if (disposed.current || sourceRef.current !== next) return;
        // EventSource retries on its own; a closed source means the server
        // ended it and the single-use token cannot be reused - re-mint.
        if (next.readyState === EventSource.CLOSED) {
          closeSource();
          setLiveOn(false);
          showLiveNotice('The live feed ended. Start it again to reconnect.', 'danger');
          return;
        }
        showLiveNotice('The live feed dropped. Reconnecting…', 'warning');
      };

      // The token is single-use and short-lived: refresh the connection on a
      // timer so a long session never sits on an expired URL.
      refreshTimer.current = setTimeout(() => {
        refreshTimer.current = null;
        if (!sourceRef.current || disposed.current) return;
        closeSource();
        void startLive();
      }, TOKEN_REFRESH_MS);
      setLiveOn(true);
      updateLiveCount();
    } catch (err) {
      if (disposed.current) return;
      closeSource();
      setLiveOn(false);
      const e = err as { detail?: unknown; message?: string };
      showLiveNotice(detailText(e?.detail) || e?.message || 'The live feed could not start.', 'danger');
    } finally {
      startingRef.current = false;
      setStarting(false);
    }
  }, [appendLive, closeSource, showLiveNotice, updateLiveCount]);

  const stopLive = useCallback(() => {
    closeSource();
    startingRef.current = false;
    setStarting(false);
    setLiveOn(false);
    setLiveNotice(null);
    setLiveCountText(liveCount.current ? `${formatCount(liveCount.current)} captured` : '');
  }, [closeSource]);

  const toggleLive = () => {
    if (sourceRef.current || startingRef.current) stopLive();
    else void startLive();
  };

  // Drop live frames while hidden; note how many were skipped on return.
  useEffect(() => {
    const onVisibility = () => {
      if (document.hidden || !droppedWhileHidden.current) return;
      const skipped = droppedWhileHidden.current;
      droppedWhileHidden.current = 0;
      if (sourceRef.current) {
        showLiveNotice(`${formatCount(skipped)} event${skipped === 1 ? '' : 's'} skipped while the window was hidden.`, 'warning');
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, [showLiveNotice]);

  // ---- durability -------------------------------------------------------
  const [stats, setStats] = useState<Record<string, unknown> | null>(null);
  const [statsLoading, setStatsLoading] = useState(true);
  const [durabilityError, setDurabilityError] = useState<{ title: string; message: string; retry: () => void } | null>(null);
  const [draining, setDraining] = useState(false);
  const [drainStatus, setDrainStatus] = useState('');
  const durabilityController = useRef<AbortController | null>(null);
  const drainController = useRef<AbortController | null>(null);

  const loadDurability = useCallback(async () => {
    durabilityController.current?.abort();
    const controller = new AbortController();
    durabilityController.current = controller;
    const { signal } = controller;
    setStatsLoading(true);
    setDurabilityError(null);
    try {
      const payload = await get<Record<string, unknown>>('/events/durability', { signal });
      if (disposed.current || signal.aborted) return;
      setStats(payload ?? {});
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed.current) return;
      const e = err as { detail?: unknown; message?: string };
      setDurabilityError({
        title: 'Durability could not load',
        message: detailText(e?.detail) || e?.message || 'The LEO service did not answer.',
        retry: () => void loadDurability(),
      });
    } finally {
      if (!signal.aborted && !disposed.current) setStatsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadDurability();
    // Keep counters fresh, but never poll while the window is hidden.
    const timer = setInterval(() => {
      if (!document.hidden) void loadDurability();
    }, DURABILITY_REFRESH_MS);
    return () => clearInterval(timer);
  }, [loadDurability]);

  const drain = async () => {
    const confirmed =
      typeof globalThis.confirm === 'function'
        ? globalThis.confirm(
            'Drain the event outbox now? Pending events are flushed, missed events replayed and failed deliveries retried.',
          )
        : false;
    if (!confirmed || drainController.current) return;
    const controller = new AbortController();
    drainController.current = controller;
    const { signal } = controller;
    setDraining(true);
    setDrainStatus('Draining…');
    try {
      const result = await post<{ outbox?: { processed?: number; drained?: number }; deliveries?: { delivered?: number } }>(
        '/events/durability/drain',
        {},
        { signal },
      );
      if (disposed.current || signal.aborted) return;
      const outbox = result?.outbox?.processed ?? result?.outbox?.drained ?? 0;
      const deliveries = result?.deliveries?.delivered ?? 0;
      setDrainStatus(
        `Drained. ${formatCount(outbox)} outbox item${outbox === 1 ? '' : 's'} and ${formatCount(deliveries)} deliver${
          deliveries === 1 ? 'y' : 'ies'
        } processed.`,
      );
      await loadDurability();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed.current) return;
      const e = err as { detail?: unknown; message?: string };
      setDrainStatus(detailText(e?.detail) || e?.message || 'The drain did not complete.');
    } finally {
      drainController.current = null;
      if (!disposed.current) setDraining(false);
    }
  };

  // ---- teardown ---------------------------------------------------------
  // One cleanup for every stream, timer and in-flight request (the per-load
  // cleanups above only replace a controller with the next load's).
  useEffect(
    () => () => {
      disposed.current = true;
      historyController.current?.abort();
      durabilityController.current?.abort();
      drainController.current?.abort();
      if (sourceRef.current) {
        sourceRef.current.close();
        sourceRef.current = null;
      }
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
    },
    [],
  );

  // ---- render -----------------------------------------------------------
  const entries = useMemo(() => statEntries(stats), [stats]);
  const pagerVisible = Boolean(page.next || pageStack.length);

  return (
    <div className="events-view">
      {/* ---- live feed ---- */}
      <ViewSection
        title="Live feed"
        actions={
          <GlassButton size="sm" onClick={toggleLive} disabled={starting} aria-pressed={liveOn}>
            <Icon name={liveOn ? 'stop' : 'play'} />
            {liveOn ? 'Stop live' : 'Start live'}
          </GlassButton>
        }
      >
        <GlassCard className={`ev-live${liveOn ? ' is-live' : ''}`} role="region" aria-label="Live event feed">
          <div className="ev-live__head">
            <div className="ev-live__title">
              <span className="status-dot">Live feed</span>
              <span className="ev-live__count">{liveCountText}</span>
            </div>
          </div>
          {liveNotice && (
            <p
              className={`ev-live__notice${liveNotice.tone ? ` ev-live__notice--${liveNotice.tone}` : ''}`}
              role={liveNotice.tone === 'danger' ? 'alert' : 'status'}
            >
              {liveNotice.message}
            </p>
          )}
          <div className="ev-live__body" aria-live="polite">
            {liveItems.map((item, i) => (
              <EventRow key={item.key} event={item.event} live enter={i === 0} />
            ))}
          </div>
        </GlassCard>
      </ViewSection>

      {/* ---- history ---- */}
      <ViewSection title="History">
        <form className="ev-filters" role="search" onSubmit={applyFilters}>
          <GlassInput
            size="sm"
            className="ev-filter__input w-full"
            placeholder="Topic"
            aria-label="Filter by topic"
            autoComplete="off"
            spellCheck={false}
            value={topicDraft}
            onValueChange={setTopicDraft}
          />
          <GlassInput
            size="sm"
            className="ev-filter__input w-full"
            placeholder="Source"
            aria-label="Filter by source"
            autoComplete="off"
            spellCheck={false}
            value={sourceDraft}
            onValueChange={setSourceDraft}
          />
          <GlassButton type="submit" size="sm">
            <Icon name="filter" /> Apply
          </GlassButton>
          <button type="button" className="btn btn--plain" onClick={clearFilters}>
            Clear
          </button>
        </form>

        <p className="ev-history__summary" role="status" aria-live="polite">
          {historyLoading ? 'Loading…' : historyError ? '' : summaryText(page, filters)}
        </p>

        <div className="ev-list" aria-busy={historyLoading}>
          {historyLoading ? (
            <SkeletonRows rows={4} />
          ) : historyError ? (
            <ErrorState title={historyError.title} message={historyError.message} onRetry={historyError.retry} />
          ) : !page.events.length ? (
            filters.topic || filters.source ? (
              <EmptyState icon="events" title="No matching events" hint="Nothing matched those filters. Try a broader topic or source." />
            ) : (
              <EmptyState icon="events" title="No events yet" hint="Events appear here as LEO and its tools emit them." />
            )
          ) : (
            page.events.map((event, i) => <EventRow key={event.id ?? `${topicOf(event)}-${i}`} event={event} />)
          )}
        </div>

        {!historyLoading && !historyError && pagerVisible && (
          <div className="ev-pager">
            <button type="button" className="btn btn--secondary" onClick={loadNewer} disabled={!pageStack.length}>
              Load newer
            </button>
            <button type="button" className="btn btn--secondary" onClick={loadOlder} disabled={!page.next}>
              Load older
            </button>
          </div>
        )}
      </ViewSection>

      {/* ---- durability ---- */}
      <ViewSection
        title="Durability"
        actions={
          <GlassButton size="sm" onClick={() => void drain()} disabled={draining}>
            <Icon name="refresh" /> Drain
          </GlassButton>
        }
      >
        <GlassCard className="ev-durability">
          <div className="ev-stats" aria-busy={statsLoading}>
            {statsLoading && !stats ? (
              <SkeletonRows rows={2} />
            ) : durabilityError ? (
              <ErrorState title={durabilityError.title} message={durabilityError.message} onRetry={durabilityError.retry} />
            ) : !entries.length ? (
              <p className="ev-stats__empty">No durability counters reported.</p>
            ) : (
              entries.map(([key, value]) => {
                const numeric = typeof value === 'number';
                const trouble = /fail|error/i.test(key) && Number(value) > 0;
                return (
                  <div key={key} className={`ev-stat${trouble ? ' ev-stat--danger' : ''}`}>
                    <span className="ev-stat__value">{numeric ? formatCount(value) : String(value)}</span>
                    <span className="ev-stat__label">{humanize(key)}</span>
                  </div>
                );
              })
            )}
          </div>
          <p className="ev-durability__status" role="status" aria-live="polite">
            {drainStatus}
          </p>
        </GlassCard>
      </ViewSection>
    </div>
  );
}
