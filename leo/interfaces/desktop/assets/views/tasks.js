/* LEO Agent desktop - Tasks view.
 *
 * Master/detail over the durable task engine:
 *   GET  /tasks[?status=]      list + status filter chips
 *   GET  /tasks/{id}          detail: plan, timeline from `history`
 *   POST /tasks               create (objective, plan lines, deps, owner)
 *   POST /tasks/{id}/run      run now -> {success, task}
 *   POST /tasks/{id}/cancel   confirm first -> {cancelled}
 *
 * Sandboxed renderer: no node APIs. Every server-derived string goes in with
 * textContent; a plan step or objective is data, never markup.
 */

import { get, post } from '../lib/api.js';
import { relativeTime, statusTone, truncate } from '../lib/format.js';

const STYLE_HREF = '/desktop/assets/views/tasks.css';

// Filter chips. Values are exactly the TaskStatus enum the API validates,
// so a chip can never produce a 400 "unknown task status".
const STATUSES = [
  'created', 'planning', 'ready', 'running', 'waiting',
  'blocked', 'verifying', 'completed', 'failed', 'cancelled',
];
const TERMINAL = new Set(['completed', 'failed', 'cancelled']);

/**
 * @param {HTMLElement} container the view body
 * @returns {() => void} teardown
 */
