/* Integrations view: connected channels and the catalog of channels that can
 * be enabled, with truthful per-channel state.
 *
 * Data flow:
 *   - GET  /integrations                 configured channel rows
 *   - GET  /integrations/catalog         channels available to enable
 *   - GET  /integrations/catalog/{name}  one channel's credential fields
 *   - POST /integrations/{name}/enable   { values, allowlist, mode? }
 *   - POST /integrations/{name}/disable
 *   - POST /integrations/{name}/verify   offline configuration check only
 *
 * Credential VALUES are typed by the operator and sent once; they are never
 * echoed back, logged or stored in this view. "Verify" is an offline config
 * check: a degraded result is shown as degraded, never as fully verified.
 * Server-derived text is always inserted with textContent.
 */

import { get, post, ApiError } from '../lib/api.js';
import { relativeTime } from '../lib/format.js';
import { icon } from '../icons.js';

const CSS_HREF = new URL('./integrations.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="integrations"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'integrations';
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
  const span = el('span', { class: 'icon', 'aria-hidden': 'true' });
  try { span.appendChild(icon(name)); } catch { /* unknown icon: empty span */ }
  return span;
}

const TONE_BADGE = {
  success: 'badge--success',
  warning: 'badge--warning',
  danger: 'badge--danger',
  info: 'badge--info',
  neutral: 'badge--neutral',
};

/** Map a stored integration row's real status to a truthful label.
 *
 * The table has no `enabled` column: status is `configured`, `blocked` or
 * `error`. Only `configured` may read as enabled, and a verification field
 * that reports a problem downgrades it - a channel with no credentials must
 * never look enabled.
 */
function stateOf(row) {
  const status = String(row.status || row.state || '').toLowerCase();
  const verification = String(row.verification || '').toLowerCase();
  if (row.enabled === 0 || row.enabled === false) return { label: 'Disabled', tone: 'neutral' };
  if (status === 'blocked') return { label: 'Not configured', tone: 'warning' };
  if (status === 'error' || status.includes('fail')) return { label: 'Error', tone: 'danger' };
  if (
    status.includes('degrad') || verification.includes('degrad') || verification.includes('error')
    // A protocol/capability mismatch is a real problem, never neutral.
    || status.includes('mismatch') || verification.includes('mismatch')
  ) {
    return { label: 'Degraded', tone: 'warning' };
  }
  if (status === 'configured') return { label: 'Enabled', tone: 'success' };
  return { label: status ? status[0].toUpperCase() + status.slice(1) : 'Unknown', tone: 'neutral' };
}

function detailText(detail) {
  if (!detail) return '';
  if (typeof detail === 'string') return detail;
  if (typeof detail === 'object' && typeof detail.message === 'string') {
    const errors = detail.errors && typeof detail.errors === 'object'
      ? Object.entries(detail.errors).map(([k, v]) => `${k}: ${v}`).join('; ')
      : '';
    return [detail.message, errors].filter(Boolean).join(' - ');
  }
  return '';
}

