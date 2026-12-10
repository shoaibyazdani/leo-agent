/* Models view: usage overview and the default-model switch.
 *
 *   GET  /models/usage   -> { usage: [model_usage rows] }
 *   POST /models/default -> { provider }   (ModelSelectRequest)
 *
 * A model_usage row (leo/db.py) is:
 *   { id, ts, provider, model, task_id, agent_id, input_tokens, output_tokens,
 *     latency_ms, cost, success, metadata }
 * Rows are aggregated here by provider/model; the share bar is plain CSS
 * widths, no chart library. Server text is inserted with textContent only.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { formatCount, relativeTime } from '../lib/format.js';
import { icon } from '../icons.js';

const CSS_HREF = new URL('./models.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="models"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'models';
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
  const span = el('span', { class: 'mdl-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

function detailText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
  return '';
}

/** "$0.0123" - the API reports fractional cents, so keep four places."""
function formatCost(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '—';
  if (n === 0) return '$0';
  if (n < 1) return `$${n.toFixed(4)}`;
  return `$${n.toFixed(2)}`;
}

/**
 * Fold usage rows into one entry per provider/model, newest-first input.
 * @returns {{key: string, provider: string, model: string, requests: number,
 *   inputTokens: number, outputTokens: number, tokens: number, cost: number,
 *   failures: number, lastSeen: string}[]}
 */
