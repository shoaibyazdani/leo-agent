/* Memory view: search-first recall over the LEO memory store, plus a sheet to
 * add a durable memory.
 *
 * Data flow:
 *   - An empty query shows the recent list  (GET /memory?limit=50)
 *   - A non-empty query runs search          (GET /memory/search?q=&limit=)
 *   - "Add memory" posts                    (POST /memory)
 *
 * Every request except the add is cancelable: the next keystroke aborts the
 * previous one, so an older response can never overwrite newer results.
 * Server-derived text is always inserted with textContent.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { relativeTime, truncate } from '../lib/format.js';
import { icon } from '../icons.js';

// Mirror the API's enum values (leo/contracts.py MemoryCategory/MemoryKind);
// the selects are populated from these so an invalid pair is never offered.
const CATEGORIES = [
  'working', 'episodic', 'semantic', 'procedural', 'personal', 'project', 'organizational',
];
const KINDS = ['fact', 'assumption', 'temporary', 'unverified'];
const RECENT_LIMIT = 50;
const SEARCH_LIMIT = 20;
const SEARCH_DEBOUNCE_MS = 250;
// Content longer than this collapses behind "Show more" in the list.
const CONTENT_PREVIEW = 220;

/** Per-mount CSS, injected once (a second mount reuses the same link). */
const CSS_HREF = new URL('./memory.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="memory"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'memory';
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
  const span = el('span', { class: 'mv-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

/** "0.72" for a confidence in [0,1]; "—" when absent."""
function formatConfidence(value) {
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(2) : '—';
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

function tagsOf(record) {
  return Array.isArray(record?.tags) ? record.tags.filter((t) => typeof t === 'string' && t) : [];
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let controller = null; // in-flight list/search request
  let debounceTimer = null;
  let query = '';
  let sheetTeardown = null;

  const root = el('div', { class: 'memory-view' });

  // ---- toolbar: search + add ----------------------------------------------
  const searchInput = el('input', {
    class: 'field mv-search__input',
    type: 'search',
    placeholder: 'Search memory…',
    'aria-label': 'Search memory',
    autocomplete: 'off',
    spellcheck: 'false',
  });

  const addButton = el(
    'button',
    { class: 'btn btn--primary', type: 'button' },
    iconSpan('plus'),
    'Add memory',
  );

  const toolbar = el(
    'div',
    { class: 'mv-toolbar' },
    el('div', { class: 'mv-search' }, iconSpan('search'), searchInput),
    addButton,
  );

  const countEl = el('p', { class: 'mv-count', role: 'status', 'aria-live': 'polite' });
  const listEl = el('div', { class: 'mv-list', 'aria-busy': 'false' });

  root.append(toolbar, countEl, listEl);
  container.replaceChildren(root);

  // ---- states --------------------------------------------------------------
  function showLoading() {
    listEl.setAttribute('aria-busy', 'true');
    const rows = [];
    for (let i = 0; i < 4; i += 1) {
      rows.push(
        el('div', { class: 'mv-skeleton' },
          el('div', { class: 'skeleton skeleton--text mv-skeleton__line' }),
          el('div', { class: 'skeleton skeleton--text mv-skeleton__line mv-skeleton__line--short' })),
      );
    }
    listEl.replaceChildren(...rows);
  }

  function showEmpty() {
    listEl.setAttribute('aria-busy', 'false');
    const box = el('div', { class: 'empty' });
    const iconHost = el('div', { class: 'empty__icon' }, iconSpan('memory'));
    box.append(
      iconHost,
      el('span', { class: 'empty__title', text: query ? 'Nothing recalled' : 'Memory is empty' }),
      el('span', {
        class: 'empty__hint',
        text: query
          ? 'No memory matched those terms. Try broader keywords.'
          : 'Add a durable fact to give LEO long-term context.',
      }),
    );
    if (!query) {
      const action = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Add memory');
      action.addEventListener('click', () => openSheet());
      box.append(action);
    }
    listEl.replaceChildren(box);
  }

  function showError(message, retry) {
    listEl.setAttribute('aria-busy', 'false');
    const box = el('div', { class: 'empty mv-error', role: 'alert' });
    box.append(
      el('div', { class: 'empty__icon' }, iconSpan('alert')),
      el('span', { class: 'empty__title', text: 'Memory could not load' }),
      el('span', { class: 'empty__hint', text: message }),
    );
    const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
    button.addEventListener('click', () => retry());
    box.append(button);
    listEl.replaceChildren(box);
  }

  // ---- list rendering ------------------------------------------------------
  function memoryItem(record) {
    const content = String(record?.content ?? '');
    const expanded = content.length <= CONTENT_PREVIEW;

    const contentEl = el('p', { class: 'mv-item__content' });
    const setContent = (open) => {
      contentEl.textContent = open ? content : truncate(content, CONTENT_PREVIEW);
    };
    setContent(expanded);

    const meta = el('div', { class: 'mv-item__meta' });
    if (record?.category) meta.append(el('span', { class: 'badge', text: record.category }));
    if (record?.kind) meta.append(el('span', { class: 'badge badge--info', text: record.kind }));

    for (const tag of tagsOf(record)) {
      meta.append(el('span', { class: 'mv-tag', text: tag }));
    }

    meta.append(
      el('span', { class: 'mv-item__stat', text: `confidence ${formatConfidence(record?.confidence)}` }),
    );
    if (record?.created_at) {
      meta.append(el('time', {
        class: 'mv-item__stat',
        datetime: String(record.created_at),
        text: relativeTime(record.created_at),
      }));
    }

    const item = el('article', { class: 'card mv-item' }, contentEl, meta);

    if (!expanded) {
      let open = false;
      const toggle = el('button', {
        class: 'btn btn--plain mv-item__toggle',
        type: 'button',
        'aria-expanded': 'false',
      }, 'Show more');
      toggle.addEventListener('click', () => {
        open = !open;
        setContent(open);
        toggle.textContent = open ? 'Show less' : 'Show more';
        toggle.setAttribute('aria-expanded', String(open));
      });
      item.append(toggle);
    }
    return item;
  }

  function renderList(records) {
    listEl.setAttribute('aria-busy', 'false');
    if (!records.length) {
      showEmpty();
      return;
    }
    listEl.replaceChildren(...records.map(memoryItem));
  }

  // ---- fetching ------------------------------------------------------------
  async function load() {
    // Cancel the previous request: stale results must never land.
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    const activeQuery = query;

    countEl.textContent = activeQuery ? 'Searching…' : 'Loading…';
    showLoading();

    const path = activeQuery
      ? `/memory/search?q=${encodeURIComponent(activeQuery)}&limit=${SEARCH_LIMIT}`
      : `/memory?limit=${RECENT_LIMIT}`;

    try {
      const payload = await get(path, { signal });
      if (disposed || signal.aborted || activeQuery !== query) return;
      const records = activeQuery ? payload?.results : payload?.memories;
      const items = Array.isArray(records) ? records : [];
      countEl.textContent = activeQuery
        ? `${items.length} match${items.length === 1 ? '' : 'es'}`
        : `${items.length} recent`;
      renderList(items);
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      countEl.textContent = '';
      showError(err?.message || 'The memory service did not answer.', load);
    }
  }

  function scheduleSearch() {
    query = searchInput.value.trim();
    if (debounceTimer) clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => {
      debounceTimer = null;
      void load();
    }, SEARCH_DEBOUNCE_MS);
  }

  searchInput.addEventListener('input', scheduleSearch);
  // Escape clears the field and returns to the recent list.
  searchInput.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && searchInput.value) {
      event.stopPropagation();
      searchInput.value = '';
      scheduleSearch();
    }
  });

  // ---- add-memory sheet ----------------------------------------------------
  function openSheet() {
    if (sheetTeardown) return;

    const content = el('textarea', {
      class: 'field',
      rows: '3',
      'aria-label': 'Memory content',
      placeholder: 'What should LEO remember?',
      maxlength: '4000',
    });

    const category = el('select', { class: 'field', 'aria-label': 'Category' },
      ...CATEGORIES.map((value) => el('option', { value }, value)));
    category.value = 'semantic';

    const kind = el('select', { class: 'field', 'aria-label': 'Kind' },
      ...KINDS.map((value) => el('option', { value }, value)));
    kind.value = 'fact';

    const tags = el('input', {
      class: 'field',
      type: 'text',
      'aria-label': 'Tags',
      placeholder: 'comma, separated, tags',
      autocomplete: 'off',
    });

    const confidenceValue = el('output', { class: 'mv-confidence__value', text: '0.70' });
    const confidence = el('input', {
      class: 'mv-slider',
      type: 'range',
      min: '0',
      max: '1',
      step: '0.05',
      value: '0.7',
      'aria-label': 'Confidence',
    });
    confidence.addEventListener('input', () => {
      confidenceValue.textContent = Number(confidence.value).toFixed(2);
    });

    const errorEl = el('p', { class: 'mv-sheet__error', role: 'alert', hidden: true });

    const submit = el('button', { class: 'btn btn--primary', type: 'submit' }, 'Save memory');
    const cancel = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Cancel');

    const field = (label, control) => el(
      'label',
      { class: 'mv-field' },
      el('span', { class: 'mv-field__label', text: label }),
      control,
    );

    const form = el(
      'form',
      { class: 'sheet sheet--memory pop', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'memory-sheet-title', novalidate: true },
      el('h2', { class: 'sheet__title', id: 'memory-sheet-title', text: 'Add memory' }),
      field('Content', content),
      el('div', { class: 'mv-field-row' }, field('Category', category), field('Kind', kind)),
      field('Tags', tags),
      el('div', { class: 'mv-field' },
        el('span', { class: 'mv-field__label' }, 'Confidence ', confidenceValue),
        confidence),
      errorEl,
      el('div', { class: 'sheet__actions' }, cancel, submit),
    );

    const scrim = el('div', { class: 'sheet-scrim' });

    const previouslyFocused = document.activeElement;
    const close = () => {
      document.removeEventListener('keydown', onKeydown);
      sheetTeardown = null;
      scrim.remove();
      form.remove();
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus();
    };
    const onKeydown = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
        return;
      }
      // Focus trap: Tab cycles inside the sheet, never behind the scrim.
      if (event.key === 'Tab') {
        const focusables = [...form.querySelectorAll(
          'button:not(:disabled), input, select, textarea, [tabindex]:not([tabindex="-1"])',
        )].filter((node) => !node.hidden && node.offsetParent !== null);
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
      }
    };

    cancel.addEventListener('click', close);
    scrim.addEventListener('click', close);
    document.addEventListener('keydown', onKeydown);

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      errorEl.hidden = true;

      const text = content.value.trim();
      if (!text) {
        errorEl.textContent = 'Memory content must not be empty.';
        errorEl.hidden = false;
        content.focus();
        return;
      }

      const body = {
        content: text,
        category: category.value,
        kind: kind.value,
        tags: tags.value.split(',').map((t) => t.trim()).filter(Boolean),
        confidence: Number(Number(confidence.value).toFixed(2)),
      };

      submit.disabled = true;
      submit.classList.add('is-loading');
      try {
        await post('/memory', body);
        close();
        // A new memory should appear in the recent list; clear any search.
        searchInput.value = '';
        query = '';
        void load();
      } catch (err) {
        // The API's 400 detail ("memory content must not be empty" / an
        // invalid category or kind) is the useful sentence: show it inline.
        const detail = detailText(err?.detail);
        errorEl.textContent = detail || err?.message || 'The memory could not be saved.';
        errorEl.hidden = false;
      } finally {
        submit.disabled = false;
        submit.classList.remove('is-loading');
      }
    });

    sheetTeardown = close;
    document.body.append(scrim, form);
    content.focus();
  }

  addButton.addEventListener('click', () => openSheet());

  void load();

  // ---- teardown ------------------------------------------------------------
  return () => {
    disposed = true;
    controller?.abort();
    if (debounceTimer) clearTimeout(debounceTimer);
    if (sheetTeardown) sheetTeardown();
  };
}