function formatValue(value) {
  if (value === null || value === undefined || value === '') return '--';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

export async function mount(container) {
  ensureStyles();
  container.replaceChildren();

  const root = el('div', { class: 'integrations' });
  const tabs = el('div', { class: 'segmented integrations__tabs', role: 'tablist', 'aria-label': 'Filter channels' });
  const configuredList = el('section', { class: 'integrations__section', 'aria-label': 'Configured channels' });
  const catalogList = el('section', { class: 'integrations__section', 'aria-label': 'Available channels' });
  const notice = el('div', { class: 'integrations__notice', role: 'status', 'aria-live': 'polite' });
  root.append(tabs, notice, configuredList, catalogList);
  container.append(root);

  const state = { filter: 'all', configured: [], catalog: [], loading: true, error: null };
  let disposed = false;
  // The dismiss function of the open enable sheet, if any (closed on teardown).
  let openSheetDismiss = null;

  function say(message, tone = 'info') {
    notice.textContent = message;
    notice.className = `integrations__notice integrations__notice--${tone}`;
  }

  function renderTabs() {
    tabs.replaceChildren();
    for (const [value, label] of [['all', 'All'], ['enabled', 'Enabled'], ['available', 'Available']]) {
      const button = el('button', {
        class: `segmented__item${state.filter === value ? ' is-selected' : ''}`,
        type: 'button',
        role: 'tab',
        'aria-selected': state.filter === value ? 'true' : 'false',
        text: label,
      });
      button.addEventListener('click', () => { state.filter = value; render(); });
      tabs.append(button);
    }
  }

  function skeleton(count = 3) {
    const box = el('div', { class: 'integrations__grid' });
    for (let i = 0; i < count; i += 1) box.append(el('div', { class: 'skeleton integrations__skeleton' }));
    return box;
  }

  function render() {
    if (disposed) return;
    renderTabs();
    configuredList.replaceChildren();
    catalogList.replaceChildren();

    if (state.error) {
      configuredList.append(el('div', { class: 'empty' },
        el('div', { class: 'empty__icon' }, iconSpan('warning')),
        el('span', { class: 'empty__title', text: 'Could not load integrations' }),
        el('span', { class: 'empty__hint', text: state.error }),
        el('button', { class: 'btn btn--secondary', type: 'button', onclick: () => void load() }, 'Retry')));
      return;
    }
    if (state.loading) {
      configuredList.append(el('h2', { class: 'integrations__heading', text: 'Connected' }), skeleton());
      catalogList.append(el('h2', { class: 'integrations__heading', text: 'Available' }), skeleton(2));
      return;
    }

    if (state.filter !== 'available') {
      configuredList.append(el('h2', { class: 'integrations__heading', text: `Connected (${state.configured.length})` }));
      if (!state.configured.length) {
        configuredList.append(el('div', { class: 'empty' },
          el('div', { class: 'empty__icon' }, iconSpan('integrations')),
          el('span', { class: 'empty__title', text: 'No integrations yet' }),
          el('span', { class: 'empty__hint', text: 'Enable a channel from the list below to connect LEO to a messaging surface.' })));
      } else {
        const grid = el('div', { class: 'integrations__grid' });
        for (const row of state.configured) grid.append(configuredCard(row));
        configuredList.append(grid);
      }
    }

    if (state.filter !== 'enabled') {
      catalogList.append(el('h2', { class: 'integrations__heading', text: 'Available' }));
      if (!state.catalog.length) {
        catalogList.append(el('p', { class: 'integrations__muted', text: 'The catalog is empty or unavailable.' }));
      } else {
        const grid = el('div', { class: 'integrations__grid' });
        for (const channel of state.catalog) grid.append(catalogCard(channel));
        catalogList.append(grid);
      }
    }
  }

  function configuredCard(row) {
    const name = String(row.name || row.channel || 'channel');
    const stateInfo = stateOf(row);
    const meta = el('dl', { class: 'integrations__meta' });
    for (const [key, value] of Object.entries(row)) {
      if (['name', 'channel', 'enabled', 'status', 'state'].includes(key)) continue;
      if (value === null || value === undefined || value === '') continue;
      meta.append(el('dt', { text: key.replace(/_/g, ' ') }), el('dd', { text: formatValue(value) }));
    }
    if (row.updated_at) meta.append(el('dt', { text: 'updated' }), el('dd', { text: relativeTime(row.updated_at) }));

    const resultLine = el('p', { class: 'integrations__result', role: 'status' });
    const verify = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Verify');
    const disable = el('button', { class: 'btn btn--plain', type: 'button' }, 'Disable');

    verify.addEventListener('click', async () => {
      verify.disabled = true;
      resultLine.textContent = 'Checking configuration…';
      try {
        const result = await post(`/integrations/${encodeURIComponent(name)}/verify`);
        // Truthful state: `ready` true is a pass; a channel with missing
        // credentials or degraded verification stays degraded.
        const ok = result?.ready === true && result?.verification?.status !== 'degraded';
        const pieces = [];
        if (result?.ready === true) pieces.push('configuration ready');
        else if (result?.ready === false) pieces.push('configuration incomplete');
        const missing = Array.isArray(result?.missing) ? result.missing : [];
        if (missing.length) pieces.push(`missing: ${missing.map(String).join(', ')}`);
        const verification = result?.verification;
        if (verification?.status) pieces.push(`verification ${verification.status}`);
        resultLine.textContent = pieces.join(' · ') || 'No verification details returned.';
        resultLine.dataset.tone = ok ? 'success' : 'warning';
      } catch (err) {
        resultLine.textContent = detailText(err?.detail) || err?.message || 'Verification failed.';
        resultLine.dataset.tone = 'danger';
      } finally {
        verify.disabled = false;
      }
    });

    disable.addEventListener('click', async () => {
      if (!window.confirm(`Disable ${name}? LEO will stop receiving messages from it.`)) return;
      disable.disabled = true;
      try {
        await post(`/integrations/${encodeURIComponent(name)}/disable`);
        say(`${name} disabled.`, 'success');
        await load();
      } catch (err) {
        say(detailText(err?.detail) || err?.message || `Could not disable ${name}.`, 'danger');
        disable.disabled = false;
      }
    });

    return el('article', { class: 'card integrations__card', 'data-channel': name },
      el('header', { class: 'integrations__card-head' },
        el('h3', { class: 'integrations__name', text: name }),
        el('span', { class: `badge ${TONE_BADGE[stateInfo.tone] || 'badge--neutral'}` }, stateInfo.label)),
      meta,
      el('div', { class: 'integrations__actions' }, verify, disable),
      resultLine);
  }

  function catalogCard(channel) {
    const name = String(channel.name || channel.channel || channel.id || 'channel');
    const description = channel.description || channel.summary || '';
    const resultLine = el('p', { class: 'integrations__result', role: 'status' });
    const enable = el('button', { class: 'btn btn--primary', type: 'button' }, 'Enable');
    enable.addEventListener('click', () => openEnableSheet(name, resultLine));
    return el('article', { class: 'card integrations__card' },
      el('header', { class: 'integrations__card-head' },
        el('h3', { class: 'integrations__name', text: name }),
        el('span', { class: 'badge badge--info' }, 'Available')),
      description ? el('p', { class: 'integrations__desc', text: String(description) }) : null,
      el('div', { class: 'integrations__actions' }, enable),
      resultLine);
  }

  /** Credential entry sheet. Values go to the server once and are not kept. */
  async function openEnableSheet(name, resultLine) {
    let details = null;
    try {
      details = await get(`/integrations/catalog/${encodeURIComponent(name)}`);
    } catch (err) {
      resultLine.textContent = detailText(err?.detail) || err?.message || 'Could not load channel details.';
      resultLine.dataset.tone = 'danger';
      return;
    }
    // The view may have been torn down while the catalog was loading: opening
    // a sheet now would attach it (and its keydown listener) to a dead view.
    if (disposed) return;
    const fields = Array.isArray(details?.credential_fields) ? details.credential_fields
      : Array.isArray(details?.fields) ? details.fields : [];
    const inputs = new Map();
    const form = el('div', { class: 'integrations__form' });
    for (const field of fields) {
      const key = String(field.name || field.key || '');
      if (!key) continue;
      const label = String(field.label || key.replace(/_/g, ' '));
      const kind = String(field.kind || '').toLowerCase();
      const options = Array.isArray(field.options) ? field.options.map(String) : [];
      const placeholder = String(field.placeholder || '') || (field.required ? 'Required' : 'Optional');
      let input;
      // Render the field's declared kind: a choice needs a real select, a
      // number a numeric input, a textarea a multi-line box, and a secret a
      // masked one. Free text for everything would submit invalid values.
      if (kind === 'choice' && options.length) {
        input = el('select', { class: 'field', name: key, 'aria-label': label },
          el('option', { value: '', text: field.required ? 'Choose…' : 'Default (unset)' }),
          ...options.map((option) => el('option', {
            value: option,
            text: option,
            selected: String(field.default ?? '') === option,
          })));
      } else if (kind === 'textarea') {
        input = el('textarea', { class: 'field', name: key, rows: '3', placeholder, 'aria-label': label });
      } else {
        input = el('input', {
          class: 'field',
          name: key,
          type: kind === 'number' ? 'number'
            : kind === 'secret' || /secret|token|key|password/i.test(key) ? 'password' : 'text',
          autocomplete: 'off',
          placeholder,
          'aria-label': label,
        });
      }
      if (field.default !== undefined && field.default !== null && field.default !== ''
        && kind !== 'choice' && !(kind === 'secret' || /secret|token|key|password/i.test(key))) {
        input.value = String(field.default); // prefill a non-secret default only
      }
      if (kind === 'number') input.inputMode = 'numeric';
      inputs.set(key, input);
      form.append(el('label', { class: 'integrations__label' }, el('span', { text: label }), input));
      const hint = field.hint || field.help || field.description;
      if (hint) form.append(el('p', { class: 'integrations__help', text: String(hint) }));
    }
    const allowlist = el('input', { class: 'field', type: 'text', placeholder: 'Optional: comma-separated senders allowed to reach LEO', 'aria-label': 'Allowlist' });
    form.append(el('label', { class: 'integrations__label' }, el('span', { text: 'Allowlist' }), allowlist));

    const errorLine = el('p', { class: 'integrations__result', role: 'alert' });
    const submit = el('button', { class: 'btn btn--primary', type: 'button' }, 'Enable channel');
    const close = el('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close' }, iconSpan('close'));
    const sheet = el('div', { class: 'sheet pop integrations__sheet', role: 'dialog', 'aria-modal': 'true', 'aria-label': `Enable ${name}` },
      el('header', { class: 'integrations__sheet-head' },
        el('h2', { class: 'integrations__name', text: `Enable ${name}` }), close),
      fields.length ? form : el('p', { class: 'integrations__muted', text: 'This channel needs no credentials in the catalog. Enable it directly.' }),
      errorLine,
      el('footer', { class: 'integrations__sheet-foot' }, submit));
    const scrim = el('div', { class: 'sheet-scrim' });
    // Remember what had focus so dismissing the modal restores it.
    const restoreFocus = document.activeElement;
    const dismiss = () => {
      sheet.remove();
      scrim.remove();
      document.removeEventListener('keydown', onKey);
      openSheetDismiss = null;
      if (restoreFocus instanceof HTMLElement && restoreFocus.isConnected) restoreFocus.focus();
    };
    // Escape closes; Tab is trapped inside the modal so focus never escapes
    // to the page behind the scrim.
    const onKey = (event) => {
      if (event.key === 'Escape') {
        dismiss();
        return;
      }
      if (event.key !== 'Tab') return;
      const focusable = sheet.querySelectorAll(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    close.addEventListener('click', dismiss);
    scrim.addEventListener('click', dismiss);
    document.addEventListener('keydown', onKey);
    // The view teardown closes the sheet: navigating away must not leave a
    // modal (and its keydown listener) attached to the body.
    openSheetDismiss = dismiss;

    submit.addEventListener('click', async () => {
      const values = {};
      for (const [key, input] of inputs) if (input.value.trim()) values[key] = input.value.trim();
      const allow = allowlist.value.split(',').map((s) => s.trim()).filter(Boolean);
      submit.disabled = true;
      errorLine.textContent = 'Enabling…';
      try {
        await post(`/integrations/${encodeURIComponent(name)}/enable`, { values, allowlist: allow });
        dismiss();
        say(`${name} enabled.`, 'success');
        await load();
      } catch (err) {
        const tone = err instanceof ApiError && err.status === 400 ? 'warning' : 'danger';
        errorLine.textContent = detailText(err?.detail) || err?.message || 'Could not enable the channel.';
        errorLine.dataset.tone = tone;
        submit.disabled = false;
      }
    });

    document.body.append(scrim, sheet);
    (inputs.values().next().value || submit).focus();
  }

  async function load() {
    state.loading = true;
    state.error = null;
    render();
    try {
      const [configured, catalog] = await Promise.all([
        get('/integrations'),
        get('/integrations/catalog').catch(() => ({ channels: [] })),
      ]);
      if (disposed) return;
      state.configured = Array.isArray(configured?.integrations) ? configured.integrations : [];
      state.catalog = Array.isArray(catalog?.channels) ? catalog.channels : [];
      state.loading = false;
    } catch (err) {
      if (disposed) return;
      state.loading = false;
      state.error = detailText(err?.detail) || err?.message || 'The LEO service did not respond.';
    }
    render();
  }

  await load();

  return () => {
    disposed = true;
    if (openSheetDismiss) openSheetDismiss(); // close any open enable sheet
    container.replaceChildren();
  };
}