export function mount(container) {
  ensureStyle();

  const state = {
    filter: '',       // '' = all
    tasks: [],
    selectedId: null,
    detail: null,
    loading: true,
    error: null,
    detailLoading: false,
    detailError: null,
    busyId: null,     // row action in flight
    notice: null,     // { kind, text } outcome of run/cancel
  };

  // Ignore late responses after the view was unmounted.
  let alive = true;
  let listSeq = 0;
  let detailSeq = 0;

  const root = document.createElement('div');
  root.className = 'tasks';
  root.innerHTML = `
    <div class="tasks__toolbar">
      <div class="tasks__filters" role="group" aria-label="Filter by status"></div>
      <span class="tasks__spacer"></span>
      <button type="button" class="btn btn--secondary tasks__refresh">Refresh</button>
      <button type="button" class="btn btn--primary tasks__new">New task</button>
    </div>
    <div class="tasks__notice" role="status" aria-live="polite" hidden></div>
    <div class="tasks__grid">
      <section class="tasks__list-pane" aria-label="Tasks">
        <div class="tasks__list" role="listbox" aria-label="Tasks"></div>
      </section>
      <section class="tasks__detail-pane" aria-label="Task detail">
        <div class="tasks__detail"></div>
      </section>
    </div>
    <div class="tasks__sheet-host"></div>
  `;
  container.replaceChildren(root);

  const filterHost = root.querySelector('.tasks__filters');
  const listHost = root.querySelector('.tasks__list');
  const detailHost = root.querySelector('.tasks__detail');
  const noticeEl = root.querySelector('.tasks__notice');
  const sheetHost = root.querySelector('.tasks__sheet-host');

  root.querySelector('.tasks__refresh').addEventListener('click', () => loadList());
  root.querySelector('.tasks__new').addEventListener('click', openCreateSheet);

  buildFilters();
  loadList();

  /* ------------------------------------------------------------ filters */

  function buildFilters() {
    filterHost.replaceChildren();
    for (const value of ['', ...STATUSES]) {
      const chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'tasks__chip';
      chip.dataset.status = value;
      chip.textContent = value || 'All';
      chip.setAttribute('aria-pressed', String(state.filter === value));
      chip.addEventListener('click', () => {
        if (state.filter === value) return;
        state.filter = value;
        for (const other of filterHost.children) {
          other.setAttribute('aria-pressed', String(other.dataset.status === value));
        }
        loadList();
      });
      filterHost.appendChild(chip);
    }
  }

  /* --------------------------------------------------------------- list */

  async function loadList() {
    const seq = ++listSeq;
    state.loading = true;
    state.error = null;
    renderList();
    try {
      const query = state.filter ? `?status=${encodeURIComponent(state.filter)}` : '';
      const payload = await get(`/tasks${query}`);
      if (!alive || seq !== listSeq) return;
      state.tasks = Array.isArray(payload?.tasks) ? payload.tasks : [];
      state.loading = false;
      // Drop a selection the new filter no longer contains.
      if (state.selectedId && !state.tasks.some((task) => task.id === state.selectedId)) {
        state.selectedId = null;
        state.detail = null;
        renderDetail();
      }
      renderList();
    } catch (err) {
      if (!alive || seq !== listSeq) return;
      state.loading = false;
      state.error = err;
      renderList();
    }
  }

  function renderList() {
    listHost.replaceChildren();

    if (state.loading) {
      listHost.setAttribute('aria-busy', 'true');
      for (let i = 0; i < 5; i += 1) {
        const row = document.createElement('div');
        row.className = 'skeleton skeleton--row tasks__skeleton';
        listHost.appendChild(row);
      }
      return;
    }
    listHost.removeAttribute('aria-busy');

    if (state.error) {
      listHost.appendChild(errorBlock(state.error, () => loadList()));
      return;
    }

    if (!state.tasks.length) {
      listHost.appendChild(emptyBlock(
        state.filter ? `No ${state.filter} tasks` : 'No tasks yet',
        state.filter
          ? 'Clear the filter to see every task.'
          : 'Create a task with an objective to start durable execution.',
      ));
      return;
    }

    for (const task of state.tasks) {
      const row = document.createElement('div');
      row.className = 'tasks__row';
      row.setAttribute('role', 'option');
      row.tabIndex = 0;
      row.dataset.id = task.id;
      const selected = task.id === state.selectedId;
      row.setAttribute('aria-selected', String(selected));
      if (selected) row.classList.add('is-selected');

      const main = document.createElement('div');
      main.className = 'tasks__row-main';

      const objective = document.createElement('span');
      objective.className = 'tasks__row-objective';
      objective.textContent = truncate(task.objective || '(no objective)', 120);
      main.appendChild(objective);

      const meta = document.createElement('span');
      meta.className = 'tasks__row-meta';
      const parts = [];
      if (task.owner_agent) parts.push(`owner ${task.owner_agent}`);
      parts.push(`created ${relativeTime(task.created_at)}`);
      if (task.updated_at && task.updated_at !== task.created_at) {
        parts.push(`updated ${relativeTime(task.updated_at)}`);
      }
      meta.textContent = parts.join(' · ');
      main.appendChild(meta);

      row.appendChild(main);
      row.appendChild(badge(task.status, statusTone(task.status)));

      row.addEventListener('click', () => select(task.id));
      row.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          select(task.id);
        }
      });
      listHost.appendChild(row);
    }
  }

  function select(id) {
    if (state.selectedId === id) return;
    state.selectedId = id;
    state.detail = null;
    state.notice = null;
    renderNotice();
    for (const row of listHost.children) {
      const active = row.dataset?.id === id;
      row.setAttribute?.('aria-selected', String(active));
      row.classList?.toggle('is-selected', active);
    }
    loadDetail(id);
  }

  /* ------------------------------------------------------------- detail */

  async function loadDetail(id) {
    const seq = ++detailSeq;
    state.detailLoading = true;
    state.detailError = null;
    renderDetail();
    try {
      const task = await get(`/tasks/${encodeURIComponent(id)}`);
      if (!alive || seq !== detailSeq || state.selectedId !== id) return;
      state.detail = task;
      state.detailLoading = false;
      renderDetail();
    } catch (err) {
      if (!alive || seq !== detailSeq || state.selectedId !== id) return;
      state.detailLoading = false;
      state.detailError = err;
      renderDetail();
    }
  }

  function renderDetail() {
    detailHost.replaceChildren();

    if (!state.selectedId) {
      detailHost.appendChild(emptyBlock('No task selected', 'Pick a task to see its plan and timeline.'));
      return;
    }
    if (state.detailLoading) {
      detailHost.setAttribute('aria-busy', 'true');
      const wrap = document.createElement('div');
      wrap.className = 'tasks__detail-skeleton';
      for (let i = 0; i < 4; i += 1) {
        const line = document.createElement('div');
        line.className = `skeleton skeleton--text tasks__skeleton-line-${i}`;
        wrap.appendChild(line);
      }
      detailHost.appendChild(wrap);
      return;
    }
    detailHost.removeAttribute('aria-busy');

    if (state.detailError) {
      detailHost.appendChild(errorBlock(state.detailError, () => loadDetail(state.selectedId)));
      return;
    }

    const task = state.detail;
    if (!task) return;

    // Header: objective, status, owner, timestamps.
    const header = document.createElement('header');
    header.className = 'tasks__detail-header';

    const titleRow = document.createElement('div');
    titleRow.className = 'tasks__detail-title-row';
    const title = document.createElement('h2');
    title.className = 'tasks__detail-title';
    title.textContent = task.objective || '(no objective)';
    titleRow.append(title, badge(task.status, statusTone(task.status)));
    header.appendChild(titleRow);

    const meta = document.createElement('p');
    meta.className = 'tasks__detail-meta';
    const metaParts = [`id ${task.id}`];
    if (task.owner_agent) metaParts.push(`owner ${task.owner_agent}`);
    metaParts.push(`created ${relativeTime(task.created_at)}`);
    metaParts.push(`updated ${relativeTime(task.updated_at)}`);
    if (task.completed_at) metaParts.push(`completed ${relativeTime(task.completed_at)}`);
    meta.textContent = metaParts.join(' · ');
    header.appendChild(meta);

    header.appendChild(detailActions(task));
    detailHost.appendChild(header);

    // Plan steps.
    const plan = Array.isArray(task.plan) ? task.plan : [];
    detailHost.appendChild(section('Plan', plan.length
      ? () => {
          const list = document.createElement('ol');
          list.className = 'tasks__plan';
          plan.forEach((step, index) => {
            const item = document.createElement('li');
            item.className = 'tasks__plan-step';
            if (index < (task.current_step || 0)) item.classList.add('is-done');
            else if (index === (task.current_step || 0) && !TERMINAL.has(task.status)) {
              item.classList.add('is-current');
            }
            const marker = document.createElement('span');
            marker.className = 'tasks__plan-marker';
            marker.setAttribute('aria-hidden', 'true');
            const text = document.createElement('span');
            text.textContent = String(step);
            item.append(marker, text);
            list.appendChild(item);
          });
          return list;
        }
      : () => hint('No plan steps were recorded.')));

    // Status timeline from `history` (each entry: {event, at, ...details}).
    const history = Array.isArray(task.history) ? task.history : [];
    detailHost.appendChild(section('Timeline', history.length
      ? () => {
          const list = document.createElement('ol');
          list.className = 'tasks__timeline';
          // Newest last, matching how the engine appends.
          for (const entry of history) {
            const item = document.createElement('li');
            item.className = 'tasks__timeline-item';
            const dot = document.createElement('span');
            dot.className = 'tasks__timeline-dot';
            dot.setAttribute('aria-hidden', 'true');
            const body = document.createElement('div');
            body.className = 'tasks__timeline-body';

            const label = document.createElement('span');
            label.className = 'tasks__timeline-label';
            label.textContent = describeHistory(entry);
            const time = document.createElement('span');
            time.className = 'tasks__timeline-time';
            time.textContent = relativeTime(entry?.at);
            body.append(label, time);

            item.append(dot, body);
            list.appendChild(item);
          }
          return list;
        }
      : () => hint('No history has been recorded yet.')));

    // Final result / errors, rendered as plain text.
    if (task.result !== null && task.result !== undefined) {
      detailHost.appendChild(section('Result', () => {
        const pre = document.createElement('pre');
        pre.className = 'tasks__result';
        pre.textContent = formatResult(task.result);
        return pre;
      }));
    }
    if (Array.isArray(task.errors) && task.errors.length) {
      detailHost.appendChild(section('Errors', () => {
        const list = document.createElement('ul');
        list.className = 'tasks__errors';
        for (const message of task.errors) {
          const item = document.createElement('li');
          item.textContent = String(message);
          list.appendChild(item);
        }
        return list;
      }));
    }

    // Dependencies, if any.
    if (Array.isArray(task.dependencies) && task.dependencies.length) {
      detailHost.appendChild(section('Dependencies', () => {
        const list = document.createElement('ul');
        list.className = 'tasks__deps';
        for (const dep of task.dependencies) {
          const item = document.createElement('li');
          item.textContent = String(dep);
          list.appendChild(item);
        }
        return list;
      }));
    }
  }

  function detailActions(task) {
    const actions = document.createElement('div');
    actions.className = 'tasks__detail-actions';
    const busy = state.busyId === task.id;
    const terminal = TERMINAL.has(task.status);

    const run = document.createElement('button');
    run.type = 'button';
    run.className = 'btn btn--primary';
    run.textContent = 'Run';
    run.disabled = busy || terminal;
    if (terminal) run.title = 'A finished task cannot be run again.';
    run.addEventListener('click', () => runTask(task));

    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn--danger';
    cancel.textContent = 'Cancel';
    cancel.disabled = busy || terminal;
    if (terminal) cancel.title = 'A finished task cannot be cancelled.';
    cancel.addEventListener('click', () => cancelTask(task));

    if (busy) {
      run.classList.add('is-loading');
      cancel.classList.add('is-loading');
    }
    actions.append(run, cancel);
    return actions;
  }

  /* ---------------------------------------------------------- mutations */

  async function runTask(task) {
    if (state.busyId) return;
    state.busyId = task.id;
    state.notice = null;
    renderNotice();
    renderDetail();
    try {
      const result = await post(`/tasks/${encodeURIComponent(task.id)}/run`, {});
      if (!alive) return;
      const ok = result?.success === true;
      state.notice = {
        kind: ok ? 'success' : 'danger',
        text: ok
          ? `Task ${task.id} finished successfully.`
          : `Task ${task.id} finished without success (${result?.task?.status || 'unknown status'}).`,
      };
      if (result?.task) state.detail = result.task;
    } catch (err) {
      if (!alive) return;
      state.notice = { kind: 'danger', text: `Run failed. ${err.message || 'Unknown error.'}` };
    } finally {
      if (!alive) return;
      state.busyId = null;
      renderNotice();
      renderDetail();
      loadList();
    }
  }

  async function cancelTask(task) {
    if (state.busyId) return;
    // Cancellation is recorded and cannot be undone, so confirm first.
    const confirmed = confirmSheet(
      'Cancel this task?',
      `Task ${task.id} will be asked to stop. Cancellation is recorded and cannot be undone.`,
      'Cancel task',
    );
    if (!(await confirmed)) return;

    state.busyId = task.id;
    state.notice = null;
    renderNotice();
    renderDetail();
    try {
      const result = await post(`/tasks/${encodeURIComponent(task.id)}/cancel`, {});
      if (!alive) return;
      state.notice = {
        kind: 'info',
        text: result?.cancelled
          ? `Cancellation recorded for ${task.id}.`
          : `The task did not accept cancellation.`,
      };
    } catch (err) {
      if (!alive) return;
      state.notice = { kind: 'danger', text: `Cancel failed. ${err.message || 'Unknown error.'}` };
    } finally {
      if (!alive) return;
      state.busyId = null;
      renderNotice();
      loadDetail(task.id);
      loadList();
    }
  }

  function renderNotice() {
    if (!state.notice) {
      noticeEl.hidden = true;
      noticeEl.replaceChildren();
      return;
    }
    noticeEl.hidden = false;
    noticeEl.className = `tasks__notice tasks__notice--${state.notice.kind}`;
    noticeEl.textContent = state.notice.text;
  }

  /* ---------------------------------------------------- create-task sheet */

  function openCreateSheet() {
    const { sheet, close } = buildSheet('New task');
    const form = document.createElement('form');
    form.className = 'tasks__form';
    form.noValidate = true;

    const objective = field(form, 'Objective', {
      name: 'objective',
      required: true,
      multiline: true,
      placeholder: 'What should LEO accomplish?',
    });
    const plan = field(form, 'Plan steps (one per line, optional)', {
      name: 'plan',
      multiline: true,
      placeholder: 'Inspect the repository\nWrite the change\nRun the tests',
      rows: 4,
    });
    const dependencies = field(form, 'Dependencies (comma-separated task ids, optional)', {
      name: 'dependencies',
      placeholder: 'task_abc123, task_def456',
    });
    const owner = field(form, 'Owner agent (optional)', {
      name: 'owner_agent',
      placeholder: 'e.g. reviewer',
    });

    const formError = document.createElement('p');
    formError.className = 'tasks__form-error';
    formError.setAttribute('role', 'alert');
    formError.hidden = true;
    form.appendChild(formError);

    const actions = document.createElement('div');
    actions.className = 'sheet__actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn btn--plain';
    cancel.textContent = 'Cancel';
    cancel.addEventListener('click', close);
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.className = 'btn btn--primary';
    submit.textContent = 'Create task';
    actions.append(cancel, submit);
    form.appendChild(actions);

    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      formError.hidden = true;
      const value = objective.value.trim();
      if (!value) {
        formError.textContent = 'An objective is required.';
        formError.hidden = false;
        objective.focus();
        return;
      }
      const planLines = splitLines(plan.value);
      const deps = splitComma(dependencies.value);
      const body = { objective: value };
      if (planLines.length) body.plan = planLines;
      if (deps.length) body.dependencies = deps;
      const agent = owner.value.trim();
      if (agent) body.owner_agent = agent;

      submit.classList.add('is-loading');
      submit.disabled = true;
      try {
        const created = await post('/tasks', body);
        if (!alive) return;
        close();
        loadList();
        if (created?.id) select(created.id);
      } catch (err) {
        if (!alive) return;
        formError.textContent = err.message || 'The task could not be created.';
        formError.hidden = false;
        submit.classList.remove('is-loading');
        submit.disabled = false;
      }
    });

    sheet.appendChild(form);
    sheetHost.appendChild(sheet);
    objective.focus();
  }

  /* ------------------------------------------------------------- sheets */

  // Builds a scrim + sheet pair. Esc and a click on the scrim close it; focus
  // is moved into the sheet and restored on close. `onClose(reason)` (when
  // given) is called once with the reason Esc/scrim were used, so a confirm
  // dialog can settle its promise on a dismissal.
  function buildSheet(titleText, onClose = null) {
    const previouslyFocused = document.activeElement;
    const scrim = document.createElement('div');
    scrim.className = 'sheet-scrim';
    const sheet = document.createElement('div');
    sheet.className = 'sheet pop';
    sheet.setAttribute('role', 'dialog');
    sheet.setAttribute('aria-modal', 'true');
    sheet.setAttribute('aria-label', titleText);
    const heading = document.createElement('h2');
    heading.className = 'sheet__title';
    heading.textContent = titleText;
    sheet.appendChild(heading);

    let closed = false;
    const onKey = (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
      }
    };
    const close = (reason = false) => {
      if (closed) return;
      closed = true;
      document.removeEventListener('keydown', onKey);
      scrim.remove();
      sheet.remove();
      if (previouslyFocused instanceof HTMLElement) previouslyFocused.focus();
      if (typeof onClose === 'function') onClose(reason);
    };
    // Never pass the MouseEvent as `reason`: a truthy value would read as
    // confirm. A scrim click is the safe dismissal.
    scrim.addEventListener('click', () => close(false));
    document.addEventListener('keydown', onKey);

    sheetHost.append(scrim, sheet);
    return { sheet, close };
  }

  // A promise-returning confirm dialog used before destructive actions.
  // Esc or a scrim click resolves false (the safe answer).
  function confirmSheet(titleText, message, confirmLabel) {
    return new Promise((resolve) => {
      const { sheet, close } = buildSheet(titleText, (reason) => resolve(reason));
      const text = document.createElement('p');
      text.className = 'tasks__confirm-text';
      text.textContent = message;
      sheet.appendChild(text);

      const actions = document.createElement('div');
      actions.className = 'sheet__actions';
      const cancel = document.createElement('button');
      cancel.type = 'button';
      cancel.className = 'btn btn--plain';
      cancel.textContent = 'Keep task';
      const confirm = document.createElement('button');
      confirm.type = 'button';
      confirm.className = 'btn btn--danger';
      confirm.textContent = confirmLabel;
      actions.append(cancel, confirm);
      sheet.appendChild(actions);

      // close(reason) settles the promise exactly once.
      cancel.addEventListener('click', () => close(false));
      confirm.addEventListener('click', () => close(true));
      confirm.focus();
    });
  }

  /* ------------------------------------------------------------- helpers */

  function section(titleText, build) {
    const wrap = document.createElement('section');
    wrap.className = 'tasks__section';
    const heading = document.createElement('h3');
    heading.className = 'tasks__section-title';
    heading.textContent = titleText;
    wrap.appendChild(heading);
    wrap.appendChild(build());
    return wrap;
  }

  function hint(text) {
    const p = document.createElement('p');
    p.className = 'tasks__hint';
    p.textContent = text;
    return p;
  }

  function emptyBlock(titleText, hintText) {
    const box = document.createElement('div');
    box.className = 'empty tasks__empty';
    const title = document.createElement('span');
    title.className = 'empty__title';
    title.textContent = titleText;
    const text = document.createElement('span');
    text.className = 'empty__hint';
    text.textContent = hintText;
    box.append(title, text);
    return box;
  }

  function errorBlock(err, retry) {
    const box = document.createElement('div');
    box.className = 'empty tasks__error';
    box.setAttribute('role', 'alert');
    const title = document.createElement('span');
    title.className = 'empty__title';
    title.textContent = 'Could not load';
    const text = document.createElement('span');
    text.className = 'empty__hint';
    text.textContent = err?.message || 'The LEO service did not respond.';
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn--secondary';
    button.textContent = 'Retry';
    button.addEventListener('click', retry);
    box.append(title, text, button);
    return box;
  }

  function badge(label, tone) {
    const span = document.createElement('span');
    span.className = `badge badge--${tone}`;
    span.textContent = String(label ?? 'unknown');
    return span;
  }

  function field(form, labelText, { name, required = false, multiline = false, placeholder = '', rows = 3 }) {
    const wrap = document.createElement('div');
    wrap.className = 'tasks__field';
    const id = `task-field-${name}`;
    const label = document.createElement('label');
    label.className = 'tasks__label';
    label.htmlFor = id;
    label.textContent = labelText;

    let input;
    if (multiline) {
      input = document.createElement('textarea');
      input.className = 'field';
      input.rows = rows;
    } else {
      input = document.createElement('input');
      input.className = 'field';
      input.type = 'text';
    }
    input.id = id;
    input.name = name;
    if (required) input.required = true;
    if (placeholder) input.placeholder = placeholder;
    wrap.append(label, input);
    form.appendChild(wrap);
    return input;
  }

  function splitLines(raw) {
    return String(raw || '')
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function splitComma(raw) {
    return String(raw || '')
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean);
  }

  // History entries are engine records: name the event in words, then any
  // human-meaningful detail. Unknown keys are ignored rather than dumped.
  function describeHistory(entry) {
    const event = String(entry?.event || 'event');
    const notes = [];
    if (entry?.from && entry?.to) notes.push(`${entry.from} → ${entry.to}`);
    else if (entry?.to) notes.push(String(entry.to));
    if (entry?.note) notes.push(String(entry.note));
    if (entry?.error) notes.push(String(entry.error));
    if (entry?.attempt !== undefined) notes.push(`attempt ${entry.attempt}`);
    return notes.length ? `${event}: ${notes.join(' · ')}` : event;
  }

  // Result may be a string, object or list: render as readable text, never
  // as HTML.
  function formatResult(value) {
    if (typeof value === 'string') return value;
    try {
      return JSON.stringify(value, null, 2);
    } catch {
      return String(value);
    }
  }

  return function teardown() {
    alive = false;
    listSeq += 1;
    detailSeq += 1;
    container.replaceChildren();
  };
}

/* -------------------------------------------------------------- module */

let styleAdded = false;

// The style sheet is owned by this view but the shell's document loads only
// the shared CSS, so the view injects its own <link> once.
function ensureStyle() {
  if (styleAdded || typeof document === 'undefined') return;
  if (document.querySelector(`link[href="${STYLE_HREF}"]`)) {
    styleAdded = true;
    return;
  }
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = STYLE_HREF;
  document.head.appendChild(link);
  styleAdded = true;
}
