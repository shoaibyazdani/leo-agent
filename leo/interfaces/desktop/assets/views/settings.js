/* Settings view: backend health and status, usage metrics, event durability,
 * the desktop shell bridge, appearance and product info.
 *
 * Read-only except the Refresh button and the shell's health/reload actions.
 * Every server-derived value is inserted with textContent; the shell controls
 * are only built when the preload bridge (window.leo) is present.
 */

import { get, isAbortError } from '../lib/api.js';
import { formatCount, relativeTime, statusTone } from '../lib/format.js';
import { icon } from '../icons.js';

const CSS_HREF = new URL('./settings.css', import.meta.url).href;
const REFRESH_MS = 15_000;
const METRICS_LIMIT = 100;

/** Per-mount CSS, injected once (a second mount reuses the same link). */
function ensureStyles() {
  if (document.querySelector('link[data-view-style="settings"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'settings';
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
  const span = el('span', { class: 'settings-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

/** "pending_approvals" -> "Pending approvals". */
function humanize(key) {
  return String(key ?? '')
    .replace(/[._-]+/g, ' ')
    .trim()
    .replace(/^\w/, (c) => c.toUpperCase());
}

function isStatusKey(key) {
  return /status|state|health|mode/i.test(String(key));
}

/** Status pill; the base .badge is the neutral tone. */
function badge(tone, text) {
  const cls = tone && tone !== 'neutral' ? `badge badge--${tone}` : 'badge';
  return el('span', { class: cls, text: String(text ?? '') });
}

/** Safe display for any JSON scalar (never stringifies an object inline). */
function formatValue(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number') return Number.isFinite(value) ? value.toLocaleString() : String(value);
  if (typeof value === 'object') {
    if (Array.isArray(value)) return value.length === 1 ? '1 item' : `${value.length} items`;
    const count = Object.keys(value).length;
    return count === 1 ? '1 field' : `${count} fields`;
  }
  return String(value);
}

/** One labelled row. `status` renders a string value as a tone-matched badge. */
function valueRow(label, value, { depth = 0, status = false } = {}) {
  const row = el('div', { class: depth > 0 ? 'settings-row settings-row--nested' : 'settings-row' });
  row.append(el('span', { class: 'settings-row__label', text: label }));
  const holder = el('span', { class: 'settings-row__value' });
  if (typeof value === 'boolean') holder.append(badge(value ? 'success' : 'neutral', value ? 'Yes' : 'No'));
  else if (status && typeof value === 'string' && value.trim()) holder.append(badge(statusTone(value), value));
  else holder.textContent = formatValue(value);
  row.append(holder);
  return row;
}

/** A numeric row with a success/warning badge. */
function countRow(label, value, { warnAbove = 0 } = {}) {
  const count = Number(value);
  const row = el('div', { class: 'settings-row' },
    el('span', { class: 'settings-row__label', text: label }));
  const holder = el('span', { class: 'settings-row__value' });
  if (Number.isFinite(count)) holder.append(badge(count > warnAbove ? 'warning' : 'success', count.toLocaleString()));
  else holder.textContent = formatValue(value);
  row.append(holder);
  return row;
}

/**
 * Generic field renderer: every key in a payload is shown, nested objects are
 * flattened one level at a time, and arrays show a count plus a few samples.
 * Nothing is hidden and nothing is invented.
 */
function fieldRows(key, value, { depth = 0 } = {}) {
  const rows = [];
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const entries = Object.entries(value);
    if (!entries.length) return [valueRow(humanize(key), 'none', { depth })];
    for (const [childKey, childValue] of entries) {
      if (childValue && typeof childValue === 'object') {
        rows.push(...fieldRows(childKey, childValue, { depth: depth + 1 }));
      } else {
        rows.push(valueRow(humanize(childKey), childValue, {
          depth: depth + 1,
          status: isStatusKey(childKey),
        }));
      }
    }
    return rows;
  }

  if (Array.isArray(value)) {
    rows.push(valueRow(humanize(key), value.length === 1 ? '1 item' : `${value.length} items`, { depth }));
    const primitives = value.filter((item) => item === null || typeof item !== 'object');
    for (const item of primitives.slice(0, 5)) rows.push(valueRow('', formatValue(item), { depth: depth + 1 }));
    if (primitives.length > 5) rows.push(valueRow('', `+${primitives.length - 5} more`, { depth: depth + 1 }));

    const objects = value.filter((item) => item && typeof item === 'object' && !Array.isArray(item));
    for (const item of objects.slice(0, 3)) {
      const summary = Object.entries(item)
        .filter(([, v]) => v === null || typeof v !== 'object')
        .slice(0, 4)
        .map(([k, v]) => `${humanize(k)} ${formatValue(v)}`)
        .join(' · ');
      rows.push(valueRow('', summary || formatValue(item), { depth: depth + 1 }));
    }
    if (objects.length > 3) rows.push(valueRow('', `+${objects.length - 3} more`, { depth: depth + 1 }));
    return rows;
  }

  rows.push(valueRow(humanize(key), value, {
    depth,
    status: isStatusKey(key) || typeof value === 'boolean',
  }));
  return rows;
}

function sumField(rows, key) {
  let total = 0;
  for (const row of rows) {
    const n = Number(row?.[key]);
    if (Number.isFinite(n)) total += n;
  }
  return total;
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let healthData = null;
  let healthController = null;
  const controllers = new Set();
  let refreshTimer = null;

  const root = el('div', { class: 'settings-view' });

  // ---- section helper ------------------------------------------------------
  function section(id, title, { hint = '', actions = null } = {}, ...children) {
    return el('section', { class: 'settings-section', 'aria-labelledby': id },
      el('header', { class: 'settings-section__header' },
        el('div', { class: 'settings-section__heading' },
          el('h2', { class: 'settings-section__title', id, text: title }),
          hint ? el('p', { class: 'settings-section__hint', text: hint }) : null),
        actions),
      ...children);
  }

  // ---- backend -------------------------------------------------------------
  const healthHost = el('div', { class: 'settings-section__body' });
  const statusHost = el('div', { class: 'settings-section__body' });
  const refreshButton = el('button', { class: 'btn btn--secondary', type: 'button' },
    iconSpan('refresh'), 'Refresh');
  refreshButton.addEventListener('click', () => void loadHealth({ manual: true }));

  // ---- usage metrics -------------------------------------------------------
  const metricsHost = el('div', { class: 'settings-section__body' });

  // ---- events durability ---------------------------------------------------
  const durabilityHost = el('div', { class: 'settings-section__body' });

  // ---- shell ---------------------------------------------------------------
  const shellHost = el('div', { class: 'settings-section__body' });

  // ---- appearance (read-only: the titlebar owns the control) ----------------
  const appearanceGroup = el('div', { class: 'settings-group' },
    el('div', { class: 'settings-row settings-row--stacked' },
      el('span', { class: 'settings-row__label', text: 'Theme' }),
      el('span', {
        class: 'settings-row__note',
        text: 'Light and dark follow the toggle in the titlebar. There is no separate control here.',
      })));

  // ---- about ---------------------------------------------------------------
  const aboutVersion = el('span', { class: 'settings-row__value', text: 'Unavailable' });
  const aboutGroup = el('div', { class: 'settings-group' },
    el('div', { class: 'settings-row' },
      el('span', { class: 'settings-row__label', text: 'Product' }),
      el('span', { class: 'settings-row__value', text: 'LEO Agent' })),
    el('div', { class: 'settings-row' },
      el('span', { class: 'settings-row__label', text: 'Version' }),
      aboutVersion),
    el('div', { class: 'settings-row settings-row--stacked' },
      el('span', { class: 'settings-row__label', text: 'About' }),
      el('span', {
        class: 'settings-row__note',
        text: 'LEO Agent is a local-first agent platform. It runs on this machine and talks only to its local service.',
      })));

  root.append(
    section('settings-backend', 'Backend',
      { hint: 'Health and status reported by the local LEO service.', actions: refreshButton },
      healthHost, statusHost),
    section('settings-metrics', 'Usage metrics',
      { hint: `Newest samples per stream (limit ${METRICS_LIMIT}).` },
      metricsHost),
    section('settings-durability', 'Events durability',
      { hint: 'Outbox, delivery and subscription counters from the event store.' },
      durabilityHost),
    section('settings-shell', 'Shell',
      { hint: 'Desktop bridge details. The API token itself is never exposed.' },
      shellHost),
    section('settings-appearance', 'Appearance', {}, appearanceGroup),
    section('settings-about', 'About', {}, aboutGroup),
  );

  container.replaceChildren(root);

  // ---- shared states -------------------------------------------------------
  function showSkeleton(host, count = 4) {
    host.setAttribute('aria-busy', 'true');
    const group = el('div', { class: 'settings-group' });
    for (let i = 0; i < count; i += 1) {
      group.append(el('div', { class: 'settings-row' },
        el('span', { class: 'skeleton skeleton--text settings-skeleton__label' }),
        el('span', { class: 'skeleton skeleton--text settings-skeleton__value' })));
    }
    host.replaceChildren(group);
  }

  function showError(host, title, message, onRetry) {
    host.setAttribute('aria-busy', 'false');
    const box = el('div', { class: 'empty settings-error', role: 'alert' },
      el('div', { class: 'empty__icon' }, iconSpan('alert')),
      el('span', { class: 'empty__title', text: title }),
      el('span', { class: 'empty__hint', text: message }));
    const retry = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
    retry.addEventListener('click', onRetry);
    box.append(retry);
    host.replaceChildren(box);
  }

  // ---- backend health + status --------------------------------------------
  function renderHealth(payload) {
    healthHost.setAttribute('aria-busy', 'false');
    const rows = [];
    for (const [key, value] of Object.entries(payload || {})) rows.push(...fieldRows(key, value));
    if (!rows.length) {
      healthHost.replaceChildren(el('p', { class: 'settings-note', text: 'The service returned no health fields.' }));
      return;
    }
    healthHost.replaceChildren(el('div', { class: 'settings-group' }, ...rows));
  }

  function renderStatus(payload) {
    statusHost.setAttribute('aria-busy', 'false');
    const group = el('div', { class: 'settings-group' });

    const pending = Array.isArray(payload?.pending_approvals)
      ? payload.pending_approvals.length
      : Number(payload?.pending_approvals);
    group.append(countRow('Pending approvals', Number.isFinite(pending) ? pending : 0));

    const channels = Array.isArray(payload?.channel_verification) ? payload.channel_verification : [];
    group.append(countRow('Degraded channels', channels.length));
    for (const item of channels.slice(0, 8)) {
      const name = String(item?.channel ?? item?.name ?? 'channel');
      group.append(valueRow(name, String(item?.status ?? 'degraded'), { depth: 1, status: true }));
    }

    const events = Array.isArray(payload?.recent_events) ? payload.recent_events : [];
    group.append(countRow('Recent events', events.length));
    for (const event of events.slice(0, 3)) {
      group.append(valueRow(String(event?.topic ?? 'event'), relativeTime(event?.created_at), { depth: 1 }));
    }

    const reported = payload?.health?.status;
    if (typeof reported === 'string' && reported) {
      group.append(valueRow('Reported health', reported, { status: true }));
    }
    statusHost.replaceChildren(group);
  }

  function updateAbout() {
    aboutVersion.textContent = healthData?.version ? String(healthData.version) : 'Unavailable';
  }

  async function loadHealth({ manual = false } = {}) {
    healthController?.abort();
    const controller = new AbortController();
    healthController = controller;
    controllers.add(controller);

    if (manual) {
      refreshButton.disabled = true;
      refreshButton.classList.add('is-loading');
    }
    if (!healthData) {
      showSkeleton(healthHost);
      showSkeleton(statusHost, 2);
    }

    try {
      const [health, status] = await Promise.all([
        get('/health', { signal: controller.signal }),
        get('/status', { signal: controller.signal }),
      ]);
      if (disposed || controller.signal.aborted) return;
      healthData = health;
      renderHealth(health);
      renderStatus(status);
      updateAbout();
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted || disposed) return;
      const offline = !err?.status;
      const title = offline ? 'Backend offline' : 'Health check failed';
      const message = err?.message || 'The LEO service did not answer.';
      showError(healthHost, title, message, () => void loadHealth({ manual: true }));
      showError(statusHost, title, message, () => void loadHealth({ manual: true }));
    } finally {
      controllers.delete(controller);
      if (manual) {
        refreshButton.disabled = false;
        refreshButton.classList.remove('is-loading');
      }
    }
  }

  // ---- usage metrics -------------------------------------------------------
  function tile(label, value) {
    return el('div', { class: 'settings-tile' },
      el('span', { class: 'settings-tile__value', text: formatValue(value) }),
      el('span', { class: 'settings-tile__label', text: label }));
  }

  function recentItem(name, meta) {
    return el('div', { class: 'settings-recent__item' },
      el('span', { class: 'settings-recent__name', text: name }),
      el('span', { class: 'settings-recent__meta', text: meta }));
  }

  function block(title, ...children) {
    return el('div', { class: 'settings-block' },
      el('h3', { class: 'settings-block__title', text: title }),
      el('div', { class: 'settings-group' }, ...children));
  }

  function renderMetrics(payload) {
    const metrics = Array.isArray(payload?.metrics) ? payload.metrics : [];
    const usage = Array.isArray(payload?.model_usage) ? payload.model_usage : [];
    const tools = Array.isArray(payload?.tool_calls) ? payload.tool_calls : [];

    if (!metrics.length && !usage.length && !tools.length) {
      metricsHost.replaceChildren(el('div', { class: 'empty' },
        el('div', { class: 'empty__icon' }, iconSpan('info')),
        el('span', { class: 'empty__title', text: 'No usage recorded yet' }),
        el('span', { class: 'empty__hint', text: 'Metrics appear after the first model request or tool call.' })));
      return;
    }

    const failedTools = tools.filter((row) => row?.success === 0 || row?.success === false).length;
    const tiles = el('div', { class: 'settings-tiles' },
      tile('Metric samples', metrics.length),
      tile('Tool calls', tools.length),
      tile('Model calls', usage.length),
      tile('Input tokens', sumField(usage, 'input_tokens')),
      tile('Output tokens', sumField(usage, 'output_tokens')),
      tile('Failed tools', failedTools));

    const blocks = [];
    if (tools.length) {
      blocks.push(block('Recent tool calls', ...tools.slice(0, 5).map((row) => {
        const failed = row?.success === 0 || row?.success === false;
        const meta = [row?.decision, failed ? 'failed' : null, relativeTime(row?.created_at)]
          .filter(Boolean).join(' · ');
        return recentItem(String(row?.tool ?? 'tool'), meta);
      })));
    }
    if (metrics.length) {
      blocks.push(block('Recent metrics', ...metrics.slice(0, 5).map((row) => recentItem(
        String(row?.name ?? 'metric'),
        `${formatValue(row?.value)} · ${relativeTime(row?.ts)}`,
      ))));
    }
    if (usage.length) {
      blocks.push(block('Recent model usage', ...usage.slice(0, 5).map((row) => {
        const name = [row?.provider, row?.model].filter(Boolean).join(' · ') || 'model';
        const tokens = Number(row?.input_tokens || 0) + Number(row?.output_tokens || 0);
        return recentItem(name, `${formatCount(tokens)} tokens · ${relativeTime(row?.ts)}`);
      })));
    }

    metricsHost.replaceChildren(tiles, ...blocks);
  }

  async function loadMetrics() {
    const controller = new AbortController();
    controllers.add(controller);
    showSkeleton(metricsHost, 3);
    try {
      const payload = await get(`/metrics?limit=${METRICS_LIMIT}`, { signal: controller.signal });
      if (disposed || controller.signal.aborted) return;
      renderMetrics(payload);
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted || disposed) return;
      showError(metricsHost, 'Metrics unavailable', err?.message || 'The service did not return metrics.',
        () => void loadMetrics());
    } finally {
      controllers.delete(controller);
    }
  }

  // ---- events durability ---------------------------------------------------
  function renderDurability(payload) {
    const tiles = el('div', { class: 'settings-tiles' });
    let errors = null;
    for (const [key, value] of Object.entries(payload || {})) {
      if (typeof value === 'number') tiles.append(tile(humanize(key), value));
      else if (key === 'stats_error') errors = String(value);
    }

    const parts = [];
    if (tiles.childElementCount) parts.push(tiles);
    else parts.push(el('p', { class: 'settings-note', text: 'The event store returned no counters.' }));
    if (errors) parts.push(el('p', { class: 'settings-note settings-note--danger', text: `Event store stats unavailable: ${errors}` }));
    durabilityHost.replaceChildren(...parts);
  }

  async function loadDurability() {
    const controller = new AbortController();
    controllers.add(controller);
    showSkeleton(durabilityHost, 3);
    try {
      const payload = await get('/events/durability', { signal: controller.signal });
      if (disposed || controller.signal.aborted) return;
      renderDurability(payload);
    } catch (err) {
      if (isAbortError(err) || controller.signal.aborted || disposed) return;
      showError(durabilityHost, 'Durability stats unavailable',
        err?.message || 'The event store did not answer.', () => void loadDurability());
    } finally {
      controllers.delete(controller);
    }
  }

  // ---- shell bridge --------------------------------------------------------
  function shellResult(result) {
    const group = el('div', { class: 'settings-group' });
    const mode = typeof result?.mode === 'string' ? result.mode : (result?.ok ? 'online' : 'offline');
    group.append(valueRow('Mode', mode, { status: true }));
    if (result?.version) group.append(valueRow('Version', result.version));
    if (result?.status) group.append(valueRow('Reported status', result.status, { status: true }));
    if (result?.httpStatus !== null && result?.httpStatus !== undefined) {
      group.append(valueRow('HTTP status', result.httpStatus));
    }
    if (result?.reason) group.append(valueRow('Detail', result.reason));
    if (result?.checkedAt) group.append(valueRow('Checked', relativeTime(result.checkedAt)));
    return group;
  }

  function tokenRow(configured) {
    return el('div', { class: 'settings-row' },
      el('span', { class: 'settings-row__label', text: 'API token' }),
      el('span', { class: 'settings-row__value' },
        badge(configured ? 'success' : 'neutral', configured ? 'Configured' : 'Not configured')));
  }

  function mountShell() {
    const bridge = globalThis.leo;
    if (!bridge || typeof bridge.invoke !== 'function') {
      shellHost.replaceChildren(el('p', {
        class: 'settings-note',
        text: 'Shell controls require the LEO desktop app. In a browser the backend sections above still work.',
      }));
      return;
    }

    const platformGroup = el('div', { class: 'settings-group' },
      valueRow('Platform', String(bridge.platform || 'unknown')));
    const apiHost = el('div', { class: 'settings-section__body' });
    const healthOut = el('div', { class: 'settings-section__body' });
    const reloadOut = el('div', { class: 'settings-section__body' });

    const checkButton = el('button', { class: 'btn btn--secondary', type: 'button' },
      iconSpan('check'), 'Check health');
    const reloadButton = el('button', { class: 'btn btn--secondary', type: 'button' },
      iconSpan('refresh'), 'Reload backend');
    const actions = el('div', { class: 'settings-actions' }, checkButton, reloadButton);

    checkButton.addEventListener('click', async () => {
      healthOut.replaceChildren();
      checkButton.disabled = true;
      checkButton.classList.add('is-loading');
      try {
        const result = await bridge.invoke('leo:health');
        if (!disposed) healthOut.replaceChildren(shellResult(result));
      } catch (err) {
        if (!disposed) healthOut.replaceChildren(el('p', {
          class: 'settings-note settings-note--danger',
          text: err?.message || 'The shell health check failed.',
        }));
      } finally {
        checkButton.disabled = false;
        checkButton.classList.remove('is-loading');
      }
    });

    reloadButton.addEventListener('click', async () => {
      const confirmed = globalThis.confirm?.('Restart the local LEO backend? Open work will be interrupted.');
      if (!confirmed) return;
      reloadOut.replaceChildren();
      reloadButton.disabled = true;
      reloadButton.classList.add('is-loading');
      try {
        const result = await bridge.invoke('leo:reload');
        if (!disposed) reloadOut.replaceChildren(shellResult(result));
      } catch (err) {
        if (!disposed) reloadOut.replaceChildren(el('p', {
          class: 'settings-note settings-note--danger',
          text: err?.message || 'The backend could not be reloaded.',
        }));
      } finally {
        reloadButton.disabled = false;
        reloadButton.classList.remove('is-loading');
      }
    });

    shellHost.replaceChildren(platformGroup, apiHost, actions, healthOut, reloadOut);

    void (async () => {
      showSkeleton(apiHost, 4);
      try {
        const info = await bridge.invoke('leo:api-status');
        if (disposed) return;
        apiHost.replaceChildren(el('div', { class: 'settings-group' },
          valueRow('API origin', String(info?.apiOrigin ?? 'unknown')),
          valueRow('API port', info?.apiPort ?? 'unknown'),
          tokenRow(Boolean(info?.tokenConfigured)),
          valueRow('Shell version', String(info?.shellVersion ?? 'unknown')),
          valueRow('External backend', Boolean(info?.external))));
      } catch (err) {
        if (disposed) return;
        apiHost.replaceChildren(el('p', {
          class: 'settings-note settings-note--danger',
          text: err?.message || 'Shell status is unavailable.',
        }));
      }
    })();
  }

  // ---- boot ----------------------------------------------------------------
  void loadHealth();
  void loadMetrics();
  void loadDurability();
  mountShell();

  // Health is polled while the view is mounted; the interval dies with it.
  refreshTimer = setInterval(() => {
    if (!disposed) void loadHealth();
  }, REFRESH_MS);

  return () => {
    disposed = true;
    healthController?.abort();
    for (const controller of controllers) controller.abort();
    controllers.clear();
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = null;
  };
}
