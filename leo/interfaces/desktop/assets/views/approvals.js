/* LEO Agent desktop - Approvals view.
 *
 * Pending approvals are a human gate: this view presents them and sends the
 * exact confirmation data the API demands, never a blind boolean.
 *
 *   GET  /approvals                  -> { approvals: [raw rows], cards: [...] }
 *   POST /approvals/{id}/resolve
 *     command kind:  { approved: bool, confirm_action: "<row.action>" }
 *     schedule kind: { choice, confirm_proposal_digest: "<card digest>",
 *                      deny_reason? }
 *   POST /approvals/{id}/ack          (optional - see acknowledgeCard)
 *
 * A command decision is a two-step confirm: the action text is shown and the
 * user must press Confirm before anything is sent. Schedule cards offer the
 * frozen choices as buttons plus an optional deny reason; the digest of the
 * card that was displayed is sent back with the choice.
 *
 * 409 responses (expired, or "requires confirmation") are shown inline and
 * the list is refreshed: the server is the authority on what is still valid.
 */

import { get, post, ApiError } from '../lib/api.js';
import { relativeTime, statusTone } from '../lib/format.js';

const STYLE_HREF = '/desktop/assets/views/approvals.css';
const REFRESH_MS = 10_000;
const SCHEDULE_KINDS = new Set(['schedule_create', 'schedule_edit']);

/**
 * @param {HTMLElement} container the view body
 * @returns {() => void} teardown
 */
