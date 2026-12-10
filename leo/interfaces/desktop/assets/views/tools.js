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
 *        and sent back only because the server gave it to us.
 *   429  rate limited       - Retry-After is not readable through the JSON
 *        wrapper, so the wait is derived from metadata.quota.reset_at; the
 *        Execute button stays disabled until the wait ends.
 *   404  unknown tool / 400 invalid arguments - shown inline.
 *
 * Server-derived text is always inserted with textContent.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { statusTone } from '../lib/format.js';
import { icon } from '../icons.js';

const CSS_HREF = new URL('./tools.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="tools"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'tools';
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

function iconSpan(name) {
  const span = el('span', { class: 'tl-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

function humanize(key) {
  const words = String(key).replace(/[_-]+/g, ' ').trim();
  return words ? words[0].toUpperCase() + words.slice(1) : '';
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

function prettyJson(value) {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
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

/** JSON-schema type of one property, as a short label. */
function typeOf(spec) {
  if (!isPlainObject(spec)) return '';
  if (Array.isArray(spec.type)) return spec.type.filter((t) => typeof t === 'string').join(' | ');
  if (typeof spec.type === 'string') return spec.type;
  if (spec.enum) return 'enum';
  return '';
}

function schemaProperties(schema) {
  return isPlainObject(schema) && isPlainObject(schema.properties) ? schema.properties : {};
}

function requiredNames(schema) {
  return Array.isArray(schema?.required) ? schema.required.filter((n) => typeof n === 'string') : [];
}

function riskBadge(risk) {
  const value = String(risk || 'low');
  const tone = statusTone(value);
  return el('span', {
    class: `badge${tone !== 'neutral' ? ` badge--${tone}` : ''}`,
    text: `${value} risk`,
  });
}

function toneBadge(label, tone) {
  return el('span', {
    class: `badge${tone && tone !== 'neutral' ? ` badge--${tone}` : ''}`,
    text: label,
  });
}

/** Semantic tone for a ToolResult decision. */
function decisionTone(decision, success) {
  const value = String(decision || '').toLowerCase();
  if (/deny|denied|block|error|fail|unknown/.test(value)) return 'danger';
  if (/rate|limit|pending|approval|wait/.test(value)) return 'warning';
  if (/allow|ok|success|complete|dry/.test(value) || !value) return success ? 'success' : 'danger';
  return success ? 'success' : 'danger';
}

function formatDuration(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value)) return '';
  return value < 1000 ? `${Math.round(value)} ms` : `${(value / 1000).toFixed(1)} s`;
}

/**
 * Render one value for a human.
 * Primitives become text, objects labelled key/value rows and long text a
 * scrollable <pre>. Depth is capped so a deep tree cannot explode the panel.
 */
function renderValue(value, depth = 0) {
  if (value === null || value === undefined) {
    return el('span', { class: 'tl-empty', text: 'None' });
  }
  if (typeof value === 'boolean') {
    return el('span', { class: `tl-chip${value ? ' tl-chip--ok' : ''}`, text: value ? 'true' : 'false' });
  }
  if (typeof value === 'number') return el('span', { class: 'tl-num', text: String(value) });
  if (typeof value === 'string') {
    // Long or multi-line text (tool output) goes into a scrollable pre.
    if (value.length > 280 || (value.match(/\n/g) || []).length > 4) {
      return el('pre', { class: 'tl-pre', tabindex: '0', text: value });
    }
    return el('span', { class: 'tl-text', text: value });
  }
  if (Array.isArray(value)) {
    if (!value.length) return el('span', { class: 'tl-empty', text: 'Empty list' });
    const allScalar = value.every(
      (item) => item === null || ['string', 'number', 'boolean'].includes(typeof item),
    );
    const allShort = value.every((item) => typeof item !== 'string' || item.length < 60);
    if (allScalar && allShort) {
      return el('span', { class: 'tl-chips' },
        ...value.map((item) => el('span', { class: 'tl-chip', text: String(item) })));
    }
    return el('ol', { class: 'tl-ordered' },
      ...value.map((item) => el('li', {}, renderValue(item, depth + 1))));
  }
  if (isPlainObject(value)) {
    const keys = Object.keys(value);
    if (!keys.length) return el('span', { class: 'tl-empty', text: 'Empty object' });
    if (depth >= 2) return el('pre', { class: 'tl-pre', tabindex: '0', text: prettyJson(value) });
    const dl = el('dl', { class: 'tl-kv' });
    for (const key of keys) {
      dl.append(
        el('dt', { class: 'tl-kv__key', text: humanize(key) }),
        el('dd', { class: 'tl-kv__value' }, renderValue(value[key], depth + 1)),
      );
    }
    return dl;
  }
  return el('span', { class: 'tl-text', text: String(value) });
}

function emptyBlock(iconName, title, hint) {
  return el('div', { class: 'empty' },
    el('div', { class: 'empty__icon' }, iconSpan(iconName)),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: hint }));
}

function errorBlock(title, err, retry) {
  const box = el('div', { class: 'empty tl-error', role: 'alert' },
    el('div', { class: 'empty__icon' }, iconSpan('alert')),
    el('span', { class: 'empty__title', text: title }),
    el('span', { class: 'empty__hint', text: err?.message || 'The LEO service did not answer.' }));
  const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
  button.addEventListener('click', retry);
  box.append(button);
  return box;
}

function noticeCard(tone, title, message) {
  return el('div', { class: `card tl-notice tl-notice--${tone}`, role: 'alert' },
    el('div', { class: 'tl-notice__head' },
      iconSpan(tone === 'danger' ? 'alert' : tone === 'warning' ? 'warning' : 'info'),
      el('span', { class: 'tl-notice__title', text: title })),
    message ? el('p', { class: 'tl-notice__text', text: message }) : null);
}

/** A boolean switch button; `.switch` styling comes from components.css. */
function switchControl(label) {
  const state = el('span', { class: 'tl-switch__state', text: 'off' });
  const button = el('button', {
    type: 'button',
    class: 'switch',
    role: 'switch',
    'aria-checked': 'false',
    'aria-label': label,
  });
  const set = (on) => {
    button.setAttribute('aria-checked', String(on));
    state.textContent = on ? 'on' : 'off';
  };
  button.addEventListener('click', () => set(button.getAttribute('aria-checked') !== 'true'));
  return {
    row: el('span', { class: 'tl-switch-row' }, button, state),
    button,
    get: () => button.getAttribute('aria-checked') === 'true',
    set,
  };
}

/**
 * One generated argument field.
 * @returns {{name: string, required: boolean, element: HTMLElement,
 *   read: () => {ok: boolean, value?: unknown, error?: string},
 *   setError: (m: string) => void, clearError: () => void,
 *   focus: () => void}}
 */
function buildField(name, spec, required) {
  const type = typeOf(spec);
  const description = isPlainObject(spec) && typeof spec.description === 'string'
    ? spec.description
    : '';
  const inputId = `tl-arg-${(buildField.seq += 1)}`;
  const errorEl = el('p', { class: 'tl-field__error', role: 'alert', hidden: true });

  let control;
  let read;
  let focus;

  if (type === 'boolean') {
    const sw = switchControl(name);
    control = sw.row;
    read = () => ({ ok: true, value: sw.get() });
    focus = () => sw.button.focus();
  } else if (type === 'number' || type === 'integer') {
    const input = el('input', {
      class: 'field',
      id: inputId,
      type: 'number',
      step: type === 'integer' ? '1' : 'any',
      autocomplete: 'off',
    });
    control = input;
    read = () => {
      const raw = input.value.trim();
      if (!raw) return { ok: true, value: undefined };
      const num = Number(raw);
      if (!Number.isFinite(num)) return { ok: false, error: 'Enter a number.' };
      return { ok: true, value: num };
    };
    focus = () => input.focus();
  } else if (type === 'array' || type === 'object') {
    const input = el('textarea', {
      class: 'field tl-mono',
      id: inputId,
      rows: '3',
      spellcheck: 'false',
      placeholder: type === 'array' ? 'JSON array, e.g. ["a", "b"]' : 'JSON object, e.g. {"key": "value"}',
    });
    control = input;
    read = () => {
      const raw = input.value.trim();
      if (!raw) return { ok: true, value: undefined };
      let parsed;
      try {
        parsed = JSON.parse(raw);
      } catch {
        return { ok: false, error: 'Enter valid JSON.' };
      }
      if (type === 'array' && !Array.isArray(parsed)) return { ok: false, error: 'Expected a JSON array.' };
      if (type === 'object' && !isPlainObject(parsed)) return { ok: false, error: 'Expected a JSON object.' };
      return { ok: true, value: parsed };
    };
    focus = () => input.focus();
  } else {
    // string (and anything unrecognized): a plain text input.
    const input = el('input', {
      class: 'field',
      id: inputId,
      type: 'text',
      autocomplete: 'off',
    });
    control = input;
    read = () => ({ ok: true, value: input.value });
    focus = () => input.focus();
  }

  const element = el('div', { class: 'tl-field' },
    el('div', { class: 'tl-field__label' },
      el('label', { class: 'tl-field__name', for: inputId, text: name }),
      required ? el('span', { class: 'tl-field__req', text: 'required' }) : null,
      type ? el('span', { class: 'tl-chip tl-chip--type', text: type }) : null),
    control,
    description ? el('p', { class: 'tl-field__hint', text: description }) : null,
    errorEl);

  return {
    name,
    required,
    element,
    read,
    focus,
    setError(message) {
      errorEl.textContent = message;
      errorEl.hidden = false;
      control.setAttribute?.('aria-invalid', 'true');
    },
    clearError() {
      errorEl.hidden = true;
      control.removeAttribute?.('aria-invalid');
    },
  };
}
buildField.seq = 0;

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let listController = null;
  let execController = null;
  let retryTimer = null;
  let tools = [];
  let query = '';
  let selectedName = null;
  let dryRun = false;
  let rateLimitedUntil = 0;
  // Approval ids keyed by tool name; filled only from a server 409.
  const approvalIds = new Map();

  const root = el('div', { class: 'tools-view' });

  // ---- toolbar -------------------------------------------------------------
  const searchInput = el('input', {
    class: 'field tl-search__input',
    type: 'search',
    placeholder: 'Search tools…',
    'aria-label': 'Search tools',
    autocomplete: 'off',
    spellcheck: 'false',
  });
  const refreshButton = el(
    'button',
    { class: 'icon-btn', type: 'button', 'aria-label': 'Refresh tools' },
    iconSpan('refresh'),
  );
  const toolbar = el('div', { class: 'tl-toolbar' },
    el('h2', { class: 'tl-toolbar__title', text: 'Tools' }),
    el('div', { class: 'tl-search' }, iconSpan('search'), searchInput),
    refreshButton);

  const countEl = el('p', { class: 'tl-count', role: 'status', 'aria-live': 'polite' });
  const catalogEl = el('div', { class: 'tl-catalog', 'aria-busy': 'false' });
  const detailEl = el('aside', { class: 'tl-detail', 'aria-label': 'Tool details' });

  root.append(toolbar, countEl, el('div', { class: 'tl-body' },
    el('section', { class: 'tl-list-host', 'aria-label': 'Tool catalog' }, catalogEl),
    detailEl));
  container.replaceChildren(root);

  // ---- catalog -------------------------------------------------------------
  function matches(tool) {
    if (!query) return true;
    const needle = query.toLowerCase();
    const params = schemaProperties(tool?.input_schema);
    const haystack = [
      tool?.name,
      tool?.description,
      tool?.category,
      tool?.risk,
      ...Object.keys(params),
    ].filter((v) => typeof v === 'string').join(' ').toLowerCase();
    return haystack.includes(needle);
  }

  function toolCard(tool) {
    const name = String(tool?.name || '');
    const params = schemaProperties(tool?.input_schema);
    const chips = el('span', { class: 'tl-chips' });
    if (tool?.category) chips.append(el('span', { class: 'tl-chip', text: tool.category }));
    for (const [param, spec] of Object.entries(params)) {
      const type = typeOf(spec);
      chips.append(el('span', {
        class: 'tl-chip tl-chip--type',
        text: type ? `${param}: ${type}` : param,
      }));
    }

    const card = el('button', {
      type: 'button',
      class: 'card tl-card',
      'aria-pressed': String(selectedName === name),
      'data-tool-name': name,
    },
      el('span', { class: 'tl-card__head' },
        el('span', { class: 'tl-card__name', text: name || 'Unnamed tool' }),
        riskBadge(tool?.risk)),
      el('span', { class: 'tl-card__desc', text: tool?.description || 'No description.' }),
      chips.childElementCount ? chips : null);

    card.addEventListener('click', () => selectTool(name));
    return card;
  }

  function renderCatalog() {
    const items = tools.filter(matches);
    countEl.textContent = query
      ? `${items.length} of ${tools.length} tools`
      : `${tools.length} tool${tools.length === 1 ? '' : 's'}`;

    if (!tools.length) {
      catalogEl.setAttribute('aria-busy', 'false');
      catalogEl.replaceChildren(
        emptyBlock('tools', 'No tools registered', 'Tools appear here once the LEO registry has entries.'),
      );
      return;
    }
    if (!items.length) {
      catalogEl.setAttribute('aria-busy', 'false');
      catalogEl.replaceChildren(
        emptyBlock('search', 'No matching tools', `Nothing matches “${query}”. Try a broader term.`),
      );
      return;
    }
    catalogEl.setAttribute('aria-busy', 'false');
    catalogEl.replaceChildren(...items.map(toolCard));
  }

  function selectTool(name) {
    selectedName = name || null;
    for (const card of catalogEl.querySelectorAll('.tl-card')) {
      card.setAttribute('aria-pressed', String(card.dataset.toolName === selectedName));
    }
    renderDetail();
  }

  // ---- detail + execute ----------------------------------------------------
  function parameterSummary(tool) {
    const props = schemaProperties(tool?.input_schema);
    const required = new Set(requiredNames(tool?.input_schema));
    const entries = Object.entries(props);
    if (!entries.length) return el('p', { class: 'tl-muted', text: 'This tool takes no parameters.' });

    return el('table', { class: 'tl-table' },
      el('caption', { class: 'tl-table__caption', text: 'Parameters' }),
      el('thead', {},
        el('tr', {},
          el('th', { scope: 'col', text: 'Name' }),
          el('th', { scope: 'col', text: 'Type' }),
          el('th', { scope: 'col', text: 'Required' }),
          el('th', { scope: 'col', text: 'Description' }))),
      el('tbody', {}, ...entries.map(([name, spec]) => el('tr', {},
        el('td', {}, el('code', { class: 'tl-code', text: name })),
        el('td', {}, el('span', { class: 'tl-chip tl-chip--type', text: typeOf(spec) || 'any' })),
        el('td', {}, required.has(name)
          ? el('span', { class: 'badge badge--warning', text: 'required' })
          : el('span', { class: 'tl-muted', text: 'optional' })),
        el('td', { class: 'tl-table__desc' },
          isPlainObject(spec) && typeof spec.description === 'string' ? spec.description : '—')))));
  }

  function renderDetail() {
    // A new detail panel supersedes the previous request and countdown.
    execController?.abort();
    execController = null;
    if (retryTimer) {
      clearInterval(retryTimer);
      retryTimer = null;
    }

    const tool = tools.find((item) => item?.name === selectedName);
    if (!tool) {
      detailEl.replaceChildren(
        emptyBlock('tools', 'Select a tool', 'Pick a tool from the list to inspect its parameters and run it.'),
      );
      return;
    }

    const name = String(tool.name);
    const props = schemaProperties(tool.input_schema);
    const required = requiredNames(tool.input_schema);
    const fields = [];

    const form = el('form', { class: 'tl-form', novalidate: true });
    for (const [param, spec] of Object.entries(props)) {
      const field = buildField(param, spec, required.includes(param));
      fields.push(field);
      form.append(field.element);
    }
    if (!fields.length) form.append(el('p', { class: 'tl-muted', text: 'No arguments needed.' }));

    const dry = switchControl('Dry run');
    dry.set(dryRun);
    dry.button.addEventListener('click', () => {
      // switchControl already flipped the button; mirror it into view state.
      dryRun = dry.get();
    });

    const resultHost = el('section', { class: 'tl-result', 'aria-label': 'Tool result' });
    const rateNote = el('p', { class: 'tl-rate', role: 'status', 'aria-live': 'polite' });

    const execButton = el('button', { class: 'btn btn--primary', type: 'submit' },
      iconSpan('play'), 'Execute');
    const execRow = el('div', { class: 'tl-actions' },
      el('span', { class: 'tl-dry' }, dry.row,
        el('span', { class: 'tl-dry__label', text: 'Dry run' })),
      execButton);

    const detailHead = el('div', { class: 'tl-detail__head' },
      el('div', { class: 'tl-detail__titles' },
        el('h3', { class: 'tl-detail__title', text: name }),
        el('div', { class: 'tl-detail__meta' },
          riskBadge(tool.risk),
          tool.version ? el('span', { class: 'tl-muted', text: `v${tool.version}` }) : null,
          tool.category ? el('span', { class: 'tl-chip', text: tool.category }) : null)),
      tool.description ? el('p', { class: 'tl-detail__sub', text: tool.description }) : null);

    form.append(
      parameterSummary(tool),
      execRow,
      rateNote);

    detailEl.replaceChildren(detailHead, form, resultHost);

    // Rate limit may still be counting down from an earlier run.
    let executing = false;
    const syncRateState = () => {
      const left = Math.ceil((rateLimitedUntil - Date.now()) / 1000);
      if (left > 0) {
        execButton.disabled = true;
        rateNote.textContent = `Rate limited. Execute re-enables in ${left}s.`;
        return;
      }
      rateLimitedUntil = 0;
      execButton.disabled = executing;
      rateNote.textContent = '';
      if (retryTimer) {
        clearInterval(retryTimer);
        retryTimer = null;
      }
    };
    syncRateState();
    if (rateLimitedUntil > Date.now()) {
      retryTimer = setInterval(syncRateState, 1000);
    }

    /** Read the form into an arguments object, or null when a field is bad. */
    function collectArguments() {
      const args = {};
      let firstBad = null;
      for (const field of fields) {
        field.clearError();
        const outcome = field.read();
        if (!outcome.ok) {
          field.setError(outcome.error || 'Invalid value.');
          firstBad = firstBad || field;
          continue;
        }
        const value = outcome.value;
        const missing = value === undefined
          || (typeof value === 'string' && !value.trim())
          || (field.required && Array.isArray(value) && !value.length);
        if (field.required && missing) {
          field.setError(`${field.name} is required.`);
          firstBad = firstBad || field;
          continue;
        }
        if (missing) continue; // optional and untouched
        args[field.name] = value;
      }
      if (firstBad) {
        firstBad.focus();
        return null;
      }
      return args;
    }

    function renderOutcome(payload, wasDryRun) {
      if (!isPlainObject(payload)) {
        resultHost.replaceChildren(
          el('h4', { class: 'tl-result__title', text: 'Result' }),
          renderValue(payload));
        return;
      }
      const decision = String(payload.decision || (payload.success ? 'completed' : 'failed'));
      const success = payload.success !== false;
      const tone = decisionTone(decision, success);
      const duration = formatDuration(payload.duration_ms);

      const head = el('div', { class: 'tl-result__head' },
        toneBadge(decision.replace(/_/g, ' '), tone),
        wasDryRun ? el('span', { class: 'badge badge--info', text: 'dry run' }) : null,
        duration ? el('span', { class: 'tl-result__meta', text: duration }) : null);

      const parts = [el('h4', { class: 'tl-result__title', text: 'Result' }), head];
      if (payload.error) {
        parts.push(el('p', { class: 'tl-error-text', text: String(payload.error) }));
      }
      if ('output' in payload) {
        parts.push(el('div', { class: 'tl-result__block' },
          el('h5', { class: 'tl-result__label', text: 'Output' }),
          renderValue(payload.output)));
      }
      if (isPlainObject(payload.metadata) && Object.keys(payload.metadata).length) {
        parts.push(el('details', { class: 'tl-meta' },
          el('summary', { class: 'tl-meta__summary', text: 'Metadata' }),
          renderValue(payload.metadata)));
      }
      if (payload.call_id) {
        parts.push(el('p', { class: 'tl-result__meta', text: `call ${payload.call_id}` }));
      }
      resultHost.replaceChildren(...parts);
    }

    function approvalCard(message, approvalId) {
      const open = el('button', { class: 'btn btn--primary', type: 'button' }, 'Open Approvals');
      open.addEventListener('click', () => {
        globalThis.location.hash = '#/approvals';
      });
      return el('div', { class: 'card tl-approval', role: 'alert' },
        el('div', { class: 'tl-approval__head' },
          iconSpan('shield'),
          el('span', { class: 'tl-approval__title', text: 'Approval required' })),
        el('p', { class: 'tl-approval__text', text: message || 'A human must approve this tool call before it can run.' }),
        approvalId
          ? el('p', { class: 'tl-approval__id' },
            el('span', { class: 'tl-kv__key', text: 'Approval' }),
            el('code', { class: 'tl-code', text: approvalId }))
          : null,
        el('p', { class: 'tl-approval__hint', text: 'Review and resolve it in Approvals, then run the tool again.' }),
        open);
    }

    function retrySeconds(detail) {
      // The 429 body is the ToolResult itself, so detail is the payload.
      const quota = isPlainObject(detail) && isPlainObject(detail.metadata)
        && isPlainObject(detail.metadata.quota) ? detail.metadata.quota : null;
      const resetAt = quota ? Number(quota.reset_at) : NaN;
      if (Number.isFinite(resetAt)) {
        return Math.max(1, Math.ceil(resetAt - Date.now() / 1000));
      }
      return 30;
    }

    function handleError(err, pendingSignature = '') {
      const status = Number(err?.status) || 0;
      const detail = err?.detail;

      if (status === 409) {
        const message = detailText(detail) || err?.message || '';
        const match = /approval required:\s*([^\s,;]+)/i.exec(message);
        const approvalId = match ? match[1] : '';
        // Remember only an id the server actually sent.
        if (approvalId) approvalIds.set(name, { id: approvalId, signature: pendingSignature });
        resultHost.replaceChildren(approvalCard(message, approvalId));
        return;
      }
      if (status === 429) {
        const seconds = retrySeconds(detail);
        rateLimitedUntil = Date.now() + seconds * 1000;
        syncRateState();
        if (!retryTimer) retryTimer = setInterval(syncRateState, 1000);
        resultHost.replaceChildren(noticeCard('warning', 'Rate limited',
          `The tool budget is exhausted. Try again in ${seconds}s.`));
        return;
      }
      if (status === 404) {
        resultHost.replaceChildren(noticeCard('danger', 'Unknown tool',
          'This tool is no longer available. Refresh the list and pick another.'));
        return;
      }
      if (status === 400) {
        resultHost.replaceChildren(noticeCard('danger', 'Invalid arguments',
          detailText(detail) || err?.message || 'The tool rejected the arguments.'));
        return;
      }
      resultHost.replaceChildren(noticeCard('danger', 'Execution failed',
        err?.message || 'The tool did not complete.'));
    }

    async function run() {
      if (executing) return;
      const args = collectArguments();
      if (!args) return;

      execController?.abort();
      execController = new AbortController();
      const { signal } = execController;

      executing = true;
      execButton.disabled = true;
      execButton.classList.add('is-loading');
      resultHost.replaceChildren(
        el('div', { class: 'tl-pending', 'aria-busy': 'true' },
          el('span', { class: 'skeleton skeleton--text' }),
          el('span', { class: 'skeleton skeleton--text tl-skeleton__short' })));

      const wasDryRun = dryRun;
      const body = { arguments: args, dry_run: wasDryRun };
      // An approval id is bound to the EXACT call it was issued for. Reuse it
      // only when the arguments (and dry-run flag) are unchanged; otherwise a
      // retry with edited arguments would present a stale, digest-bound id.
      const cached = approvalIds.get(name);
      const signature = JSON.stringify([args, wasDryRun]);
      const approvalId = cached && cached.signature === signature ? cached.id : '';
      if (cached && !approvalId) approvalIds.delete(name); // arguments changed
      if (approvalId) body.approval_id = approvalId;

      try {
        const payload = await post(`/tools/${encodeURIComponent(name)}/execute`, body, { signal });
        if (disposed || signal.aborted) return;
        approvalIds.delete(name); // the call got through; the id is spent
        renderOutcome(payload, wasDryRun);
      } catch (err) {
        if (disposed || signal.aborted || isAbortError(err)) return;
        handleError(err, signature);
      } finally {
        executing = false;
        execButton.classList.remove('is-loading');
        execButton.disabled = rateLimitedUntil > Date.now();
      }
    }

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      void run();
    });
  }

  // ---- loading -------------------------------------------------------------
  async function loadTools() {
    listController?.abort();
    listController = new AbortController();
    const { signal } = listController;

    catalogEl.setAttribute('aria-busy', 'true');
    catalogEl.replaceChildren(...[0, 1, 2, 3].map(() =>
      el('div', { class: 'card tl-skeleton' },
        el('div', { class: 'skeleton skeleton--text tl-skeleton__title' }),
        el('div', { class: 'skeleton skeleton--text' }),
        el('div', { class: 'skeleton skeleton--text tl-skeleton__short' }))));

    try {
      const payload = await get('/tools', { signal });
      if (disposed || signal.aborted) return;
      tools = Array.isArray(payload?.tools) ? payload.tools : [];
      renderCatalog();
      // Keep a selection only if the tool survived the reload.
      if (selectedName && !tools.some((t) => t?.name === selectedName)) selectedName = null;
      renderDetail();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      catalogEl.setAttribute('aria-busy', 'false');
      countEl.textContent = '';
      catalogEl.replaceChildren(errorBlock('Tools could not load', err, () => void loadTools()));
    }
  }

  // ---- wiring --------------------------------------------------------------
  searchInput.addEventListener('input', () => {
    query = searchInput.value.trim();
    renderCatalog();
  });
  searchInput.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && searchInput.value) {
      event.stopPropagation();
      searchInput.value = '';
      query = '';
      renderCatalog();
    }
  });
  refreshButton.addEventListener('click', () => void loadTools());

  renderDetail(); // empty-selection hint before the first load resolves
  void loadTools();

  // ---- teardown ------------------------------------------------------------
  return () => {
    disposed = true;
    listController?.abort();
    execController?.abort();
    if (retryTimer) {
      clearInterval(retryTimer);
      retryTimer = null;
    }
  };
}
