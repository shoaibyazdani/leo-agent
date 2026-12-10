/* Agents view: the agent roster, live activity, delegation and per-agent detail.
 *
 * Data flow:
 *   GET  /agents                 -> { agents: [AgentSpec] }
 *   GET  /agent-activity         -> { agents: [activity rows], total, roles, ... }
 *   GET  /agent-activity/summary -> { recent, completed, idle, total, ... }
 *   POST /agents/delegate        -> { success, task_id, error }  (DelegateRequest)
 *
 * Activity and its summary refresh every 10 s; the roster refreshes on demand.
 * Every timer, in-flight request and open sheet is cleared in the teardown.
 * Server-derived text is always inserted with textContent, never as HTML.
 */

import { get, post, isAbortError } from '../lib/api.js';
import { formatCount, relativeTime, statusTone, truncate } from '../lib/format.js';
import { icon } from '../icons.js';

const REFRESH_MS = 10_000;
const ACTIVITY_LIMIT = 25;

/** Per-mount CSS, injected once (a second mount reuses the same link). */
const CSS_HREF = new URL('./agents.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="agents"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'agents';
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
  const span = el('span', { class: 'ag-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

/** "tool_permissions" -> "Tool permissions". */
function humanize(key) {
  const words = String(key).replace(/[_-]+/g, ' ').trim();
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

/**
 * One labelled value. Objects recurse into nested key/value lists so a payload
 * is always readable fields, never a raw JSON blob.
 */
function renderValue(value) {
  if (value === null || value === undefined || value === '') {
    return el('span', { class: 'ag-kv__empty', text: 'None' });
  }
  if (typeof value === 'boolean') {
    return el('span', { class: `ag-chip${value ? ' ag-chip--ok' : ''}`, text: value ? 'true' : 'false' });
  }
  if (typeof value === 'number') return el('span', { class: 'ag-kv__num', text: String(value) });
  if (typeof value === 'string') {
    // Multi-line strings stay text, but keep their line breaks visible.
    return /\n/.test(value)
      ? el('span', { class: 'ag-kv__text ag-kv__text--block', text: value })
      : el('span', { class: 'ag-kv__text', text: value });
  }
  if (Array.isArray(value)) {
    if (!value.length) return el('span', { class: 'ag-kv__empty', text: 'None' });
    const allScalar = value.every(
      (item) => item === null || ['string', 'number', 'boolean'].includes(typeof item),
    );
    if (allScalar) {
      return el('span', { class: 'ag-kv__chips' },
        ...value.map((item) => el('span', { class: 'ag-chip', text: String(item) })));
    }
    return el('ol', { class: 'ag-kv__list' }, ...value.map((item) => el('li', {}, renderValue(item))));
  }
  if (typeof value === 'object') {
    if (!Object.keys(value).length) return el('span', { class: 'ag-kv__empty', text: 'None' });
    return keyValueList(value, 'ag-kv ag-kv--nested');
  }
  return el('span', { class: 'ag-kv__text', text: String(value) });
}

/** A definition list of every entry in `record`. */
function keyValueList(record, className = 'ag-kv') {
  const dl = el('dl', { class: className });
  for (const [key, value] of Object.entries(record)) {
    dl.append(
      el('dt', { class: 'ag-kv__key', text: humanize(key) }),
      el('dd', { class: 'ag-kv__value' }, renderValue(value)),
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
  const box = el('div', { class: 'empty ag-error', role: 'alert' },
    el('div', { class: 'empty__icon' }, iconSpan('alert')),
    el('span', { class: 'empty__title', text: title }),
    el('span', {
      class: 'empty__hint',
      text: err?.message || 'The LEO service did not answer.',
    }));
  const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
  button.addEventListener('click', retry);
  box.append(button);
  return box;
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let refreshTimer = null;
  let agentsController = null;
  let activityController = null;
  let sheetTeardown = null;
  let agents = [];
  let selectedId = null;

  const root = el('div', { class: 'agents-view' });

  // ---- toolbar -------------------------------------------------------------
  const refreshButton = el(
    'button',
    { class: 'icon-btn', type: 'button', 'aria-label': 'Refresh agents and activity' },
    iconSpan('refresh'),
  );
  const delegateButton = el(
    'button',
    { class: 'btn btn--primary', type: 'button' },
    iconSpan('send'),
    'Delegate',
  );
  const toolbar = el('div', { class: 'ag-toolbar' },
    el('h2', { class: 'ag-toolbar__title', text: 'Agents' }),
    refreshButton,
    delegateButton);

  // ---- activity panel ------------------------------------------------------
  const summaryEl = el('div', { class: 'ag-summary' });
  const activityEl = el('div', { class: 'ag-activity-host', 'aria-busy': 'false' });
  const activityPanel = el('section', { class: 'ag-panel', 'aria-labelledby': 'ag-activity-title' },
    el('div', { class: 'ag-panel__head' },
      el('h3', { class: 'ag-panel__title', id: 'ag-activity-title', text: 'Activity' }),
      el('span', { class: 'ag-panel__hint', text: 'refreshes every 10s' })),
    summaryEl,
    activityEl);

  // ---- roster + detail -----------------------------------------------------
  const gridEl = el('div', { class: 'ag-grid', 'aria-busy': 'false' });
  const detailEl = el('aside', { class: 'ag-detail', 'aria-label': 'Agent details', hidden: true });
  const body = el('div', { class: 'ag-body' },
    el('section', { class: 'ag-roster', 'aria-labelledby': 'ag-roster-title' },
      el('h3', { class: 'ag-panel__title', id: 'ag-roster-title', text: 'Roster' }),
      gridEl),
    detailEl);

  root.append(toolbar, activityPanel, body);
  container.replaceChildren(root);

  // ---- activity rendering --------------------------------------------------
  function stat(label, value) {
    return el('div', { class: 'ag-stat' },
      el('span', { class: 'ag-stat__value', text: formatCount(value) }),
      el('span', { class: 'ag-stat__label', text: label }));
  }

  function renderSummary(summary) {
    if (!summary || typeof summary !== 'object') {
      summaryEl.replaceChildren();
      return;
    }
    summaryEl.replaceChildren(
      stat('Recent', summary.recent),
      stat('Completed', summary.completed),
      stat('Idle', summary.idle),
      stat('Tracked', summary.total),
      stat('Findings', summary.total_findings),
      stat('Fixes', summary.total_fixes),
    );
  }

  function activityRow(record) {
    const status = String(record?.status || 'idle');
    // 'recent' means activity inside the recent window: pulse it like running.
    const tone = status === 'recent' ? 'warning' : statusTone(status);
    const dotClass = [
      'status-dot',
      tone !== 'neutral' ? `status-dot--${tone}` : '',
      status === 'recent' ? 'is-running' : '',
    ].filter(Boolean).join(' ');

    const meta = el('span', { class: 'ag-activity__meta' });
    if (record?.role) meta.append(el('span', { class: 'ag-activity__role', text: record.role }));
    meta.append(el('span', { class: dotClass, text: status }));
    if (record?.last_activity_at) {
      meta.append(el('time', {
        class: 'ag-activity__time',
        datetime: String(record.last_activity_at),
        text: relativeTime(record.last_activity_at),
      }));
    }
    const findings = Array.isArray(record?.findings) ? record.findings.length : 0;
    const fixes = Array.isArray(record?.fixes) ? record.fixes.length : 0;
    if (findings) meta.append(el('span', { class: 'ag-activity__stat', text: `${findings} finding${findings === 1 ? '' : 's'}` }));
    if (fixes) meta.append(el('span', { class: 'ag-activity__stat', text: `${fixes} fix${fixes === 1 ? '' : 'es'}` }));

    const row = el('li', { class: 'ag-activity__row' }, meta);
    if (record?.prompt_excerpt) {
      row.append(el('p', { class: 'ag-activity__excerpt', text: truncate(record.prompt_excerpt, 160) }));
    }
    if (record?.blocker) {
      row.append(el('p', { class: 'ag-activity__blocker', text: `Blocked: ${record.blocker}` }));
    }
    return row;
  }

  function showActivitySkeleton() {
    activityEl.setAttribute('aria-busy', 'true');
    activityEl.replaceChildren(...[0, 1, 2].map(() =>
      el('div', { class: 'ag-activity__skeleton' },
        el('div', { class: 'skeleton skeleton--text ag-skeleton__title' }),
        el('div', { class: 'skeleton skeleton--text ag-skeleton__short' }))));
  }

  async function loadActivity({ quiet = false } = {}) {
    activityController?.abort();
    activityController = new AbortController();
    const { signal } = activityController;

    if (!quiet) showActivitySkeleton();

    try {
      const [list, summary] = await Promise.all([
        get(`/agent-activity?limit=${ACTIVITY_LIMIT}`, { signal }),
        get('/agent-activity/summary', { signal }),
      ]);
      if (disposed || signal.aborted) return;

      renderSummary(summary);
      activityEl.setAttribute('aria-busy', 'false');
      const rows = Array.isArray(list?.agents) ? list.agents : [];
      if (!rows.length) {
        activityEl.replaceChildren(
          emptyBlock('agents', 'No agent activity yet', 'Runs appear here while agents work.'),
        );
        return;
      }
      activityEl.replaceChildren(
        el('ul', { class: 'ag-activity' }, ...rows.map(activityRow)),
        el('p', {
          class: 'ag-activity__foot',
          text: `${formatCount(list?.total ?? rows.length)} tracked · updated ${relativeTime(summary?.updated_at || Date.now())}`,
        }),
      );
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      // A failed background refresh keeps the last good list; the next tick
      // retries. A visible load shows the error with a retry.
      if (quiet && activityEl.childElementCount) return;
      activityEl.setAttribute('aria-busy', 'false');
      activityEl.replaceChildren(
        errorBlock('Activity could not load', err, () => void loadActivity()),
      );
    }
  }

  // ---- roster rendering ----------------------------------------------------
  function agentCard(agent) {
    const enabled = agent?.enabled !== false;
    const card = el('button', {
      type: 'button',
      class: 'card ag-card',
      'aria-pressed': String(selectedId === agent?.id),
      'data-agent-id': agent?.id ?? '',
    });

    card.append(
      el('span', { class: 'ag-card__head' },
        el('span', { class: 'ag-card__name', text: agent?.name || agent?.id || 'Unnamed agent' }),
        el('span', { class: `badge${enabled ? ' badge--success' : ''}`, text: enabled ? 'active' : 'disabled' })),
    );
    if (agent?.purpose) card.append(el('span', { class: 'ag-card__purpose', text: agent.purpose }));

    const chips = el('span', { class: 'ag-card__chips' });
    for (const capability of agent?.capabilities || []) {
      chips.append(el('span', { class: 'ag-chip', text: String(capability) }));
    }
    for (const permission of agent?.tool_permissions || []) {
      chips.append(el('span', { class: 'ag-chip ag-chip--perm', text: String(permission) }));
    }
    if (chips.childElementCount) card.append(chips);

    const stats = [];
    if (agent?.context_budget) stats.push(`context ${formatCount(agent.context_budget)}`);
    if (agent?.task_limit) stats.push(`tasks ${agent.task_limit}`);
    if (Array.isArray(agent?.model_preferences) && agent.model_preferences.length) {
      stats.push(agent.model_preferences.join(', '));
    }
    if (stats.length) card.append(el('span', { class: 'ag-card__stats', text: stats.join(' · ') }));

    card.addEventListener('click', () => selectAgent(agent?.id ?? null));
    return card;
  }

  function renderDetail() {
    const agent = agents.find((item) => item?.id === selectedId);
    if (!agent) {
      detailEl.hidden = true;
      detailEl.replaceChildren();
      return;
    }
    detailEl.hidden = false;

    const close = el('button', { class: 'icon-btn', type: 'button', 'aria-label': 'Close agent details' },
      iconSpan('close'));
    close.addEventListener('click', () => selectAgent(null));

    const delegate = el('button', { class: 'btn btn--secondary', type: 'button' },
      iconSpan('send'), 'Delegate to this agent');
    delegate.addEventListener('click', () => openDelegateSheet(agent.id));

    detailEl.replaceChildren(
      el('div', { class: 'ag-detail__head' },
        el('div', { class: 'ag-detail__titles' },
          el('h3', { class: 'ag-detail__title', text: agent.name || agent.id }),
          agent.name && agent.id ? el('p', { class: 'ag-detail__id', text: agent.id }) : null),
        close),
      keyValueList(agent),
      delegate,
    );
  }

  function selectAgent(id) {
    selectedId = id ?? null;
    for (const card of gridEl.querySelectorAll('.ag-card')) {
      card.setAttribute('aria-pressed', String(card.dataset.agentId === selectedId));
    }
    renderDetail();
  }

  async function loadAgents() {
    agentsController?.abort();
    agentsController = new AbortController();
    const { signal } = agentsController;

    gridEl.setAttribute('aria-busy', 'true');
    gridEl.replaceChildren(...[0, 1, 2].map(() =>
      el('div', { class: 'card ag-skeleton' },
        el('div', { class: 'skeleton skeleton--text ag-skeleton__title' }),
        el('div', { class: 'skeleton skeleton--text' }),
        el('div', { class: 'skeleton skeleton--text ag-skeleton__short' }))));

    try {
      const payload = await get('/agents', { signal });
      if (disposed || signal.aborted) return;
      agents = Array.isArray(payload?.agents) ? payload.agents : [];
      gridEl.setAttribute('aria-busy', 'false');
      if (!agents.length) {
        gridEl.replaceChildren(
          emptyBlock('agents', 'No agents registered', 'Agents appear here once the registry has entries.'),
        );
      } else {
        gridEl.replaceChildren(...agents.map(agentCard));
      }
      // A selected agent may have disappeared or changed in the new payload.
      renderDetail();
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      gridEl.setAttribute('aria-busy', 'false');
      gridEl.replaceChildren(errorBlock('Agents could not load', err, () => void loadAgents()));
    }
  }

  // ---- delegate sheet ------------------------------------------------------
  function openDelegateSheet(prefillAgentId = '') {
    if (sheetTeardown) return;

    const objective = el('textarea', {
      class: 'field',
      rows: '4',
      'aria-label': 'Objective',
      placeholder: 'What should the agent accomplish?',
      maxlength: '8000',
    });

    const agentSelect = el('select', { class: 'field', 'aria-label': 'Agent' },
      el('option', { value: '' }, 'Automatic (router chooses)'),
      ...agents.map((agent) => el('option', { value: agent.id },
        agent.name && agent.name !== agent.id ? `${agent.name} (${agent.id})` : agent.id)));
    agentSelect.value = prefillAgentId || '';

    const contextInput = el('textarea', {
      class: 'field ag-mono',
      rows: '3',
      'aria-label': 'Context (JSON object)',
      placeholder: '{ "key": "value" }',
      spellcheck: 'false',
    });
    contextInput.value = '{}';

    const verify = el('input', { type: 'checkbox', checked: true });
    verify.checked = true;

    const errorEl = el('p', { class: 'ag-sheet__error', role: 'alert', hidden: true });
    const outcomeEl = el('p', { class: 'ag-sheet__outcome', role: 'status', 'aria-live': 'polite', hidden: true });

    const submit = el('button', { class: 'btn btn--primary', type: 'submit' }, 'Delegate');
    const cancel = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Close');

    const field = (label, control) => el('label', { class: 'ag-field' },
      el('span', { class: 'ag-field__label', text: label }), control);

    const form = el('form', {
      class: 'sheet sheet--agents pop',
      role: 'dialog',
      'aria-modal': 'true',
      'aria-labelledby': 'agents-delegate-title',
      novalidate: true,
    },
      el('h2', { class: 'sheet__title', id: 'agents-delegate-title', text: 'Delegate a task' }),
      field('Objective', objective),
      field('Agent', agentSelect),
      field('Context (JSON object)', contextInput),
      el('label', { class: 'ag-check' }, verify, el('span', { text: 'Verify the result before reporting success' })),
      errorEl,
      outcomeEl,
      el('div', { class: 'sheet__actions' }, cancel, submit));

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
      outcomeEl.hidden = true;

      const text = objective.value.trim();
      if (!text) {
        errorEl.textContent = 'Describe the objective before delegating.';
        errorEl.hidden = false;
        objective.focus();
        return;
      }

      // Context is a JSON object; parse it here so a typo is caught before the
      // request and reported next to the field.
      let context = {};
      const rawContext = contextInput.value.trim();
      if (rawContext) {
        try {
          const parsed = JSON.parse(rawContext);
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('Context must be a JSON object.');
          }
          context = parsed;
        } catch (err) {
          errorEl.textContent = err instanceof SyntaxError ? 'Context is not valid JSON.' : err.message;
          errorEl.hidden = false;
          contextInput.focus();
          return;
        }
      }

      // Exactly the DelegateRequest fields: objective, agent_id?, context, verify.
      const body = { objective: text, context, verify: verify.checked };
      if (agentSelect.value) body.agent_id = agentSelect.value;

      submit.disabled = true;
      submit.classList.add('is-loading');
      try {
        const response = await post('/agents/delegate', body);
        const success = response?.success === true;
        outcomeEl.textContent = success
          ? `Delegated${response?.task_id ? ` as task ${response.task_id}` : ''}.`
          : `The delegation finished without success${response?.error ? `: ${response.error}` : '.'}`;
        outcomeEl.classList.toggle('ag-sheet__outcome--bad', !success);
        outcomeEl.hidden = false;
        // New activity should show up in the panel immediately.
        void loadActivity({ quiet: true });
      } catch (err) {
        const detail = detailText(err?.detail);
        errorEl.textContent = detail || err?.message || 'The task could not be delegated.';
        errorEl.hidden = false;
      } finally {
        submit.disabled = false;
        submit.classList.remove('is-loading');
      }
    });

    sheetTeardown = close;
    document.body.append(scrim, form);
    objective.focus();
  }

  // ---- wiring --------------------------------------------------------------
  refreshButton.addEventListener('click', () => {
    void loadAgents();
    void loadActivity();
  });
  delegateButton.addEventListener('click', () => openDelegateSheet(selectedId || ''));

  void loadAgents();
  void loadActivity();

  // Activity is the live part: poll it, but never in a hidden window.
  refreshTimer = setInterval(() => {
    if (document.hidden || disposed) return;
    void loadActivity({ quiet: true });
  }, REFRESH_MS);

  // ---- teardown ------------------------------------------------------------
  return () => {
    disposed = true;
    if (refreshTimer) clearInterval(refreshTimer);
    refreshTimer = null;
    agentsController?.abort();
    activityController?.abort();
    if (sheetTeardown) sheetTeardown();
  };
}