export function mount(container) {
  ensureStyle();

  const state = {
    approvals: [],
    cards: new Map(),   // approval_id -> card view
    loading: true,
    error: null,
    busyId: null,       // resolve in flight
    confirmingId: null, // command row awaiting an explicit confirm
    messages: new Map(), // approval_id -> { kind, text } inline feedback
    drafts: new Map(),   // approval_id -> deny reason typed so far
    jobs: new Map(),     // approval_id -> Set of checked 1-based job indexes
    signature: '',      // what the last render was built from
  };

  let alive = true;
  let loadSeq = 0;
  let timer = null;

  const root = document.createElement('div');
  root.className = 'approvals';
  root.innerHTML = `
    <div class="approvals__toolbar">
      <span class="approvals__count" role="status" aria-live="polite"></span>
      <span class="approvals__spacer"></span>
      <span class="approvals__auto">Auto-refresh 10s</span>
      <button type="button" class="btn btn--secondary approvals__refresh">Refresh</button>
    </div>
    <div class="approvals__banner" aria-live="polite"></div>
    <div class="approvals__list"></div>
  `;
  container.replaceChildren(root);

  const listHost = root.querySelector('.approvals__list');
  const bannerHost = root.querySelector('.approvals__banner');
  const countEl = root.querySelector('.approvals__count');
  root.querySelector('.approvals__refresh').addEventListener('click', () => load());

  load();
  // Poll while mounted. The interval is cleared in teardown, and a load
  // already in flight is ignored by its sequence check after unmount.
  timer = setInterval(() => {
    if (document.hidden) return; // no work while the window is in the background
    load({ quiet: true });
  }, REFRESH_MS);

  /* ---------------------------------------------------------------- load */

  async function load({ quiet = false } = {}) {
    const seq = ++loadSeq;
    if (!quiet) {
      state.loading = true;
      state.error = null;
      render();
    }
    try {
      const payload = await get('/approvals');
      if (!alive || seq !== loadSeq) return;
      const nextApprovals = Array.isArray(payload?.approvals) ? payload.approvals : [];
      const nextCards = new Map(
        (Array.isArray(payload?.cards) ? payload.cards : [])
          .filter((card) => card && card.approval_id)
          .map((card) => [String(card.approval_id), card]),
      );
      const signature = signatureOf(nextApprovals, nextCards);
      state.approvals = nextApprovals;
      state.cards = nextCards;
      state.loading = false;
      state.error = null;
      // Drop stale confirmations, messages and drafts for rows that no longer
      // exist - except 409 warnings, which stay as notes until dismissed.
      const live = new Set(state.approvals.map((row) => String(row.id)));
      if (state.confirmingId && !live.has(String(state.confirmingId))) state.confirmingId = null;
      for (const [id, message] of Array.from(state.messages.entries())) {
        const keep = message.kind === 'warning' || message.kind === 'danger';
        if (!live.has(id) && !keep) state.messages.delete(id);
      }
      for (const id of Array.from(state.drafts.keys())) if (!live.has(id)) state.drafts.delete(id);
      for (const id of Array.from(state.jobs.keys())) if (!live.has(id)) state.jobs.delete(id);

      // A quiet poll that changed nothing must not rebuild the DOM: that would
      // wipe a half-typed deny reason and steal focus every ten seconds.
      if (quiet && signature === state.signature) {
        // Only messages whose row just left the list need the banner, and that
        // is cheap to recompute without rebuilding the cards.
        renderBanner();
        return;
      }
      state.signature = signature;
      render();
    } catch (err) {
      if (!alive || seq !== loadSeq) return;
      // A quiet refresh failure keeps the last good list; only a first load
      // or an explicit refresh replaces it with an error state.
      if (!quiet) {
        state.loading = false;
        state.error = err;
        render();
      }
    }
  }

  /* -------------------------------------------------------------- render */

  // Identity + mutable fields of each row and card: enough to tell whether a
  // poll response differs from what is currently on screen.
  function signatureOf(rows, cards) {
    return JSON.stringify({
      rows: rows.map((row) => [
        row.id, row.status, row.kind, row.action, row.risk, row.reason, row.created_at,
      ]),
      cards: Array.from(cards.entries()).map(([id, card]) => [
        id, card.status, card.card_revision, card.proposal_digest, card.shown_at,
        (card.choices || []).map((choice) => choice?.value ?? choice),
      ]),
    });
  }

  function render() {
    countEl.textContent = state.loading
      ? 'Loading approvals…'
      : `${state.approvals.length} pending`;

    listHost.replaceChildren();

    if (state.loading) {
      listHost.setAttribute('aria-busy', 'true');
      for (let i = 0; i < 3; i += 1) {
        const card = document.createElement('div');
        card.className = 'skeleton approvals__skeleton';
        listHost.appendChild(card);
      }
      return;
    }
    listHost.removeAttribute('aria-busy');

    if (state.error) {
      listHost.appendChild(errorBlock(state.error, () => load()));
      renderBanner();
      return;
    }

    if (!state.approvals.length) {
      listHost.appendChild(emptyBlock(
        'All clear',
        'No high-risk actions are waiting for a human decision.',
      ));
      // A 409 on the last row leaves it unlisted: its explanation moves to
      // the banner rather than disappearing with the card.
      renderBanner();
      return;
    }

    for (const row of state.approvals) {
      const id = String(row.id);
      const card = state.cards.get(id) || null;
      const kind = String(row.kind || card?.kind || 'command');
      listHost.appendChild(
        SCHEDULE_KINDS.has(kind) && card ? scheduleCard(row, card) : commandCard(row),
      );
    }

    renderBanner();
  }

  // A message whose row is still listed renders inside its card. Once the row
  // is resolved or expired it leaves the list, so the message (typically a 409
  // "expired" explanation) moves to a banner above it instead of vanishing.
  function renderBanner() {
    bannerHost.replaceChildren();
    if (state.loading || state.error) return;
    const live = new Set(state.approvals.map((row) => String(row.id)));
    for (const [id, message] of state.messages) {
      if (live.has(id)) continue;
      const bar = document.createElement('div');
      bar.className = `approvals__message approvals__message--${message.kind} approvals__banner-item`;
      bar.setAttribute('role', message.kind === 'danger' ? 'alert' : 'status');
      const text = document.createElement('span');
      text.textContent = `${message.text} (${id})`;
      const dismiss = document.createElement('button');
      dismiss.type = 'button';
      dismiss.className = 'icon-btn approvals__banner-close';
      dismiss.setAttribute('aria-label', 'Dismiss message');
      dismiss.textContent = '×';
      dismiss.addEventListener('click', () => {
        state.messages.delete(id);
        render();
      });
      bar.append(text, dismiss);
      bannerHost.appendChild(bar);
    }
  }

  /* ------------------------------------------------------- command cards */

  function commandCard(row) {
    const id = String(row.id);
    const card = document.createElement('article');
    card.className = 'approvals__card';
    card.dataset.approvalId = id;

    const head = cardHead(row, 'Command');
    card.appendChild(head);

    // The exact action, monospace and selectable - the text the human is
    // authorising and the text that must be echoed back.
    const action = document.createElement('pre');
    action.className = 'approvals__action';
    action.textContent = String(row.action || '');
    card.appendChild(action);

    const reason = String(row.reason || '').trim();
    if (reason) {
      const p = document.createElement('p');
      p.className = 'approvals__reason';
      p.textContent = reason;
      card.appendChild(p);
    }

    card.appendChild(messageFor(id));

    const confirming = state.confirmingId === id;
    const busy = state.busyId === id;
    const actions = document.createElement('div');
    actions.className = 'approvals__actions';
    let confirmStep = null;

    if (!confirming) {
      const deny = document.createElement('button');
      deny.type = 'button';
      deny.className = 'btn btn--danger';
      deny.textContent = 'Deny';
      deny.disabled = busy;
      deny.addEventListener('click', () => resolveCommand(row, false));

      const approve = document.createElement('button');
      approve.type = 'button';
      approve.className = 'btn btn--primary';
      approve.textContent = 'Approve…';
      approve.disabled = busy;
      // Showing the confirm step is all this does; nothing is sent yet.
      approve.addEventListener('click', () => {
        state.confirmingId = id;
        render();
      });
      actions.append(deny, approve);
    } else {
      // Explicit confirm step: echo the action text and require a press.
      const warning = document.createElement('p');
      warning.className = 'approvals__confirm';
      const preface = document.createElement('span');
      preface.textContent = 'Approve this command? It will authorise exactly:';
      const echo = document.createElement('code');
      echo.className = 'approvals__confirm-action';
      echo.textContent = String(row.action || '');
      warning.append(preface, echo);

      const back = document.createElement('button');
      back.type = 'button';
      back.className = 'btn btn--plain';
      back.textContent = 'Back';
      back.disabled = busy;
      back.addEventListener('click', () => {
        state.confirmingId = null;
        render();
      });

      const confirm = document.createElement('button');
      confirm.type = 'button';
      confirm.className = 'btn btn--primary';
      confirm.textContent = 'Confirm approve';
      confirm.disabled = busy;
      confirm.addEventListener('click', () => resolveCommand(row, true));

      actions.append(back, confirm);
      confirmStep = warning;
    }

    if (busy) {
      for (const button of actions.querySelectorAll('button')) {
        button.classList.add('is-loading');
        button.disabled = true;
      }
    }
    // The confirm prompt sits directly above the buttons it explains.
    if (confirmStep) card.appendChild(confirmStep);
    card.appendChild(actions);
    return card;
  }

  async function resolveCommand(row, approved) {
    const id = String(row.id);
    if (state.busyId) return;
    state.busyId = id;
    state.messages.delete(id);
    render();
    try {
      // confirm_action is the row's own action string - the server compares it
      // to the durable row and refuses a stale or blind client.
      await post(`/approvals/${encodeURIComponent(id)}/resolve`, {
        approved: approved === true,
        confirm_action: String(row.action || ''),
      });
      if (!alive) return;
      state.confirmingId = null;
      state.messages.set(id, {
        kind: approved ? 'success' : 'info',
        text: approved ? 'Command approved.' : 'Command denied.',
      });
    } catch (err) {
      if (!alive) return;
      handleResolveError(id, err, () => {
        state.confirmingId = approved ? id : null;
      });
      // Rebuild the card: the buttons were disabled when the resolve began,
      // and a failed decision must leave them usable again.
      render();
    } finally {
      if (!alive) return;
      state.busyId = null;
      render(); // show the outcome now; the refresh may drop the row
      load({ quiet: true });
    }
  }

  /* ------------------------------------------------------ schedule cards */

  function scheduleCard(row, card) {
    const id = String(row.id);
    const article = document.createElement('article');
    article.className = 'approvals__card approvals__card--schedule';
    article.dataset.approvalId = id;

    article.appendChild(cardHead(row, 'Schedule'));

    const title = document.createElement('h3');
    title.className = 'approvals__card-title';
    title.textContent = String(card.title || 'Schedule approval');
    article.appendChild(title);

    if (card.body) {
      const body = document.createElement('pre');
      body.className = 'approvals__card-body';
      body.textContent = String(card.body); // literal text, never parsed
      article.appendChild(body);
    }

    if (card.deadline) {
      const deadline = document.createElement('p');
      deadline.className = 'approvals__deadline';
      deadline.textContent = String(card.deadline);
      article.appendChild(deadline);
    }

    // The digest this card was frozen with. It is sent back verbatim so the
    // server can refuse a stale card; it is shown so the human can see the
    // binding exists, not as something to copy.
    const digest = String(card.proposal_digest || '');
    if (digest) {
      const line = document.createElement('p');
      line.className = 'approvals__digest';
      line.textContent = `digest ${digest.slice(0, 16)}…`;
      line.title = digest;
      article.appendChild(line);
    }

    article.appendChild(messageFor(id));

    // A batched card batches the presentation, never the authorization: an
    // allow must name the 1-based jobs to keep. The boxes default to every
    // pending job, and an empty selection is sent as a deny instead.
    const jobs = Array.isArray(card.jobs) ? card.jobs : [];
    const checked = jobSelection(id, jobs);
    if (jobs.length) {
      const list = document.createElement('div');
      list.className = 'approvals__jobs';
      for (const job of jobs) {
        const label = document.createElement('label');
        label.className = 'approvals__job';
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.checked = checked.has(Number(job.index));
        box.disabled = String(job.status || 'pending') !== 'pending';
        box.addEventListener('change', () => {
          if (box.checked) checked.add(Number(job.index));
          else checked.delete(Number(job.index));
        });
        const text = document.createElement('span');
        text.textContent = `${job.index}. ${job.name || 'job'}${job.summary ? ` — ${job.summary}` : ''} (${job.status || 'pending'})`;
        label.append(box, text);
        list.appendChild(label);
      }
      article.appendChild(list);
    }

    // Optional deny reason. It is only sent with a deny choice. The value is
    // kept in state so a background refresh cannot wipe it.
    const reasonWrap = document.createElement('div');
    reasonWrap.className = 'approvals__field';
    const reasonLabel = document.createElement('label');
    reasonLabel.className = 'approvals__label';
    reasonLabel.htmlFor = `deny-reason-${id}`;
    reasonLabel.textContent = 'Reason (optional, used when denying)';
    const reasonInput = document.createElement('textarea');
    reasonInput.className = 'field';
    reasonInput.id = `deny-reason-${id}`;
    reasonInput.rows = 2;
    reasonInput.maxLength = 500;
    reasonInput.placeholder = 'Why should this be denied?';
    reasonInput.value = state.drafts.get(id) || '';
    reasonInput.addEventListener('input', () => state.drafts.set(id, reasonInput.value));
    reasonWrap.append(reasonLabel, reasonInput);
    article.appendChild(reasonWrap);

    const actions = document.createElement('div');
    actions.className = 'approvals__actions';
    const choices = Array.isArray(card.choices) ? card.choices : [];
    const busy = state.busyId === id;

    if (!choices.length) {
      // A card with no frozen choices is not answerable from this view; the
      // server owns the choice set and we never invent one.
      const p = document.createElement('p');
      p.className = 'approvals__reason';
      p.textContent = 'This card offers no choices here. Decide it in LEO.';
      article.appendChild(p);
    } else {
      for (const choice of choices) {
        const value = String(choice?.value ?? '');
        const label = String(choice?.label || value);
        const button = document.createElement('button');
        button.type = 'button';
        button.className = value === 'deny' ? 'btn btn--danger' : 'btn btn--primary';
        button.textContent = label;
        button.disabled = busy;
        button.dataset.choice = value;
        // A batched card always sends its kept-job selection, even when empty:
        // resolveSchedule turns an empty allow into an explicit deny. Omitting
        // it would make the server reject the allow ("must name its include").
        button.addEventListener('click', () => resolveSchedule(
          row, card, value, reasonInput.value,
          jobs.length ? Array.from(checked).sort((a, b) => a - b) : undefined,
        ));
        actions.appendChild(button);
      }
    }

    if (busy) {
      for (const button of actions.querySelectorAll('button')) {
        button.classList.add('is-loading');
        button.disabled = true;
      }
      reasonInput.disabled = true;
    }
    article.appendChild(actions);
    return article;
  }

  async function resolveSchedule(row, card, choice, denyReason, include) {
    const id = String(row.id);
    if (state.busyId) return;
    const digest = String(card.proposal_digest || '');
    if (!digest) {
      state.messages.set(id, {
        kind: 'danger',
        text: 'This card has no proposal digest, so it cannot be decided here. Refresh and try again.',
      });
      render();
      return;
    }
    // An allow with no kept jobs is never "all": answer the explicit deny.
    // `include` is an array (possibly empty) for a batched card, undefined
    // for an unbatched one.
    let answer = choice;
    let kept = Array.isArray(include) ? include : undefined;
    if (kept && choice !== 'deny') {
      if (!kept.length) {
        answer = 'deny';
        kept = undefined;
      }
    }
    state.busyId = id;
    state.messages.delete(id);
    render();
    try {
      // Presentation receipt first, decision second: ack records shown_at when
      // the card was never presented, which a schedule resolve requires.
      // Ack grants nothing; ignore its failure (a resolve error carries the
      // real reason, and an already-shown card does not need it).
      await acknowledgeCard(id, card);
      const body = { choice: answer, confirm_proposal_digest: digest };
      if (kept) body.include = kept;
      const reason = String(denyReason || '').trim().slice(0, 500);
      if (answer === 'deny' && reason) body.deny_reason = reason;
      await post(`/approvals/${encodeURIComponent(id)}/resolve`, body);
      if (!alive) return;
      state.messages.set(id, {
        kind: answer === 'deny' ? 'info' : 'success',
        text: answer === 'deny' ? 'Schedule denied.' : 'Schedule approved.',
      });
    } catch (err) {
      if (!alive) return;
      handleResolveError(id, err, () => {});
    } finally {
      if (!alive) return;
      state.busyId = null;
      render();
      load({ quiet: true });
    }
  }

  // Acknowledge is presentation only: it records that this surface displayed
  // the card (and sets shown_at if it was never shown), which resolve requires.
  // It never grants authority, so a failure here is not fatal.
  async function acknowledgeCard(id, card) {
    if (card?.presented_at || card?.shown_at) return; // already presented
    try {
      await post(`/approvals/${encodeURIComponent(id)}/ack`, {});
    } catch {
      /* resolve will report the real problem if presentation is still missing */
    }
  }

  /* ------------------------------------------------------------- errors */

  // 409 means the row moved on (expired, already resolved) or the request
  // lacked confirmation data. Either way the list is now stale: show the
  // server's message inline and refresh.
  function handleResolveError(id, err, onKeep) {
    const status = err instanceof ApiError ? err.status : err?.status;
    const detail = err instanceof ApiError ? err.detail : err?.body?.detail;
    let text = err?.message || 'The decision could not be recorded.';
    if (detail && typeof detail === 'object' && detail.decline_message) {
      text = String(detail.decline_message);
    }
    // Any failure means the pending confirm step is stale: leave it so the
    // card's message and buttons are visible again.
    state.confirmingId = null;
    if (status === 409) {
      state.messages.set(id, { kind: 'warning', text: `Needs attention: ${text}` });
      load({ quiet: true });
    } else if (status === 403) {
      state.messages.set(id, { kind: 'danger', text: `Not allowed: ${text}` });
    } else if (status === 404) {
      state.messages.set(id, { kind: 'warning', text: 'This approval no longer exists. Refreshing.' });
      load({ quiet: true });
    } else {
      state.messages.set(id, { kind: 'danger', text });
      onKeep?.();
    }
  }

  /* ------------------------------------------------------------ helpers */

  // Checked job indexes for a batched card: every pending job by default,
  // kept across re-renders while the row is still live.
  function jobSelection(id, jobs) {
    let selected = state.jobs.get(id);
    if (!selected) {
      selected = new Set(
        jobs.filter((job) => String(job.status || 'pending') === 'pending').map((job) => Number(job.index)),
      );
      state.jobs.set(id, selected);
    }
    return selected;
  }

  function cardHead(row, kindLabel) {
    const head = document.createElement('header');
    head.className = 'approvals__head';

    const kind = document.createElement('span');
    kind.className = 'approvals__kind';
    kind.textContent = kindLabel;

    const risk = document.createElement('span');
    const riskValue = String(row.risk || 'unknown');
    risk.className = `badge badge--${statusTone(riskValue)}`;
    risk.textContent = `${riskValue} risk`;

    const created = document.createElement('span');
    created.className = 'approvals__created';
    created.textContent = relativeTime(row.created_at);

    head.append(kind, risk, created);
    return head;
  }

  function messageFor(id) {
    const message = state.messages.get(id);
    if (!message) {
      const spacer = document.createElement('span');
      spacer.hidden = true;
      return spacer;
    }
    const p = document.createElement('p');
    p.className = `approvals__message approvals__message--${message.kind}`;
    p.setAttribute('role', message.kind === 'danger' ? 'alert' : 'status');
    p.textContent = message.text;
    return p;
  }

  function emptyBlock(titleText, hintText) {
    const box = document.createElement('div');
    box.className = 'empty approvals__empty';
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
    box.className = 'empty approvals__error';
    box.setAttribute('role', 'alert');
    const title = document.createElement('span');
    title.className = 'empty__title';
    title.textContent = 'Could not load approvals';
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

  return function teardown() {
    alive = false;
    loadSeq += 1;
    if (timer) clearInterval(timer);
    timer = null;
    container.replaceChildren();
  };
}

/* -------------------------------------------------------------- module */

let styleAdded = false;

// The shell's document loads only the shared CSS; each view owns its own
// stylesheet and injects the <link> once on first mount.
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
