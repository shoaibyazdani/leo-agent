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
 * Server-derived text is always inserted with textContent; payloads are
 * rendered as DOM key/value rows, never as an HTML string.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { formatCount, relativeTime, truncate } from '../lib/format.js';
import { icon } from '../icons.js';

const PAGE_LIMIT = 50;
const LIVE_CAP = 200;
// A stream token is valid for 60 s; reconnect well inside that window.
const TOKEN_REFRESH_MS = 45_000;
const DURABILITY_REFRESH_MS = 15_000;
const SUMMARY_LENGTH = 120;

/** Per-mount CSS, injected once (a second mount reuses the same link). */
const CSS_HREF = new URL('./events.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="events"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'events';
  document.head.appendChild(link);
}

/** Element factory: text children become text nodes, never HTML. */
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (name === 'class') node.className = value;
    else if (name === 'text') node.textContent = String(value);
    else if (name.startsWith('on') && typeof value === 'function') {
      node.addEventListener(name.slice(2).toLowerCase(), value);
    } else node.setAttribute(name, value === true ? '' : String(value));
  }
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

/** Icon span; a missing icon degrades to an empty span instead of throwing. */
function iconSpan(name) {
  const span = el('span', { class: 'ev-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

/** "outbox.pending" -> "Outbox pending". */
function humanize(key) {
  const words = String(key).replace(/[._-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

/** FastAPI detail may be a string, a validation array or an object. */
function detailText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  return '';
}

/** Stable string key of a payload value, used for the one-line summary. */
function stringify(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

/** One-line summary: `message`/`summary`/`status` text, else the payload. */
function summaryOf(event) {
  const payload = event?.payload && typeof event.payload === 'object' ? event.payload : {};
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

function topicOf(event) {
  return String(event?.topic ?? 'event');
}

/**
 * One labelled value. Objects recurse into nested key/value lists so a payload
 * is always readable fields, never a raw JSON blob.
 */
function renderValue(value) {
  if (value === null || value === undefined || value === '') {
    return el('span', { class: 'ev-kv__empty', text: 'None' });
  }
  if (typeof value === 'boolean') {
    return el('span', { class: `ev-chip${value ? ' ev-chip--ok' : ''}`, text: value ? 'true' : 'false' });
  }
  if (typeof value === 'number') return el('span', { class: 'ev-kv__num', text: String(value) });
  if (typeof value === 'string') {
    return /\n/.test(value)
      ? el('span', { class: 'ev-kv__text ev-kv__text--block', text: value })
      : el('span', { class: 'ev-kv__text', text: value });
  }
  if (Array.isArray(value)) {
    if (!value.length) return el('span', { class: 'ev-kv__empty', text: 'None' });
    const allScalar = value.every(
      (item) => item === null || ['string', 'number', 'boolean'].includes(typeof item),
    );
    if (allScalar) {
      return el('span', { class: 'ev-kv__chips' },
        ...value.map((item) => el('span', { class: 'ev-chip', text: String(item) })));
    }
    return el('ol', { class: 'ev-kv__list' }, ...value.map((item) => el('li', {}, renderValue(item))));
  }
  if (typeof value === 'object') {
    if (!Object.keys(value).length) return el('span', { class: 'ev-kv__empty', text: 'None' });
    return keyValueList(value, 'ev-kv ev-kv--nested');
  }
  return el('span', { class: 'ev-kv__text', text: String(value) });
}

/** A definition list of every entry in `record`. */
function keyValueList(record, className = 'ev-kv') {
  const dl = el('dl', { class: className });
  for (const [key, value] of Object.entries(record)) {
    dl.append(
      el('dt', { class: 'ev-kv__key', text: humanize(key) }),
      el('dd', { class: 'ev-kv__value' }, renderValue(value)),
    );
  }
  return dl;
}

/** Shared empty block: icon, one-line title, one-line hint. */
function emptyBlock(iconName, title, hint) {
  return el('div', { class: 'empty' },
    el('div', { class: 'empty__icon' }, iconSpan(iconName)),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: hint }));
}

/** Inline error with a recovery action, never a bare status. */
function errorBlock(title, err, retry) {
  const box = el('div', { class: 'empty ev-error', role: 'alert' },
    el('div', { class: 'empty__icon' }, iconSpan('alert')),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: detailText(err?.detail) || err?.message || 'The LEO service did not answer.' }));
  if (retry) {
    const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
    button.addEventListener('click', () => retry());
    box.append(button);
  }
  return box;
}

/**
 * One event row: topic, source, relative time, summary, correlation id and a
 * disclosure that renders the payload as labelled key/value rows.
 *
 * @param {any} event
 * @param {{live?: boolean}} [options]
 */
function eventRow(event, { live = false } = {}) {
  const payload = event?.payload && typeof event.payload === 'object' ? event.payload : {};
  const hasPayload = Object.keys(payload).length > 0;

  const meta = el('div', { class: 'ev-row__meta' },
    el('span', { class: 'ev-row__topic', text: topicOf(event) }),
    el('span', { class: 'badge', text: String(event?.source ?? 'leo') }));
  if (live) meta.append(el('span', { class: 'badge badge--success', text: 'live' }));
  if (event?.created_at) {
    meta.append(el('time', {
      class: 'ev-row__time',
      datetime: String(event.created_at),
      title: String(event.created_at),
      text: relativeTime(event.created_at),
    }));
  }

  const summary = el('p', { class: 'ev-row__summary', text: summaryOf(event) });

  const body = el('div', { class: 'ev-row__body' });
  if (hasPayload) body.append(keyValueList(payload));

  const details = el('details', { class: 'ev-row__details' },
    el('summary', { class: 'ev-row__disclosure' }, 'Payload'),
    body);
  if (event?.correlation_id) {
    details.append(el('div', { class: 'ev-row__correlation' },
      el('span', { class: 'ev-row__correlation-label', text: 'Correlation' }),
      el('code', { class: 'ev-row__correlation-id', text: String(event.correlation_id) })));
  }

  const row = el('article', { class: 'card ev-row' }, meta, summary);
  if (hasPayload || event?.correlation_id) row.append(details);
  return row;
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let historyController = null;
  let durabilityController = null;
  let drainController = null;

  // Paging state: the page currently shown plus the tokens around it.
  let page = { events: [], total: 0, next: null, prev: null, hasMore: false };
  // Cursors of the pages visited from the first page forward: the last entry
  // is the current page's own cursor, so "newer" pops one and asks for what
  // followed it.
  let pageStack = [];
  let filters = { topic: '', source: '' };

  // Live feed state.
  let source = null;          // EventSource instance
  let starting = false;       // a token request / connect is in flight
  let refreshTimer = null;    // re-mints the token before it expires
  let durabilityTimer = null;
  let liveCount = 0;
  let droppedWhileHidden = 0;

  const root = el('div', { class: 'events-view' });

  // ---- live feed --------------------------------------------------------
  const liveBody = el('div', { class: 'ev-live__body', 'aria-live': 'polite' });
  const liveCountEl = el('span', { class: 'ev-live__count' });
  const liveToggle = el('button', {
    class: 'btn btn--secondary',
    type: 'button',
    'aria-pressed': 'false',
  }, iconSpan('play'), 'Start live');
  const liveNotice = el('p', { class: 'ev-live__notice', hidden: true });

  const liveCard = el('section', { class: 'card ev-live', 'aria-label': 'Live event feed' },
    el('div', { class: 'ev-live__head' },
      el('div', { class: 'ev-live__title' },
        el('span', { class: 'status-dot', text: 'Live feed' }),
        liveCountEl),
      liveToggle),
    liveNotice,
    liveBody);

  // ---- durability -------------------------------------------------------
  const statsEl = el('div', { class: 'ev-stats', 'aria-busy': 'false' });
  const durabilityStatus = el('p', { class: 'ev-durability__status', role: 'status', 'aria-live': 'polite' });
  const drainButton = el('button', { class: 'btn btn--secondary', type: 'button' }, iconSpan('refresh'), 'Drain');

  const durabilityCard = el('section', { class: 'card ev-durability', 'aria-label': 'Event durability' },
    el('div', { class: 'ev-durability__head' },
      el('h2', { class: 'card__title', text: 'Durability' }),
      drainButton),
    statsEl,
    durabilityStatus);

  // ---- filters + history -----------------------------------------------
  const topicInput = el('input', {
    class: 'field ev-filter__input',
    type: 'search',
    placeholder: 'Topic',
    'aria-label': 'Filter by topic',
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const sourceInput = el('input', {
    class: 'field ev-filter__input',
    type: 'search',
    placeholder: 'Source',
    'aria-label': 'Filter by source',
    autocomplete: 'off',
    spellcheck: 'false',
  });
  // type="submit": the form's submit handler is what applies the filters.
  const applyButton = el('button', { class: 'btn btn--primary', type: 'submit' }, iconSpan('filter'), 'Apply');
  const clearButton = el('button', { class: 'btn btn--plain', type: 'button' }, 'Clear');

  const filterForm = el('form', { class: 'ev-filters', role: 'search' },
    topicInput, sourceInput, applyButton, clearButton);

  const summaryEl = el('p', { class: 'ev-history__summary', role: 'status', 'aria-live': 'polite' });
  const listEl = el('div', { class: 'ev-list', 'aria-busy': 'false' });

  const olderButton = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Load older');
  const newerButton = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Load newer');
  const pager = el('div', { class: 'ev-pager' }, newerButton, olderButton);

  const historyCard = el('section', { class: 'ev-history', 'aria-label': 'Event history' },
    filterForm, summaryEl, listEl, pager);

  root.append(liveCard, historyCard, durabilityCard);
  container.replaceChildren(root);

  // ---- history ----------------------------------------------------------
  function historyPath({ cursor = null, direction = 'before' } = {}) {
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

  function showHistoryLoading() {
    listEl.setAttribute('aria-busy', 'true');
    summaryEl.textContent = 'Loading…';
    pager.hidden = true;
    const rows = [];
    for (let i = 0; i < 4; i += 1) {
      rows.push(el('div', { class: 'ev-skeleton' },
        el('div', { class: 'skeleton skeleton--text ev-skeleton__line' }),
        el('div', { class: 'skeleton skeleton--text ev-skeleton__line ev-skeleton__line--short' })));
    }
    listEl.replaceChildren(...rows);
  }

  function updatePager() {
    olderButton.disabled = !page.next;
    newerButton.disabled = !pageStack.length;
    pager.hidden = !(page.next || pageStack.length);
  }

  function updateSummary() {
    const filtersOn = filters.topic || filters.source;
    summaryEl.textContent = `${formatCount(page.total)} event${page.total === 1 ? '' : 's'}${
      filtersOn ? ' matched' : ' stored'
    }${page.hasMore ? ' · more available' : ''}`;
  }

  function renderHistory() {
    listEl.setAttribute('aria-busy', 'false');
    updateSummary();
    updatePager();
    if (!page.events.length) {
      listEl.replaceChildren(
        filters.topic || filters.source
          ? emptyBlock('events', 'No matching events', 'Nothing matched those filters. Try a broader topic or source.')
          : emptyBlock('events', 'No events yet', 'Events appear here as LEO and its tools emit them.'),
      );
      return;
    }
    listEl.replaceChildren(...page.events.map((event) => eventRow(event)));
  }

  function adoptPage(payload) {
    page = {
      events: Array.isArray(payload?.events) ? payload.events : [],
      total: Number(payload?.total) || 0,
      next: payload?.next_cursor || null,
      prev: payload?.prev_cursor || null,
      hasMore: Boolean(payload?.has_more),
    };
  }

  async function loadHistory({ cursor = null, direction = 'before', stack = [] } = {}) {
    historyController?.abort();
    historyController = new AbortController();
    const { signal } = historyController;
    // The keyset cursors are exclusive bounds, so "newer" pages are only
    // correct by walking back through the cursors we came from. Only a real
    // cursor is pushed: the first page has none, and seeding the stack with
    // null would make the first "Load newer" re-fetch the newest page.
    const keep = cursor ? [...stack, cursor] : [...stack];
    showHistoryLoading();
    try {
      const payload = await get(historyPath({ cursor, direction }), { signal });
      if (disposed || signal.aborted) return;
      adoptPage(payload);
      pageStack = direction === 'after' ? stack : keep;
      renderHistory();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      listEl.setAttribute('aria-busy', 'false');
      summaryEl.textContent = '';
      pager.hidden = true;
      listEl.replaceChildren(errorBlock('Events could not load', err,
        () => loadHistory({ cursor, direction, stack })));
    }
  }

  filterForm.addEventListener('submit', (event) => {
    event.preventDefault();
    filters = { topic: topicInput.value.trim(), source: sourceInput.value.trim() };
    pageStack = [];
    void loadHistory();
  });
  clearButton.addEventListener('click', () => {
    topicInput.value = '';
    sourceInput.value = '';
    filters = { topic: '', source: '' };
    pageStack = [];
    void loadHistory();
  });
  olderButton.addEventListener('click', () => {
    if (page.next) void loadHistory({ cursor: page.next, direction: 'before', stack: pageStack });
  });
  newerButton.addEventListener('click', () => {
    // The previous page's next_cursor is the exact newer boundary; the
    // current page's prev_cursor would repeat its first row.
    if (!pageStack.length) return;
    const stack = [...pageStack];
    const cursor = stack.pop();
    void loadHistory({ cursor, direction: 'after', stack });
  });

  // ---- live feed --------------------------------------------------------
  function setLiveUi(on) {
    liveToggle.setAttribute('aria-pressed', String(on));
    liveToggle.replaceChildren(iconSpan(on ? 'stop' : 'play'), on ? 'Stop live' : 'Start live');
    liveCard.classList.toggle('is-live', on);
    liveNotice.hidden = true;
    updateLiveCount();
  }

  function updateLiveCount() {
    if (!liveCount) {
      liveCountEl.textContent = source ? 'Listening…' : '';
      return;
    }
    const capped = liveCount >= LIVE_CAP ? ` · capped at ${LIVE_CAP}` : '';
    liveCountEl.textContent = `${formatCount(liveCount)} new${capped}`;
  }

  function showLiveNotice(message, tone = '') {
    liveNotice.textContent = message;
    liveNotice.className = `ev-live__notice${tone ? ` ev-live__notice--${tone}` : ''}`;
    liveNotice.hidden = false;
  }

  function appendLive(event) {
    // While the tab is hidden, keep the list from growing; count instead.
    if (document.hidden) {
      droppedWhileHidden += 1;
      return;
    }
    const row = eventRow(event, { live: true });
    row.classList.add('ev-row--enter');
    row.addEventListener('animationend', () => row.classList.remove('ev-row--enter'), { once: true });
    liveBody.prepend(row);
    liveCount += 1;
    while (liveBody.childElementCount > LIVE_CAP) {
      liveBody.lastElementChild?.remove();
    }
    updateLiveCount();
  }

  function closeSource() {
    if (source) {
      source.close();
      source = null;
    }
    if (refreshTimer) {
      clearTimeout(refreshTimer);
      refreshTimer = null;
    }
  }

  function stopLive() {
    closeSource();
    starting = false;
    setLiveUi(false);
    liveCountEl.textContent = liveCount ? `${formatCount(liveCount)} captured` : '';
  }

  async function startLive() {
    if (starting || source) return;
    starting = true;
    liveToggle.disabled = true;
    try {
      const minted = await post('/events/stream-token', {});
      if (disposed) return;
      const token = minted?.token;
      if (!token) throw new Error('The service did not return a stream token.');

      const url = `/events/stream?token=${encodeURIComponent(String(token))}`;
      const next = new EventSource(url);
      source = next;
      next.onopen = () => {
        if (disposed || source !== next) return;
        setLiveUi(true);
      };
      next.onmessage = (message) => {
        if (disposed || source !== next) return;
        let event;
        try {
          event = JSON.parse(message.data);
        } catch {
          return; // a malformed frame never kills the feed
        }
        appendLive(event);
      };
      next.onerror = () => {
        if (disposed || source !== next) return;
        // EventSource retries on its own; a closed source means the server
        // ended it and the single-use token cannot be reused - re-mint.
        if (next.readyState === EventSource.CLOSED) {
          closeSource();
          setLiveUi(false);
          showLiveNotice('The live feed ended. Start it again to reconnect.', 'danger');
          return;
        }
        showLiveNotice('The live feed dropped. Reconnecting…', 'warning');
      };

      // The token is single-use and short-lived: refresh the connection on a
      // timer so a long session never sits on an expired URL.
      refreshTimer = setTimeout(() => {
        refreshTimer = null;
        if (!source || disposed) return;
        closeSource();
        void startLive();
      }, TOKEN_REFRESH_MS);
      setLiveUi(true);
    } catch (err) {
      if (disposed) return;
      closeSource();
      setLiveUi(false);
      showLiveNotice(detailText(err?.detail) || err?.message || 'The live feed could not start.', 'danger');
    } finally {
      starting = false;
      liveToggle.disabled = false;
    }
  }

  liveToggle.addEventListener('click', () => {
    if (source || starting) stopLive();
    else void startLive();
  });

  // Drop live frames while hidden; note how many were skipped on return.
  const onVisibility = () => {
    if (!document.hidden && droppedWhileHidden) {
      const skipped = droppedWhileHidden;
      droppedWhileHidden = 0;
      if (source) showLiveNotice(`${formatCount(skipped)} event${skipped === 1 ? '' : 's'} skipped while the window was hidden.`, 'warning');
    }
  };
  document.addEventListener('visibilitychange', onVisibility);

  // ---- durability -------------------------------------------------------
  function renderStats(stats) {
    statsEl.setAttribute('aria-busy', 'false');
    const entries = Object.entries(stats || {}).filter(([, value]) => typeof value !== 'object');
    if (!entries.length) {
      statsEl.replaceChildren(el('p', { class: 'ev-stats__empty', text: 'No durability counters reported.' }));
      return;
    }
    statsEl.replaceChildren(...entries.map(([key, value]) => {
      const numeric = typeof value === 'number';
      const trouble = /fail|error/i.test(key) && Number(value) > 0;
      return el('div', { class: `ev-stat${trouble ? ' ev-stat--danger' : ''}` },
        el('span', { class: 'ev-stat__value', text: numeric ? formatCount(value) : String(value) }),
        el('span', { class: 'ev-stat__label', text: humanize(key) }));
    }));
  }

  async function loadDurability() {
    durabilityController?.abort();
    durabilityController = new AbortController();
    const { signal } = durabilityController;
    statsEl.setAttribute('aria-busy', 'true');
    try {
      const stats = await get('/events/durability', { signal });
      if (disposed || signal.aborted) return;
      renderStats(stats);
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      statsEl.setAttribute('aria-busy', 'false');
      statsEl.replaceChildren(errorBlock('Durability could not load', err, loadDurability));
    }
  }

  drainButton.addEventListener('click', async () => {
    const confirmed = typeof globalThis.confirm === 'function'
      ? globalThis.confirm('Drain the event outbox now? Pending events are flushed, missed events replayed and failed deliveries retried.')
      : false;
    if (!confirmed || drainController) return;
    drainController = new AbortController();
    const { signal } = drainController;
    drainButton.disabled = true;
    drainButton.classList.add('is-loading');
    durabilityStatus.textContent = 'Draining…';
    try {
      const result = await post('/events/durability/drain', {}, { signal });
      if (disposed || signal.aborted) return;
      const outbox = result?.outbox?.processed ?? result?.outbox?.drained ?? 0;
      const deliveries = result?.deliveries?.delivered ?? 0;
      durabilityStatus.textContent = `Drained. ${formatCount(outbox)} outbox item${outbox === 1 ? '' : 's'} and ${formatCount(deliveries)} deliver${deliveries === 1 ? 'y' : 'ies'} processed.`;
      await loadDurability();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      durabilityStatus.textContent = detailText(err?.detail) || err?.message || 'The drain did not complete.';
    } finally {
      drainController = null;
      drainButton.disabled = false;
      drainButton.classList.remove('is-loading');
    }
  });

  // ---- boot -------------------------------------------------------------
  void loadHistory();
  void loadDurability();
  durabilityTimer = setInterval(() => {
    if (!document.hidden) void loadDurability();
  }, DURABILITY_REFRESH_MS);

  // ---- teardown ---------------------------------------------------------
  return () => {
    disposed = true;
    historyController?.abort();
    durabilityController?.abort();
    drainController?.abort();
    closeSource();
    if (durabilityTimer) clearInterval(durabilityTimer);
    document.removeEventListener('visibilitychange', onVisibility);
  };
}
