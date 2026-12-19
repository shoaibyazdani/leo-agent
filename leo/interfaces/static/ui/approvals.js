// Frozen ApprovalCard v1 renderer shared by the web dashboard and the
// Electron shell. It renders the literal full body with textContent (never
// innerHTML), offers every choice the card froze, and POSTs the proposal
// digest the human actually saw. It holds no approval authority: the server
// re-checks shown state, deadline, digest, choice and identity.
//
// Phase 9 wires this module into the dashboard. Phase 4 ships the projection
// and its contract so the renderer cannot drift from the server DTO.
(function () {
  'use strict';

  const ACK_ROUTE = (id) => `/approvals/${encodeURIComponent(id)}/ack`;
  const RESOLVE_ROUTE = (id) => `/approvals/${encodeURIComponent(id)}/resolve`;
  // Browser view budget. Splitting is lossless: joining every page reproduces
  // the frozen body exactly, and every page is inserted with textContent.
  const BODY_PAGE_CHARS = 1200;

  function paginateText(text, limit = BODY_PAGE_CHARS) {
    const source = String(text == null ? '' : text);
    const size = Math.max(1, Number(limit) || BODY_PAGE_CHARS);
    if (source.length <= size) return [source];
    const pages = [];
    let rest = source;
    while (rest) {
      if (rest.length <= size) { pages.push(rest); break; }
      const window = rest.slice(0, size);
      const cut = Math.max(
        window.lastIndexOf('\n') + 1,
        window.lastIndexOf('. ') + 2,
        window.lastIndexOf('; ') + 2,
      );
      const take = cut >= size / 2 ? cut : size;
      pages.push(rest.slice(0, take));
      rest = rest.slice(take);
    }
    return pages;
  }

  function esc(value) {
    return String(value == null ? '' : value);
  }

  // Plain projection: no DOM, no network, no authority.
  function scheduleCardView(card) {
    const source = card && typeof card === 'object' ? card : {};
    const values = Array.isArray(source.choices) ? source.choices : [];
    const labels = Array.isArray(source.choice_labels) ? source.choice_labels : [];
    // Accept both the raw ApprovalCard shape (string choices + choice_labels)
    // and the shared ScheduleCardView shape (choices as {value,label}).
    const choices = values.map((item, index) => {
      if (item && typeof item === 'object') {
        return { value: esc(item.value), label: esc(item.label || item.value) };
      }
      return {
        value: esc(item),
        label: esc(index < labels.length ? labels[index] : item),
      };
    });
    // A batched schedule card: each row keeps its own digest-bound proposal;
    // an allow answer names the kept rows by their 1-based index.
    const jobs = (Array.isArray(source.jobs) ? source.jobs : [])
      .filter((job) => job && typeof job === 'object')
      .map((job) => ({
        index: Number(job.index),
        name: esc(job.name),
        summary: esc(job.summary || ''),
        status: esc(job.status || 'pending'),
      }));
    return {
      protocol_version: Number(source.protocol_version || 1),
      capability_version: Number(source.capability_version || 1),
      approval_id: esc(source.approval_id),
      proposal_id: source.proposal_id == null ? null : esc(source.proposal_id),
      kind: esc(source.kind || 'command'),
      status: esc(source.status || 'pending'),
      title: esc(source.title || 'Approval needed'),
      body: esc(source.body || ''),
      choices,
      jobs,
      deny_only: source.deny_only === true,
      deadline: esc(source.deadline || ''),
      proposal_digest: esc(source.proposal_digest || ''),
      card_revision: Number(source.card_revision || 1),
      expires_at: source.expires_at == null ? null : esc(source.expires_at),
      shown_first_run: source.shown_first_run == null ? null : esc(source.shown_first_run),
      outcome: source.outcome == null ? null : esc(source.outcome),
      deny_reason: source.deny_reason == null ? null : esc(source.deny_reason),
      conversation_id: source.conversation_id == null ? null : esc(source.conversation_id),
      origin: source.origin == null ? null : esc(source.origin),
    };
  }

  // DOM rendering uses textContent for every literal value. A prompt that
  // contains markup stays text; it is never interpreted as HTML.
  function renderCard(container, card, options = {}) {
    const view = scheduleCardView(card);
    const onChoice = typeof options.onChoice === 'function' ? options.onChoice : null;
    container.replaceChildren();

    const title = document.createElement('h3');
    title.className = 'approval-card__title';
    title.textContent = view.title;
    container.appendChild(title);

    const body = document.createElement('pre');
    body.className = 'approval-card__body';
    const pages = options.chat ? [view.body] : paginateText(view.body);
    if (pages.length === 1) {
      body.textContent = view.body;
    } else {
      body.textContent = pages[0];
      const more = document.createElement('button');
      more.className = 'approval-card__more btn btn--sm';
      more.type = 'button';
      let shown = 1;
      more.textContent = `Show next part (${shown}/${pages.length})`;
      more.addEventListener('click', () => {
        // Append, never replace: every character stays visible as text.
        body.appendChild(document.createTextNode(pages[shown++]));
        if (shown >= pages.length) more.remove();
        else more.textContent = `Show next part (${shown}/${pages.length})`;
      });
      container.appendChild(body);
      container.appendChild(more);
    }
    if (pages.length === 1) container.appendChild(body);

    if (view.deadline) {
      const deadline = document.createElement('p');
      deadline.className = 'approval-card__deadline';
      deadline.textContent = view.deadline;
      container.appendChild(deadline);
    }

    // Batched schedule jobs: one checkbox per job row. Every box starts
    // checked for a pending job; an already-resolved row is not selectable.
    const selected = new Set(
      view.jobs.filter((job) => job.status === 'pending').map((job) => job.index),
    );
    if (view.jobs.length) {
      const list = document.createElement('div');
      list.className = 'approval-card__jobs';
      view.jobs.forEach((job) => {
        const label = document.createElement('label');
        label.className = 'approval-card__job';
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.checked = job.status === 'pending';
        box.disabled = job.status !== 'pending';
        box.dataset.jobIndex = String(job.index);
        box.addEventListener('change', () => {
          if (box.checked) selected.add(job.index);
          else selected.delete(job.index);
        });
        const text = document.createElement('span');
        text.textContent = ` ${job.index}. ${job.name}${job.summary ? ` — ${job.summary}` : ''} (${job.status})`;
        label.append(box, text);
        list.appendChild(label);
      });
      container.appendChild(list);
    }

    const actions = document.createElement('div');
    actions.className = 'approval-card__actions';
    let decide;
    view.choices.forEach((choice) => {
      const button = document.createElement('button');
      button.className = 'btn btn--sm';
      button.type = 'button';
      button.dataset.choice = choice.value;
      button.dataset.approvalId = view.approval_id;
      button.textContent = choice.label;
      if (options.chat) {
        button.addEventListener('click', () => decide(choice.value,
          view.jobs.length ? [...selected].sort((a, b) => a - b) : undefined));
      } else if (onChoice) {
        button.addEventListener('click', () => onChoice(
          view,
          choice.value,
          view.jobs.length ? Array.from(selected).sort((a, b) => a - b) : undefined,
        ));
      }
      actions.appendChild(button);
    });
    container.appendChild(actions);

    if (view.deny_reason) {
      const reason = document.createElement('p');
      reason.className = 'approval-card__deny-reason';
      reason.textContent = `Reason: ${view.deny_reason}`;
      container.appendChild(reason);
    }

    const meta = document.createElement('p');
    meta.className = 'approval-card__meta';
    meta.textContent = `id: ${view.approval_id} · kind: ${view.kind} · digest: ${view.proposal_digest}`;
    container.appendChild(meta);
    if (options.chat) decide = prepareChatCard(container, view, options, actions, meta);
    return view;
  }

  // Both chat surfaces use the same frozen proposal. Never infer permissions
  // from the title or prompt, which are generated text.
  function prepareChatCard(container, view, options, actions, meta) {
    container.classList.add('schedule-consent');
    const edit = view.kind === 'schedule_edit';
    const deadline = container.querySelector('.approval-card__deadline');
    if (deadline) {
      deadline.textContent = view.deadline.replace(
        /^If you don't answer within (.+) the job will NOT be created\.$/,
        'If you don’t respond within $1, nothing will be scheduled.');
    }
    const heading = document.createElement('strong');
    heading.textContent = edit ? 'Update this schedule?' : view.jobs.length ? 'Schedule these tasks?' : 'Schedule this?';
    container.prepend(heading);
    const metadata = options.metadata || {};
    if (!['T1', 'T2'].includes(metadata.tier)) {
      const warning = document.createElement('p');
      warning.className = 'schedule-review';
      warning.textContent = metadata.tier === 'T3' && metadata.tier_reason
        ? 'Review before allowing · ' + metadata.tier_reason
        : 'Review what will run and where the result will go.';
      heading.after(warning);
    }
    const extra = document.createElement('details');
    const summary = document.createElement('summary');
    summary.textContent = 'More options';
    const note = document.createElement('input');
    note.type = 'text';
    note.maxLength = 500;
    note.placeholder = 'Optional reason for declining';
    note.setAttribute('aria-label', note.placeholder);
    extra.append(summary);
    const buttons = [...actions.querySelectorAll('button')];
    for (const button of buttons) {
      const value = button.dataset.choice;
      if (value === 'once') button.textContent = edit ? 'Apply changes' : view.jobs.length ? 'Schedule selected' : 'Schedule it';
      else if (value === 'deny') button.textContent = 'No thanks';
      else extra.append(button);
    }
    if (view.choices.some(c => c.value === 'deny')) extra.append(note);
    extra.append(meta);
    container.append(extra);
    const status = document.createElement('p');
    status.setAttribute('role', 'status');
    container.append(status);
    const incomplete = !view.proposal_digest || !view.body || !buttons.length;
    const update = () => {
      const empty = view.jobs.length && !container.querySelector('input[type=checkbox]:checked:enabled');
      for (const button of buttons) {
        button.disabled = incomplete || (button.dataset.choice !== 'deny' && (view.deny_only || !!empty));
      }
    };
    if (incomplete) status.textContent = 'This proposal is incomplete. Review it in Approvals.';
    container.onchange = update;
    update();
    return async (choice, include) => {
      if (container.getAttribute('aria-busy') === 'true') return;
      container.setAttribute('aria-busy', 'true');
      container.inert = true;
      buttons.forEach(button => { button.disabled = true; });
      status.textContent = 'Saving your choice…';
      try {
        const answer = { choice, confirm_proposal_digest: view.proposal_digest };
        if (choice === 'deny') answer.deny_reason = note.value.trim().slice(0, 500) || 'no reason supplied';
        else if (include) answer.include = include;
        if (!await options.receipt) await options.post(ACK_ROUTE(view.approval_id), {});
        const result = await options.post(RESOLVE_ROUTE(view.approval_id), answer);
        renderTerminal(container, result.card || view, result.status || 'resolved');
        options.onResolved?.(result);
      } catch (error) {
        status.textContent = error.message || 'Could not save your choice. Please try again.';
        update();
      } finally {
        container.inert = false;
        container.removeAttribute('aria-busy');
      }
    };
  }

  async function requestJson(url, body) {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = payload && payload.detail ? payload.detail : response.statusText;
      const error = new Error(typeof detail === 'string' ? detail : 'Approval decision failed');
      error.status = response.status;
      error.body = payload;
      throw error;
    }
    return payload;
  }

  function acknowledge(card) {
    const view = scheduleCardView(card);
    if (!view.approval_id) return Promise.reject(new Error('card has no approval id'));
    return requestJson(ACK_ROUTE(view.approval_id), {});
  }

  function resolve(card, choice, include) {
    const view = scheduleCardView(card);
    if (!view.approval_id) return Promise.reject(new Error('card has no approval id'));
    const offered = view.choices.some((item) => item.value === choice);
    if (!offered) return Promise.reject(new Error('that choice is not offered on this card'));
    // A batched allow must name its jobs. An empty selection is "keep none",
    // never "all": answer the card's explicit Deny instead (the server refuses
    // an empty allow either way).
    let answer = choice;
    let kept = null;
    if (view.jobs.length && choice !== 'deny') {
      kept = (Array.isArray(include) ? include : [])
        .map((value) => Number(value))
        .filter((value, index, all) => Number.isInteger(value) && all.indexOf(value) === index)
        .sort((a, b) => a - b);
      if (!kept.length) {
        answer = 'deny';
        kept = null;
      }
    }
    // A web button carries no free text. Ask for a bounded reason when the
    // human denies, and record the gap explicitly if the prompt is dismissed.
    let denyReason = null;
    if (answer === 'deny' && typeof window !== 'undefined' && typeof window.prompt === 'function') {
      try {
        const supplied = window.prompt('Reason for denying this schedule (optional, max 500 characters):');
        const trimmed = supplied == null ? '' : String(supplied).trim().slice(0, 500);
        denyReason = trimmed || 'no reason supplied';
      } catch (_) {
        denyReason = null;  // a shell without prompts still records the gap
      }
    }
    // Only the digest displayed by this renderer is sent back. The server
    // compares it to the durable row and refuses a stale card.
    return requestJson(RESOLVE_ROUTE(view.approval_id), {
      choice: answer,
      confirm_proposal_digest: view.proposal_digest,
      ...(kept ? { include: kept } : {}),
      ...(denyReason ? { deny_reason: denyReason } : {}),
    });
  }

  // Presentation receipt first, decision second. The server still owns every
  // check: this only orders the two calls a human-facing client must make.
  async function acknowledgeThenResolve(card, choice, include) {
    await acknowledge(card);
    return resolve(card, choice, include);
  }

  // A decided card keeps its kind and full literal text. This replaces the
  // live card in place; nothing here decides anything.
  function renderTerminal(container, card, status = null) {
    const view = scheduleCardView(card);
    container.replaceChildren();
    const title = document.createElement('h3');
    title.className = 'approval-card__title';
    title.textContent = view.title;
    container.appendChild(title);
    const body = document.createElement('pre');
    body.className = 'approval-card__body';
    body.textContent = view.body;
    container.appendChild(body);
    if (view.deny_reason) {
      const reason = document.createElement('p');
      reason.className = 'approval-card__deny-reason';
      reason.textContent = `reason: ${view.deny_reason}`;
      container.appendChild(reason);
    }
    if (view.jobs.length) {
      // A decided batch keeps each job's own outcome visible; the verdict
      // below summarizes the card, never the individual rows.
      const list = document.createElement('div');
      list.className = 'approval-card__jobs';
      view.jobs.forEach((job) => {
        const line = document.createElement('p');
        line.className = 'approval-card__job';
        line.textContent = `${job.index}. ${job.name}${job.summary ? ` \u2014 ${job.summary}` : ''} (${job.status})`;
        list.appendChild(line);
      });
      container.appendChild(list);
    }
    const verdict = document.createElement('p');
    verdict.className = 'approval-card__terminal';
    const state = String(status || view.status || '');
    const label = state === 'approved' ? '✅ approved'
      : state === 'expired' ? '⌛ expired'
        : state === 'resolved' ? 'decision recorded' : '⛔ denied';
    verdict.textContent = `${label} · ${view.outcome || state}`;
    if (container.classList.contains('schedule-consent')) {
      verdict.textContent = view.outcome || (state === 'approved' ? 'Approved' :
        state === 'denied' ? 'Declined' : state === 'expired' ? 'Expired' : 'No longer pending');
    }
    container.appendChild(verdict);
    return view;
  }

  window.LEO_APPROVALS = Object.freeze({
    scheduleCardView,
    renderCard,
    renderTerminal,
    acknowledge,
    acknowledgeThenResolve,
    resolve,
    paginateText,
    ACK_ROUTE,
    RESOLVE_ROUTE,
    BODY_PAGE_CHARS,
  });
})();