export function aggregateUsage(rows) {
  const byKey = new Map();
  for (const row of Array.isArray(rows) ? rows : []) {
    if (!row || typeof row !== 'object') continue;
    const provider = String(row.provider ?? '') || 'unknown';
    const model = String(row.model ?? '');
    const key = `${provider}\u0000${model}`;
    let entry = byKey.get(key);
    if (!entry) {
      entry = {
        key, provider, model, requests: 0, inputTokens: 0, outputTokens: 0,
        tokens: 0, cost: 0, failures: 0, lastSeen: '',
      };
      byKey.set(key, entry);
    }
    const input = Number(row.input_tokens) || 0;
    const output = Number(row.output_tokens) || 0;
    entry.requests += 1;
    entry.inputTokens += input;
    entry.outputTokens += output;
    entry.tokens += input + output;
    entry.cost += Number(row.cost) || 0;
    if (row.success === 0 || row.success === false) entry.failures += 1;
    const ts = String(row.ts ?? '');
    if (ts && ts > entry.lastSeen) entry.lastSeen = ts; // ISO sorts lexically
  }
  // Busiest first: most requests, then most tokens.
  return [...byKey.values()].sort((a, b) => b.requests - a.requests || b.tokens - a.tokens);
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let controller = null;

  const root = el('div', { class: 'models-view' });

  const refreshButton = el(
    'button',
    { class: 'btn btn--secondary', type: 'button' },
    iconSpan('refresh'),
    'Refresh',
  );

  const defaultCard = el('section', { class: 'card mdl-default', 'aria-label': 'Default model' });
  const summaryEl = el('div', { class: 'mdl-summary' });
  const tableHost = el('div', { class: 'mdl-usage' });
  const toastHost = el('div', { class: 'mdl-toast', role: 'status', 'aria-live': 'polite', hidden: true });

  root.append(
    el('div', { class: 'mdl-toolbar' }, el('h2', { class: 'mdl-heading', text: 'Usage' }), refreshButton),
    defaultCard,
    summaryEl,
    tableHost,
    toastHost,
  );
  container.replaceChildren(root);

  // ---- feedback ------------------------------------------------------------
  let toastTimer = null;
  function flash(message, kind = 'success') {
    if (toastTimer) clearTimeout(toastTimer);
    toastHost.textContent = message;
    toastHost.dataset.kind = kind;
    toastHost.hidden = false;
    toastTimer = setTimeout(() => {
      toastTimer = null;
      toastHost.hidden = true;
    }, 3000);
  }

  function showError(host, message, retry) {
    const box = el('div', { class: 'empty mdl-error', role: 'alert' });
    box.append(
      el('div', { class: 'empty__icon' }, iconSpan('alert')),
      el('span', { class: 'empty__title', text: 'Usage could not load' }),
      el('span', { class: 'empty__hint', text: message }),
    );
    const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
    button.addEventListener('click', () => retry());
    box.append(button);
    host.replaceChildren(box);
  }

  // ---- default model -------------------------------------------------------
  function renderDefault(providers, defaultProvider) {
    defaultCard.replaceChildren();
    const header = el('div', { class: 'mdl-default__header' },
      el('h3', { class: 'card__title', text: 'Default model' }));
    defaultCard.append(header);

    if (!defaultProvider) {
      defaultCard.append(el('p', {
        class: 'card__body',
        text: 'The current default is not reported by this API yet. Pick one below to set it.',
      }));
    } else {
      const current = providers.find((p) => p.name === defaultProvider);
      defaultCard.append(el('p', { class: 'mdl-default__current' },
        el('span', { class: 'badge badge--success', text: 'default' }),
        el('span', { class: 'mdl-default__name', text: defaultProvider }),
        current?.model ? el('span', { class: 'mdl-muted', text: current.model }) : null));
    }

    if (!providers.length) {
      defaultCard.append(el('p', {
        class: 'card__body',
        text: 'No selectable providers were reported. Usage below still shows what ran.',
      }));
      return;
    }

    const list = el('ul', { class: 'mdl-providers' });
    for (const provider of providers) {
      const isDefault = provider.name === defaultProvider;
      const row = el('li', { class: 'mdl-provider' });
      const label = el('div', { class: 'mdl-provider__label' },
        el('span', { class: 'mdl-provider__name', text: provider.name }),
        provider.model ? el('span', { class: 'mdl-muted', text: provider.model }) : null);
      const action = el('button', {
        class: `btn ${isDefault ? 'btn--secondary' : 'btn--primary'}`,
        type: 'button',
        disabled: isDefault,
        'data-provider': provider.name,
        'aria-label': isDefault ? `${provider.name} is the default` : `Set ${provider.name} as default`,
      }, isDefault ? 'Current' : 'Set default');
      action.addEventListener('click', () => void setDefault(provider.name, action));
      row.append(label, action);
      list.append(row);
    }
    defaultCard.append(list);
  }

  async function setDefault(name, button) {
    // Confirm before switching: it changes what every next turn runs on.
    const ok = globalThis.confirm?.(`Make "${name}" the default model? New messages will use it immediately.`) ?? true;
    if (!ok) return;

    button.disabled = true;
    button.classList.add('is-loading');
    try {
      const result = await post('/models/default', { provider: name });
      const warning = result?.warning ? ` (${result.warning})` : '';
      flash(result?.persisted === false
        ? `Default is now ${name} for this session${warning}`
        : `Default model set to ${name}`, result?.persisted === false ? 'warning' : 'success');
      await load();
    } catch (err) {
      flash(detailText(err?.detail) || err?.message || 'The default model could not be changed.', 'danger');
      button.disabled = false;
      button.classList.remove('is-loading');
    }
  }

  // ---- usage overview ------------------------------------------------------
  function renderUsage(rows) {
    const entries = aggregateUsage(rows);
    const totals = entries.reduce(
      (acc, e) => ({
        requests: acc.requests + e.requests,
        tokens: acc.tokens + e.tokens,
        cost: acc.cost + e.cost,
      }),
      { requests: 0, tokens: 0, cost: 0 },
    );

    summaryEl.replaceChildren(
      stat('Requests', formatCount(totals.requests)),
      stat('Tokens', formatCount(totals.tokens)),
      stat('Cost', formatCost(totals.cost)),
      stat('Models', formatCount(entries.length)),
    );

    if (!entries.length) {
      const box = el('div', { class: 'empty' });
      box.append(
        el('div', { class: 'empty__icon' }, iconSpan('models')),
        el('span', { class: 'empty__title', text: 'No usage yet' }),
        el('span', { class: 'empty__hint', text: 'Model calls are recorded here once LEO answers a message.' }),
      );
      tableHost.replaceChildren(box);
      return;
    }

    const maxRequests = Math.max(...entries.map((e) => e.requests), 1);
    const table = el('table', { class: 'mdl-table' },
      el('caption', { class: 'sr-only', text: 'Requests per model' }),
      el('thead', {},
        el('tr', {},
          el('th', { scope: 'col', text: 'Model' }),
          el('th', { scope: 'col', text: 'Requests' }),
          el('th', { scope: 'col', text: 'Tokens' }),
          el('th', { scope: 'col', text: 'Cost' }),
          el('th', { scope: 'col', text: 'Last used' }))));

    const body = el('tbody');
    for (const entry of entries) {
      const share = Math.max(2, Math.round((entry.requests / maxRequests) * 100));
      const shareBar = el('div', {
        class: 'mdl-share',
        role: 'img',
        'aria-label': `${entry.requests} of ${totals.requests} requests (${Math.round((entry.requests / Math.max(totals.requests, 1)) * 100)}%)`,
      });
      const fill = el('span', { class: 'mdl-share__fill' });
      fill.style.width = `${share}%`;
      shareBar.append(fill);

      const modelCell = el('td', { class: 'mdl-table__model' },
        el('span', { class: 'mdl-table__provider', text: entry.provider }),
        entry.model ? el('span', { class: 'mdl-table__name', text: entry.model }) : null,
        shareBar);

      body.append(el('tr', {},
        modelCell,
        el('td', { class: 'mdl-num', text: formatCount(entry.requests) }),
        el('td', { class: 'mdl-num', text: formatCount(entry.tokens) }),
        el('td', { class: 'mdl-num', text: formatCost(entry.cost) }),
        el('td', { class: 'mdl-table__when', text: entry.lastSeen ? relativeTime(entry.lastSeen) : '—' })));
    }
    table.append(body);
    tableHost.replaceChildren(table);
  }

  function stat(label, value) {
    return el('div', { class: 'mdl-stat' },
      el('span', { class: 'mdl-stat__value', text: value }),
      el('span', { class: 'mdl-stat__label', text: label }));
  }

  // ---- fetching ------------------------------------------------------------
  async function load() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;

    refreshButton.disabled = true;
    refreshButton.classList.add('is-loading');

    tableHost.replaceChildren(
      el('div', { class: 'mdl-skeleton' },
        el('div', { class: 'skeleton skeleton--row' }),
        el('div', { class: 'skeleton skeleton--row' }),
        el('div', { class: 'skeleton skeleton--row' })),
    );

    try {
      // Usage and the provider catalog come from different endpoints: the
      // catalog (and the current default) live on /health, which is also the
      // only place the switcher can be populated from.
      const [payload, health] = await Promise.all([
        get('/models/usage', { signal }),
        get('/health', { signal }).catch(() => null),
      ]);
      if (disposed || signal.aborted) return;
      renderUsage(payload?.usage);

      const providers = Array.isArray(health?.catalog)
        ? health.catalog.filter((entry) => entry && entry.name)
        : [];
      const defaultProvider = health?.default_provider || '';
      renderDefault(providers, String(defaultProvider || ''));
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      summaryEl.replaceChildren();
      showError(tableHost, err?.message || 'The model service did not answer.', load);
    } finally {
      if (!disposed) {
        refreshButton.disabled = false;
        refreshButton.classList.remove('is-loading');
      }
    }
  }

  refreshButton.addEventListener('click', () => void load());
  void load();

  // ---- teardown ------------------------------------------------------------
  return () => {
    disposed = true;
    controller?.abort();
    if (toastTimer) clearTimeout(toastTimer);
  };
}
