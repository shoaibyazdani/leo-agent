/* Chat view: conversation sidebar + streaming thread + composer.
 *
 * Data flow:
 *   sidebar     GET /conversations, GET /conversations/{id}
 *   turn        POST /chat/stream (SSE), POST /conversations/{id}/stop
 *   composer    GET /commands, POST /attachments
 *   approvals   GET /approvals, POST /approvals/{id}/resolve
 *
 * Stream rules (docs/desktop/CONTRACT.md):
 *   - seq is per run: dedupe on (run_id, seq).
 *   - run.started supersedes the previous run; seal its panels.
 *   - message.finished with status !== "completed" or pending tool calls is
 *     INCOMPLETE, never success.
 *   - the stream ends with run.finished.
 *
 * Only model output is assigned as HTML, and only through renderMarkdownLite
 * (which escapes first). Every other server string goes through textContent.
 * Sandboxed Electron renderer: no node APIs.
 */

import { get, post, streamSSE, isAbortError } from '../lib/api.js';
import {
  renderMarkdownLite,
  relativeTime,
  statusTone,
  truncate,
  formatBytes,
  formatCount,
} from '../lib/format.js';
import { createToasts } from '../lib/store.js';
import { icon } from '../icons.js';

/** Per-mount CSS, injected once (a second mount reuses the same link). */
const CSS_HREF = new URL('./chat.css', import.meta.url).href;

function ensureStyles() {
  if (document.querySelector('link[data-view-style="chat"]')) return;
  const link = document.createElement('link');
  link.rel = 'stylesheet';
  link.href = CSS_HREF;
  link.dataset.viewStyle = 'chat';
  document.head.appendChild(link);
}

/** Starter prompts for an empty conversation. */
const SUGGESTIONS = [
  'What can you help me with?',
  'Summarize what is waiting in my approvals.',
  'Check system health and recent events.',
  'Explain how you decide when to use a tool.',
];

const STATUS_LABELS = {
  thinking: 'Thinking…',
  tool: 'Calling a tool…',
  responding: 'Responding…',
  cancelled: 'Cancelled',
};

/** Element factory: string children become text nodes, never HTML. */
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
  const span = el('span', { class: 'cv-icon', 'aria-hidden': 'true' });
  try {
    span.appendChild(icon(name));
  } catch {
    /* unknown icon name: leave it empty */
  }
  return span;
}

/** Map a semantic tone to the shared badge modifier. */
function badgeModifier(tone) {
  return {
    success: 'badge--success',
    warning: 'badge--warning',
    danger: 'badge--danger',
    info: 'badge--info',
  }[tone] || '';
}

/** FastAPI detail may be a string, a validation array or an object. */
function detailText(detail) {
  if (typeof detail === 'string') return detail.trim();
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    if (msgs.length) return msgs.join('; ');
  }
  if (detail && typeof detail === 'object') {
    if (typeof detail.message === 'string' && detail.message.trim()) return detail.message.trim();
    if (typeof detail.decline_message === 'string' && detail.decline_message.trim()) {
      return detail.decline_message.trim();
    }
  }
  return '';
}

/** Render any tool/result value as readable text (never HTML). */
function toText(value) {
  if (value === null || value === undefined) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** Count pending tool calls from the several shapes the API may send. */
function pendingCount(value) {
  if (Array.isArray(value)) return value.length;
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (value === true) return 1;
  return 0;
}

// Mirrors the server limit (leo/integrations/attachments.py MAX_BYTES) so an
// oversized file is skipped before it is read into memory.
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

/** FileReader -> base64 (the data-URL prefix is stripped). */
function readFileBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = String(reader.result || '');
      const comma = result.indexOf(',');
      resolve({
        data: comma >= 0 ? result.slice(comma + 1) : result,
        mime: file.type || (result.slice(5, result.indexOf(';')) || 'application/octet-stream'),
      });
    };
    reader.onerror = () => reject(reader.error || new Error('Could not read the file.'));
    reader.readAsDataURL(file);
  });
}

export function mount(container) {
  ensureStyles();

  let disposed = false;
  let controller = null; // in-flight list / history / commands request
  let stream = null; // current streamSSE handle
  let streaming = false;
  let activeConversationId = null;
  let run = null; // { id, seen:Set<seq> } for the live run
  let lastTurn = null; // { text, attachmentIds } for retry
  let commands = []; // slash-command catalog
  let paletteIndex = 0;
  let paletteMatches = [];
  let attached = []; // [{ id, name, mime, size }]
  let stickToBottom = true;
  let saveTimer = null; // debounce for the conversation-id hint

  const root = el('div', { class: 'chat-view' });

  const toastRegion = el('div', { class: 'toast-stack' });
  const toasts = createToasts(toastRegion);

  // ---- conversation sidebar -------------------------------------------------
  const newChatButton = el(
    'button',
    { class: 'btn btn--primary cv-new', type: 'button' },
    iconSpan('plus'),
    'New chat',
  );
  const convList = el('nav', { class: 'cv-convs', 'aria-label': 'Conversations' });
  const convStatus = el('p', { class: 'cv-convs__status', role: 'status', 'aria-live': 'polite' });

  const sidebar = el(
    'aside',
    { class: 'cv-sidebar glass--thin' },
    el('div', { class: 'cv-sidebar__head' }, newChatButton),
    convStatus,
    convList,
  );

  // ---- thread ----------------------------------------------------------------
  const thread = el('div', {
    class: 'cv-thread scroll',
    role: 'log',
    'aria-live': 'polite',
    'aria-label': 'Conversation',
  });

  const runStatus = el('div', { class: 'cv-run-status', role: 'status', 'aria-live': 'polite', hidden: true });

  // ---- composer ----------------------------------------------------------------
  const textarea = el('textarea', {
    class: 'cv-composer__input field',
    rows: '1',
    placeholder: 'Message LEO…  (Enter to send, Shift+Enter for a new line)',
    'aria-label': 'Message',
    'aria-autocomplete': 'list',
    'aria-controls': 'cv-palette',
    'aria-expanded': 'false',
  });

  const attachButton = el(
    'button',
    { class: 'icon-btn cv-attach', type: 'button', 'aria-label': 'Attach files', title: 'Attach files' },
    iconSpan('paperclip'),
  );
  const fileInput = el('input', {
    type: 'file',
    multiple: true,
    hidden: true,
    'aria-hidden': 'true',
    tabindex: '-1',
  });

  const chips = el('div', { class: 'cv-chips', 'aria-label': 'Attached files' });

  const sendButton = el(
    'button',
    { class: 'btn btn--primary cv-send', type: 'button', 'aria-label': 'Send message' },
    iconSpan('send'),
    el('span', { class: 'cv-send__label', text: 'Send' }),
  );

  const palette = el('div', {
    class: 'cv-palette glass--sheet',
    id: 'cv-palette',
    role: 'listbox',
    'aria-label': 'Slash commands',
    hidden: true,
  });

  const composerHint = el('p', { class: 'cv-composer__hint' },
    el('span', { class: 'kbd', text: 'Enter' }), ' send',
    el('span', { class: 'cv-hint-sep', text: '·' }),
    el('span', { class: 'kbd', text: 'Shift+Enter' }), ' new line',
    el('span', { class: 'cv-hint-sep', text: '·' }),
    el('span', { class: 'kbd', text: '/' }), ' commands',
  );

  const composer = el(
    'div',
    { class: 'cv-composer glass' },
    chips,
    el('div', { class: 'cv-composer__row' },
      attachButton,
      fileInput,
      textarea,
      sendButton),
    el('div', { class: 'cv-composer__foot' }, composerHint),
    palette,
  );

  const main = el(
    'section',
    { class: 'cv-main' },
    thread,
    runStatus,
    composer,
  );

  root.append(sidebar, main);
  container.replaceChildren(root, toastRegion);

  // ---- scrolling -------------------------------------------------------------
  function scrollToBottom(force = false) {
    if (!force && !stickToBottom) return;
    thread.scrollTop = thread.scrollHeight;
  }
  thread.addEventListener('scroll', () => {
    const distance = thread.scrollHeight - thread.scrollTop - thread.clientHeight;
    stickToBottom = distance < 48;
  });

  // ---- thread primitives -----------------------------------------------------
  function messageNode({ role, content = '', meta = '', time = '', streaming: live = false }) {
    const msg = el('article', { class: `cv-msg cv-msg--${role}` });
    const head = el('div', { class: 'cv-msg__head' });
    head.append(el('span', { class: 'cv-msg__role', text: role === 'user' ? 'You' : 'LEO' }));
    const metaEl = el('span', { class: 'cv-msg__meta' });
    if (meta) metaEl.textContent = meta;
    if (time) {
      metaEl.append(el('span', { class: 'cv-msg__time', text: time }));
    }
    head.append(metaEl);
    const contentEl = el('div', { class: 'cv-msg__content' });
    contentEl.innerHTML = renderMarkdownLite(content); // escaped-safe
    if (live) contentEl.classList.add('is-streaming');
    msg.append(head, contentEl);
    return { msg, contentEl, metaEl };
  }

  function noticeNode(text, { kind = 'info', retry = null } = {}) {
    const tone = statusTone(kind) || kind;
    const box = el('div', { class: `cv-notice cv-notice--${tone}`, role: kind === 'danger' ? 'alert' : 'status' });
    box.append(iconSpan(kind === 'danger' ? 'alert' : 'info'), el('span', { class: 'cv-notice__text', text: String(text ?? '') }));
    if (retry) {
      const button = el('button', { class: 'btn btn--secondary cv-notice__action', type: 'button' }, 'Retry');
      button.addEventListener('click', () => retry());
      box.append(button);
    }
    return box;
  }

  function reasoningPanel() {
    const details = el('details', { class: 'cv-reasoning' });
    const summary = el('summary', { class: 'cv-reasoning__toggle' },
      iconSpan('sparkle'),
      el('span', { class: 'cv-reasoning__label', text: 'Reasoning' }),
      el('span', { class: 'cv-reasoning__state', text: 'streaming' }));
    const body = el('pre', { class: 'cv-reasoning__body' });
    details.append(summary, body);
    return { details, body, state: summary.querySelector('.cv-reasoning__state') };
  }

  function toolRow({ name, risk, args, toolCallId }) {
    const row = el('details', { class: 'cv-tool', 'data-tool-call-id': toolCallId || '' });
    const summary = el('summary', { class: 'cv-tool__summary' });
    const tone = statusTone(risk) || 'neutral';
    summary.append(
      iconSpan('tools'),
      el('span', { class: 'cv-tool__name', text: String(name || 'tool') }),
      risk ? el('span', { class: `badge ${badgeModifier(tone)}`, text: String(risk) }) : null,
      el('span', { class: 'cv-tool__status badge badge--info', text: 'running' }),
    );
    const argsBody = el('pre', { class: 'cv-tool__body' });
    argsBody.textContent = args === undefined || args === null || args === '' ? '(no arguments)' : toText(args);
    const resultBody = el('pre', { class: 'cv-tool__body cv-tool__result', hidden: true });
    row.append(summary, el('div', { class: 'cv-tool__label', text: 'Arguments' }), argsBody,
      el('div', { class: 'cv-tool__label', text: 'Result', hidden: true }), resultBody);
    return { row, status: summary.querySelector('.cv-tool__status'), resultBody, resultLabel: row.querySelectorAll('.cv-tool__label')[1] };
  }

  function setToolFinished(tool, { success, isError, result, blocked = false }) {
    const failed = Boolean(isError) || success === false;
    const state = blocked ? 'blocked' : failed ? 'failed' : 'done';
    tool.status.textContent = state;
    tool.status.className = `cv-tool__status badge ${badgeModifier(
      state === 'done' ? 'success' : state === 'blocked' ? 'warning' : 'danger',
    )}`;
    tool.row.dataset.state = state;
    if (!tool.row.open) tool.row.open = failed; // failures open themselves
    if (result !== undefined) {
      tool.resultBody.textContent = toText(result) || '(no output)';
      tool.resultBody.hidden = false;
      tool.resultLabel.hidden = false;
    }
  }

  /** Inline approval card. Decisions fetch the row, then resolve it. */
  function approvalCard({ approval_id, name, reason }) {
    const id = String(approval_id || '');
    const card = el('div', { class: 'cv-approval', role: 'group', 'aria-label': 'Approval required', 'data-approval-id': id });
    const head = el('div', { class: 'cv-approval__head' },
      iconSpan('approvals'),
      el('span', { class: 'cv-approval__title', text: 'Approval required' }),
      el('span', { class: 'badge badge--warning', text: 'blocked' }));
    const body = el('p', { class: 'cv-approval__body', text: String(reason || 'A tool call needs your decision.') });
    const meta = el('p', { class: 'cv-approval__meta' });
    meta.textContent = [name ? `tool ${name}` : '', id ? `approval ${id}` : ''].filter(Boolean).join(' · ');
    const actions = el('div', { class: 'cv-approval__actions' },
      el('button', { class: 'btn btn--secondary', type: 'button', disabled: true }, 'Approve'),
      el('button', { class: 'btn btn--danger', type: 'button', disabled: true }, 'Deny'));
    const note = el('p', { class: 'cv-approval__note', role: 'status' });
    card.append(head, body, meta, actions, note);

    const [approve, deny] = actions.children;
    const setResolved = (label, tone) => {
      card.dataset.state = tone;
      actions.remove();
      note.textContent = label;
      note.className = `cv-approval__note cv-approval__note--${tone}`;
    };

    const decide = async (approved) => {
      approve.disabled = true;
      deny.disabled = true;
      note.textContent = 'Loading the approval…';
      let row;
      let projection = null; // the server card view, not the DOM node
      try {
        const payload = await get('/approvals');
        const rows = Array.isArray(payload?.approvals) ? payload.approvals : [];
        const cards = Array.isArray(payload?.cards) ? payload.cards : [];
        row = rows.find((r) => String(r?.id ?? r?.approval_id ?? '') === id);
        projection = cards.find((c) => String(c?.approval_id ?? c?.id ?? '') === id) || null;
        if (!row && !projection) throw new Error('This approval is no longer pending.');
      } catch (err) {
        note.textContent = err?.message || 'Could not load the approval.';
        approve.disabled = false;
        deny.disabled = false;
        return;
      }
      // The buttons were built disabled (nothing is decided before the row is
      // known); now that it is loaded, a schedule card swaps them out and a
      // command card must be usable.
      approve.disabled = false;
      deny.disabled = false;
      // A schedule card is a digest-bound CHOICE SET, not a boolean: never
      // guess which choice an Approve click means. Present every frozen
      // choice and let the operator pick one explicitly. The frozen choices
      // and the proposal digest live on the card projection, not the raw row.
      if (String(row?.kind || projection?.kind || '').toLowerCase().includes('schedule')) {
        presentScheduleChoices(row, projection);
        return;
      }
      try {
        await post(`/approvals/${encodeURIComponent(id)}/resolve`, {
          approved,
          confirm_action: String(row?.action ?? ''),
        });
        setResolved(approved ? 'Approved' : 'Denied', approved ? 'approved' : 'denied');
        toasts.show(approved ? 'Approval approved.' : 'Approval denied.', {
          kind: approved ? 'success' : 'info',
        });
      } catch (err) {
        note.textContent = detailText(err?.detail) || err?.message || 'The decision was not recorded.';
        approve.disabled = false;
        deny.disabled = false;
      }
    };

    /** Replace Approve/Deny with the card's own choices (value + label). */
    function presentScheduleChoices(row, projection) {
      // The card projection owns the frozen choice set and digest; the raw row
      // only has a JSON string (and maybe no digest at all).
      const raw = projection?.choices ?? row?.choices;
      const choices = (Array.isArray(raw) ? raw : [])
        .map((c) => (typeof c === 'string' ? { value: c, label: c } : c))
        .filter((c) => c && c.value);
      const digest = String(projection?.proposal_digest ?? row?.proposal_digest ?? row?.digest ?? '');
      actions.replaceChildren();
      if (!choices.length) {
        note.textContent = 'This card has no choices to offer. Refresh approvals.';
        return;
      }
      if (!digest) {
        // Without the digest the server cannot bind the decision to what was
        // displayed; refuse rather than send a decision it would reject.
        note.textContent = 'This card did not include the proposal digest, so it cannot be decided here.';
        return;
      }
      note.textContent = 'Choose how to handle this schedule proposal:';
      const reason = el('input', {
        class: 'field cv-approval__reason',
        type: 'text',
        placeholder: 'Optional reason (recorded with the decision)',
        'aria-label': 'Optional reason',
      });
      for (const choice of choices) {
        const button = el('button', {
          class: `btn ${badgeLike(choice.value) ? 'btn--danger' : 'btn--secondary'}`,
          type: 'button',
          text: String(choice.label || choice.value),
        });
        let acked = false;
        button.addEventListener('click', async () => {
          for (const b of actions.querySelectorAll('button')) b.disabled = true;
          note.textContent = 'Recording your decision…';
          try {
            // Presentation receipt first: a schedule resolve requires the card
            // to have been shown. Ack grants nothing, so its failure is not fatal -
            // the resolve reports the real problem if presentation is missing.
            if (!acked && !(projection?.shown_at || projection?.presented_at)) {
              await post(`/approvals/${encodeURIComponent(id)}/ack`, {}).catch(() => {});
              acked = true; // a retry must not ack again
            }
            const body = { choice: String(choice.value), confirm_proposal_digest: digest };
            if (reason.value.trim()) body.deny_reason = reason.value.trim();
            await post(`/approvals/${encodeURIComponent(id)}/resolve`, body);
            setResolved(`Recorded: ${choice.label || choice.value}`, 'approved');
            toasts.show('Decision recorded.', { kind: 'success' });
          } catch (err) {
            note.textContent = detailText(err?.detail) || err?.message || 'The decision was not recorded.';
            for (const b of actions.querySelectorAll('button')) b.disabled = false;
          }
        });
        actions.append(button);
      }
      actions.append(reason);
    }

    approve.addEventListener('click', () => void decide(true));
    deny.addEventListener('click', () => void decide(false));
    return card;
  }

  /** A deny-shaped choice gets the destructive button style. */
  function badgeLike(value) {
    return /deny|decline|reject|cancel/i.test(String(value));
  }

  // ---- empty / error thread states ------------------------------------------
  function showThreadEmpty() {
    const box = el('div', { class: 'cv-empty' });
    box.append(
      el('div', { class: 'cv-empty__icon' }, iconSpan('chat')),
      el('h2', { class: 'cv-empty__title', text: 'How can I help?' }),
      el('p', { class: 'cv-empty__hint', text: 'Start a conversation, or pick one below.' }),
    );
    const list = el('div', { class: 'cv-suggestions' });
    for (const text of SUGGESTIONS) {
      const chip = el('button', { class: 'btn btn--secondary cv-suggestion', type: 'button' }, text);
      chip.addEventListener('click', () => {
        textarea.value = text;
        autoGrow();
        updateSendState();
        textarea.focus();
      });
      list.append(chip);
    }
    box.append(list);
    thread.replaceChildren(box);
  }

  function showThreadError(message, retry) {
    thread.replaceChildren(
      el('div', { class: 'empty cv-thread-error', role: 'alert' },
        el('div', { class: 'empty__icon' }, iconSpan('alert')),
        el('span', { class: 'empty__title', text: 'This conversation could not load' }),
        el('span', { class: 'empty__hint', text: message }),
        (() => {
          const button = el('button', { class: 'btn btn--secondary', type: 'button' }, 'Retry');
          button.addEventListener('click', () => retry());
          return button;
        })()),
    );
  }

  // ---- conversation sidebar -------------------------------------------------
  function conversationRow(row) {
    const id = String(row?.id ?? '');
    const button = el('button', {
      class: 'cv-conv row',
      type: 'button',
      'aria-selected': String(id === activeConversationId),
      'data-id': id,
    });
    const body = el('span', { class: 'cv-conv__body' });
    body.append(
      el('span', { class: 'cv-conv__title', text: truncate(row?.title || row?.subject || 'Untitled conversation', 48) }),
      el('span', { class: 'cv-conv__preview', text: truncate(row?.preview || '', 64) }),
    );
    const meta = el('span', { class: 'cv-conv__meta' },
      el('span', { text: relativeTime(row?.updated_at || row?.created_at) }),
      Number(row?.message_count) ? el('span', { class: 'cv-conv__count', text: String(row.message_count) }) : null,
    );
    button.append(body, meta);
    button.addEventListener('click', () => void selectConversation(id));
    return button;
  }

  function renderConversations(rows) {
    convList.replaceChildren();
    if (!rows.length) {
      convStatus.textContent = '';
      convList.append(el('p', { class: 'cv-convs__empty', text: 'No conversations yet.' }));
      return;
    }
    convStatus.textContent = `${rows.length} conversation${rows.length === 1 ? '' : 's'}`;
    for (const row of rows) convList.append(conversationRow(row));
  }

  function markActiveRow() {
    for (const node of convList.querySelectorAll('.cv-conv')) {
      node.setAttribute('aria-selected', String(node.dataset.id === activeConversationId));
    }
  }

  async function loadConversations() {
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    convStatus.textContent = 'Loading…';
    try {
      const payload = await get('/conversations', { signal });
      if (disposed || signal.aborted) return;
      const rows = Array.isArray(payload?.conversations) ? payload.conversations : [];
      renderConversations(rows);
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      convStatus.textContent = '';
      convList.replaceChildren(
        el('div', { class: 'cv-convs__error', role: 'alert' },
          el('span', { text: err?.message || 'Conversations could not load.' }),
          (() => {
            const retry = el('button', { class: 'btn btn--plain', type: 'button' }, 'Retry');
            retry.addEventListener('click', () => void loadConversations());
            return retry;
          })()),
      );
    }
  }

  // ---- history ---------------------------------------------------------------
  function renderHistory(payload) {
    thread.replaceChildren();
    const messages = Array.isArray(payload?.messages) ? payload.messages : [];
    if (!messages.length) {
      showThreadEmpty();
      return;
    }
    let incomplete = false;
    for (const message of messages) {
      const role = String(message?.role || '');
      const time = message?.created_at ? relativeTime(message.created_at) : '';
      if (role === 'user') {
        thread.append(messageNode({ role: 'user', content: String(message.content ?? ''), time }).msg);
      } else if (role === 'assistant') {
        const meta = [message?.metadata?.provider, message?.metadata?.model].filter(Boolean).join(' / ');
        const pending = pendingCount(message?.metadata?.tool_calls_pending);
        if (message?.metadata?.run_status === 'incomplete' || pending) incomplete = true;
        thread.append(messageNode({ role: 'assistant', content: String(message.content ?? ''), meta, time }).msg);
      } else if (role === 'tool') {
        let parsed = {};
        try {
          parsed = JSON.parse(message.content || '{}');
        } catch {
          parsed = {};
        }
        const tool = toolRow({
          name: message?.metadata?.name || parsed?.name || 'tool',
          risk: '',
          args: message?.metadata?.arguments ?? parsed?.arguments,
          toolCallId: message?.metadata?.tool_call_id,
        });
        const blocked = Boolean(parsed?.approval_required);
        const failed = blocked || Boolean(parsed?.error) || parsed?.success === false;
        const result = parsed?.result !== undefined ? parsed.result
          : parsed?.output !== undefined ? parsed.output : message.content;
        setToolFinished(tool, { success: !failed, isError: failed, result, blocked });
        thread.append(tool.row);
      }
    }
    if (incomplete) {
      // A stored turn that never completed is marked as such, never as success.
      thread.append(noticeNode('This conversation contains an incomplete turn.', { kind: 'warning' }));
    }
    scrollToBottom(true);
  }

  async function selectConversation(id) {
    if (streaming) {
      toasts.show('Stop the current turn before switching conversations.', { kind: 'warning' });
      return;
    }
    activeConversationId = id || null;
    markActiveRow();
    thread.replaceChildren();
    if (!id) {
      showThreadEmpty();
      return;
    }
    controller?.abort();
    controller = new AbortController();
    const { signal } = controller;
    thread.append(el('div', { class: 'cv-loading' },
      el('div', { class: 'skeleton skeleton--text' }),
      el('div', { class: 'skeleton skeleton--text' }),
      el('div', { class: 'skeleton skeleton--text cv-loading__short' })));
    try {
      const payload = await get(`/conversations/${encodeURIComponent(id)}`, { signal });
      if (disposed || signal.aborted || activeConversationId !== id) return;
      renderHistory(payload);
    } catch (err) {
      if (isAbortError(err) || signal.aborted || disposed) return;
      showThreadError(err?.message || 'The conversation did not load.', () => void selectConversation(id));
    }
  }

  // ---- live run ----------------------------------------------------------------
  // One run owns: the assistant bubble (answer + reasoning), tool rows by
  // tool_call_id, and the turn-level status line. A new run.started seals the
  // old run's panels before a fresh run takes over.
  function sealRun(terminal) {
    if (!run) return;
    run.sealed = true;
    if (run.answerEl) run.answerEl.classList.remove('is-streaming');
    if (run.reasoning) {
      run.reasoning.details.open = false;
      run.reasoning.state.textContent = terminal || 'done';
    }
    for (const tool of run.tools.values()) {
      if (tool.status.textContent === 'running') setToolFinished(tool, { success: false, isError: false, result: undefined });
    }
  }

  function startRun(event) {
    if (run && !run.sealed) sealRun('superseded');
    run = {
      id: String(event?.run_id ?? ''),
      seen: new Set(),
      answerEl: null,
      answerBuffer: '',
      renderQueued: false,
      reasoning: null,
      reasoningBuffer: '',
      tools: new Map(),
      finished: false,
    };
    if (event?.conversation_id) {
      activeConversationId = String(event.conversation_id);
      markActiveRow();
      scheduleConversationSave();
    }
  }

  /** Lazily create the assistant bubble for this run. */
  function ensureAnswer() {
    if (!run) startRun({});
    if (run.answerEl && !run.sealed) return run.answerEl;
    const node = messageNode({ role: 'assistant', content: '', streaming: true });
    run.answerEl = node.contentEl;
    run.answerEl.classList.add('is-streaming');
    run.msg = node.msg;
    run.metaEl = node.metaEl;
    thread.append(node.msg);
    scrollToBottom();
    return run.answerEl;
  }

  function queueAnswerRender() {
    if (!run || run.renderQueued) return;
    run.renderQueued = true;
    // Capture THIS run: if a new run starts before the frame fires, the
    // callback must render the captured run's buffer, not the new one's.
    const target = run;
    // Coalesce token deltas into one markdown render per frame.
    requestAnimationFrame(() => {
      target.renderQueued = false;
      if (target.answerEl) target.answerEl.innerHTML = renderMarkdownLite(target.answerBuffer);
      scrollToBottom();
    });
  }

  function appendAnswer(delta) {
    if (typeof delta !== 'string' || !delta || (run && run.sealed)) return;
    ensureAnswer();
    run.answerBuffer += delta;
    queueAnswerRender();
  }

  function ensureReasoning() {
    if (!run) startRun({});
    // A sealed run's panel is done: later deltas open a panel for the new run.
    if (run.reasoning && !run.sealed) return run.reasoning;
    const panel = reasoningPanel();
    panel.details.open = true;
    // The reasoning panel sits ABOVE the answer and is never the answer.
    const anchor = run.msg || null;
    if (anchor && anchor.parentNode === thread) thread.insertBefore(panel.details, anchor);
    else thread.append(panel.details);
    run.reasoning = panel;
    // The buffer belongs to the panel: a fresh panel starts empty, even on the
    // same (sealed) run object, so no previous segment's text is prepended.
    run.reasoningBuffer = '';
    scrollToBottom();
    return panel;
  }

  function appendReasoning(delta) {
    if (typeof delta !== 'string' || !delta) return;
    // A sealed run's trailing reasoning belongs to the next run's panel.
    if (run && run.sealed) run.reasoning = null;
    const panel = ensureReasoning();
    run.reasoningBuffer += delta;
    panel.body.textContent = run.reasoningBuffer; // reasoning is plain text
    scrollToBottom();
  }

  function setStatus(event) {
    const status = String(event?.status || '');
    if (status === 'cancelled') {
      setRunStatus('cancelled', STATUS_LABELS.cancelled);
      return;
    }
    const label = STATUS_LABELS[status] || status || 'Working…';
    const count = Number(event?.count);
    setRunStatus(status || 'working', Number.isFinite(count) && count > 0 ? `${label} (${count})` : label);
  }

  function setRunStatus(kind, text) {
    runStatus.hidden = false;
    runStatus.dataset.state = kind;
    runStatus.replaceChildren(
      el('span', { class: `status-dot ${kind === 'cancelled' ? 'status-dot--warning' : 'is-running'}` }),
      el('span', { text }),
    );
  }

  function clearRunStatus() {
    runStatus.hidden = true;
    runStatus.replaceChildren();
  }

  function startTool(event) {
    if (!run) startRun(event);
    const id = String(event?.tool_call_id ?? '');
    // A tool row belongs under the answer bubble of its run.
    const tool = toolRow({ name: event?.name, risk: event?.risk, args: event?.arguments, toolCallId: id });
    run.tools.set(id, tool);
    const anchor = run.msg && run.msg.parentNode === thread ? run.msg : null;
    if (anchor) anchor.after(tool.row);
    else thread.append(tool.row);
    scrollToBottom();
  }

  function finishTool(event) {
    if (!run) return;
    const id = String(event?.tool_call_id ?? '');
    let tool = run.tools.get(id);
    if (!tool) {
      // A tool.finished without a start (reconnect): show it as a completed row.
      tool = toolRow({ name: event?.name || 'tool', risk: '', args: undefined, toolCallId: id });
      run.tools.set(id, tool);
      thread.append(tool.row);
    }
    let blocked = false;
    try {
      const parsed = typeof event?.result === 'string' ? JSON.parse(event.result) : event?.result;
      blocked = Boolean(parsed && parsed.approval_required);
    } catch {
      blocked = false;
    }
    setToolFinished(tool, {
      success: event?.success,
      isError: event?.is_error,
      result: event?.result,
      blocked,
    });
    scrollToBottom();
  }

  function finishMessage(event) {
    if (!run) return;
    // The final content is authoritative for the answer bubble.
    if (typeof event?.content === 'string' && event.content) {
      run.answerBuffer = event.content;
    } else {
      // Nothing streamed: a turn with only tool calls still shows its bubble.
      ensureAnswer();
    }
    if (run.answerEl) {
      run.answerEl.innerHTML = renderMarkdownLite(run.answerBuffer);
      run.answerEl.classList.remove('is-streaming');
    }
    if (run.metaEl) {
      const meta = [];
      if (event?.provider) meta.push(String(event.provider));
      if (event?.model) meta.push(String(event.model));
      const usage = event?.usage || {};
      if (Number.isFinite(Number(usage.input_tokens)) || Number.isFinite(Number(usage.output_tokens))) {
        meta.push(`${formatCount(usage.input_tokens || 0)} in / ${formatCount(usage.output_tokens || 0)} out`);
      }
      if (Number(event?.memories_used) > 0) meta.push(`${formatCount(event.memories_used)} memor${Number(event.memories_used) === 1 ? 'y' : 'ies'}`);
      run.metaEl.textContent = meta.join(' · ');
    }
    // A reasoning panel is only claimed when the server says it was shown.
    if (event?.reasoning_seen && run.reasoning) {
      run.reasoning.state.textContent = event?.reasoning_display === false ? 'hidden' : 'done';
    }
    const pending = pendingCount(event?.tool_calls_pending);
    const status = String(event?.status || 'completed');
    if (status !== 'completed' || pending) {
      const detail = pending
        ? `${pending} tool call${pending === 1 ? '' : 's'} still pending`
        : `status: ${status}`;
      thread.append(noticeNode(`Incomplete turn — ${detail}.`, { kind: 'warning' }));
    }
    sealRun(status === 'completed' && !pending ? 'done' : 'incomplete');
  }

  function handleErrorEvent(event) {
    const message = String(event?.message || 'The run failed.');
    thread.append(noticeNode(message, { kind: 'danger', retry: lastTurn ? () => retryLastTurn() : null }));
    toasts.show(message, { kind: 'danger' });
    if (run) sealRun('failed');
  }

  function applyEvent(event) {
    const type = String(event?.type || '');
    if (!type) return;
    const runId = String(event?.run_id ?? '');
    const seq = event?.seq;
    // A run.started supersedes whatever was running, then becomes current.
    if (type === 'run.started') {
      startRun(event);
      if (seq !== undefined && run) run.seen.add(seq);
      setRunStatus('thinking', 'Starting…');
      return;
    }
    if (!run) startRun(event);
    // Dedupe by (run_id, seq): seq is per run, so a replayed run restarts.
    if (runId && run.id && runId !== run.id) startRun(event);
    if (seq !== undefined && seq !== null) {
      if (run.seen.has(seq)) return;
      run.seen.add(seq);
    }

    switch (type) {
      case 'status':
        setStatus(event);
        break;
      case 'message.delta':
        appendAnswer(event.delta);
        break;
      case 'thinking.delta':
        appendReasoning(event.delta);
        break;
      case 'thinking.state':
        if (run.reasoning) {
          run.reasoning.state.textContent = event?.final ? 'final' : event?.seen ? 'seen' : 'streaming';
        }
        break;
      case 'tool.started':
        startTool(event);
        break;
      case 'tool.finished':
        finishTool(event);
        break;
      case 'approval.required':
        thread.append(approvalCard(event));
        scrollToBottom();
        break;
      case 'message.finished':
        finishMessage(event);
        break;
      case 'error':
        handleErrorEvent(event);
        break;
      case 'run.finished':
        finishRun(event);
        break;
      default:
        // Unknown event types are ignored, never rendered as instructions.
        break;
    }
  }

  function finishRun(event) {
    if (run) {
      run.finished = true;
      sealRun(String(event?.status || 'done'));
    }
    // A cancelled turn already shows its notice (Stop appends one before the
    // stream closes), so run.finished only settles the status line here.
    clearRunStatus();
    endStream();
    void loadConversations();
  }

  // ---- send / stop ---------------------------------------------------------------
  async function send() {
    if (streaming || disposed) return;
    const text = textarea.value.trim();
    if (!text) return;
    replayTurn({ text, attachmentIds: attached.map((a) => a.id).filter(Boolean) });
  }

  /** Retry: resend the last turn even though the composer is now empty. */
  function retryLastTurn() {
    if (streaming || disposed || !lastTurn) return;
    replayTurn({ text: lastTurn.text, attachmentIds: [...lastTurn.attachmentIds] });
  }

  /** Shared by send and retry: echo the turn, then start the stream. */
  function replayTurn({ text, attachmentIds }) {
    hidePalette();
    stickToBottom = true;
    lastTurn = { text, attachmentIds: [...attachmentIds] };

    if (!activeConversationId) thread.replaceChildren();
    thread.append(messageNode({ role: 'user', content: text, time: 'just now' }).msg);

    textarea.value = '';
    autoGrow();
    attached = [];
    renderChips();
    updateSendState();
    clearRunStatus();

    beginStream({ text, attachmentIds });
    textarea.focus();
  }

  function beginStream({ text, attachmentIds }) {
    streaming = true;
    setStreamingUi(true);
    run = null;

    stream = streamSSE('/chat/stream', {
      message: text,
      channel: 'desktop',
      conversation_id: activeConversationId || undefined,
      attachment_ids: attachmentIds,
    }, {
      onEvent: (event) => applyEvent(event),
      onError: (err) => {
        if (isAbortError(err)) return;
        const status = Number(err?.status) || 0;
        if (status === 409) {
          thread.append(noticeNode(
            detailText(err?.detail) || 'A run is already active for this conversation. Wait for it to finish or stop it.',
            { kind: 'warning' },
          ));
        } else {
          thread.append(noticeNode(err?.message || 'The stream failed.', {
            kind: 'danger',
            retry: lastTurn ? () => retryLastTurn() : null,
          }));
          toasts.show(err?.message || 'The stream failed.', { kind: 'danger' });
        }
        clearRunStatus();
        endStream();
      },
      onDone: () => {
        // Defensive: a stream that closes without run.finished still unlocks.
        if (streaming) {
          if (run && !run.sealed) sealRun('ended');
          endStream();
        }
      },
    });
  }

  function endStream() {
    stream = null;
    streaming = false;
    run = null;
    setStreamingUi(false);
    textarea.focus();
  }

  async function stop() {
    if (!streaming) return;
    // Abort locally first: the reader stops, so no further deltas land. The
    // server-side stop then asks the turn itself to finish.
    stream?.abort();
    if (run && !run.sealed) sealRun('cancelled');
    thread.append(noticeNode('Turn cancelled.', { kind: 'warning' }));
    clearRunStatus();
    endStream();
    if (activeConversationId) {
      try {
        await post(`/conversations/${encodeURIComponent(activeConversationId)}/stop`, {});
      } catch (err) {
        toasts.show(err?.message || 'The stop request did not reach LEO.', { kind: 'warning' });
      }
    }
  }

  function setStreamingUi(on) {
    sendButton.classList.toggle('cv-send--stop', on);
    sendButton.setAttribute('aria-label', on ? 'Stop' : 'Send message');
    const label = sendButton.querySelector('.cv-send__label');
    if (label) label.textContent = on ? 'Stop' : 'Send';
    // The send icon becomes a stop square while a run is live.
    const iconHost = sendButton.querySelector('.cv-icon');
    if (iconHost) {
      iconHost.replaceChildren();
      try {
        iconHost.appendChild(icon(on ? 'stop' : 'send'));
      } catch {
        /* missing icon: the label still names the action */
      }
    }
  }

  // ---- composer: grow, enable, attachments ----------------------------------
  function autoGrow() {
    textarea.style.height = 'auto';
    // Cap the growth; past the cap the textarea scrolls instead.
    textarea.style.height = `${Math.min(textarea.scrollHeight, 200)}px`;
  }

  function updateSendState() {
    const ready = !streaming && textarea.value.trim().length > 0;
    sendButton.disabled = streaming ? false : !ready;
  }

  function renderChips() {
    chips.replaceChildren();
    chips.hidden = attached.length === 0;
    attached.forEach((file, index) => {
      const chip = el('span', { class: 'cv-chip' },
        iconSpan('paperclip'),
        el('span', { class: 'cv-chip__name', text: truncate(file.name || 'file', 28) }));
      if (Number.isFinite(Number(file.size))) {
        chip.append(el('span', { class: 'cv-chip__size', text: formatBytes(file.size) }));
      }
      const remove = el('button', {
        class: 'icon-btn cv-chip__remove',
        type: 'button',
        'aria-label': `Remove ${file.name || 'file'}`,
      }, el('span', { 'aria-hidden': 'true', text: '×' }));
      remove.addEventListener('click', () => {
        attached.splice(index, 1);
        renderChips();
      });
      chip.append(remove);
      chips.append(chip);
    });
  }

  async function handleFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    for (const file of files) {
      // Check size before reading: an oversized file would be fully read and
      // base64-encoded only to be rejected by the server's 10 MB limit.
      if (Number.isFinite(Number(file.size)) && Number(file.size) > MAX_ATTACHMENT_BYTES) {
        toasts.show(
          `${file.name || 'File'}: too large (max ${formatBytes(MAX_ATTACHMENT_BYTES)})`,
          { kind: 'warning' },
        );
        continue;
      }
      try {
        const { data, mime } = await readFileBase64(file);
        const record = await post('/attachments', {
          name: file.name || 'attachment',
          mime,
          data_base64: data,
          conversation_id: activeConversationId || undefined,
        });
        attached.push({
          id: String(record?.id || ''),
          name: String(record?.name || file.name || 'attachment'),
          mime: String(record?.mime || mime),
          size: Number(record?.size ?? file.size),
        });
      } catch (err) {
        toasts.show(`${file.name || 'File'}: ${err?.message || 'upload failed'}`, { kind: 'danger' });
      }
    }
    renderChips();
    textarea.focus();
  }

  // ---- slash-command palette ---------------------------------------------------
  function paletteQuery() {
    const value = textarea.value;
    // Only the first token, and only while it is a bare "/..." prefix.
    if (!value.startsWith('/') || /\s/.test(value)) return null;
    return value.slice(1).toLowerCase();
  }

  function updatePalette() {
    const query = paletteQuery();
    if (query === null) {
      hidePalette();
      return;
    }
    paletteMatches = commands
      .filter((c) => c && c.allowed_for_caller !== false)
      .filter((c) => {
        const name = String(c.name || '').toLowerCase();
        const aliases = Array.isArray(c.aliases) ? c.aliases.map((a) => String(a).toLowerCase()) : [];
        return !query || name.startsWith(query) || aliases.some((a) => a.startsWith(query));
      })
      .slice(0, 8);
    if (!paletteMatches.length) {
      hidePalette();
      return;
    }
    paletteIndex = Math.min(paletteIndex, paletteMatches.length - 1);
    renderPalette();
  }

  function renderPalette() {
    palette.hidden = false;
    textarea.setAttribute('aria-expanded', 'true');
    palette.replaceChildren();
    paletteMatches.forEach((command, index) => {
      const option = el('button', {
        class: 'cv-palette__item',
        type: 'button',
        role: 'option',
        id: `cv-palette-${index}`,
        'aria-selected': String(index === paletteIndex),
      });
      option.append(
        el('span', { class: 'cv-palette__name', text: `/${command.name}` }),
        el('span', { class: 'cv-palette__help', text: truncate(command.help || '', 64) }),
      );
      if (command.args_hint) option.append(el('span', { class: 'cv-palette__args', text: command.args_hint }));
      option.addEventListener('mousedown', (event) => {
        event.preventDefault(); // keep focus in the textarea
        chooseCommand(index);
      });
      palette.append(option);
    });
    palette.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }

  function hidePalette() {
    palette.hidden = true;
    palette.replaceChildren();
    paletteMatches = [];
    paletteIndex = 0;
    textarea.setAttribute('aria-expanded', 'false');
    textarea.removeAttribute('aria-activedescendant');
  }

  function chooseCommand(index) {
    const command = paletteMatches[index];
    if (!command) return;
    textarea.value = `/${command.name} `;
    hidePalette();
    autoGrow();
    updateSendState();
    textarea.focus();
  }

  async function loadCommands() {
    try {
      const payload = await get('/commands');
      commands = Array.isArray(payload?.commands) ? payload.commands : [];
    } catch {
      commands = []; // the palette is an enhancement; typing still works
    }
  }

  // ---- conversation id hint ------------------------------------------------------
  // The stream assigns the id, but it is only known after the first turn. Persist
  // the last active id so a reload resumes the same conversation.
  const CONVERSATION_KEY = 'leo_chat_conversation';
  function readSavedConversation() {
    try {
      return globalThis.localStorage?.getItem(CONVERSATION_KEY) || '';
    } catch {
      return '';
    }
  }
  function scheduleConversationSave() {
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      try {
        if (activeConversationId) globalThis.localStorage?.setItem(CONVERSATION_KEY, activeConversationId);
        else globalThis.localStorage?.removeItem(CONVERSATION_KEY);
      } catch {
        /* storage blocked: the view still works for this session */
      }
    }, 300);
  }

  // ---- wiring ------------------------------------------------------------------
  newChatButton.addEventListener('click', () => void selectConversation(null));

  sendButton.addEventListener('click', () => {
    if (streaming) void stop();
    else void send();
  });

  attachButton.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    void handleFiles(fileInput.files);
    fileInput.value = '';
  });

  textarea.addEventListener('input', () => {
    autoGrow();
    updateSendState();
    updatePalette();
  });

  textarea.addEventListener('keydown', (event) => {
    const paletteOpen = !palette.hidden;
    if (paletteOpen) {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        paletteIndex = (paletteIndex + 1) % paletteMatches.length;
        renderPalette();
        return;
      }
      if (event.key === 'ArrowUp') {
        event.preventDefault();
        paletteIndex = (paletteIndex - 1 + paletteMatches.length) % paletteMatches.length;
        renderPalette();
        return;
      }
      if (event.key === 'Enter' && !event.shiftKey && !event.metaKey && !event.ctrlKey) {
        event.preventDefault();
        chooseCommand(paletteIndex);
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        hidePalette();
        return;
      }
      if (event.key === 'Tab') {
        event.preventDefault();
        chooseCommand(paletteIndex);
        return;
      }
    }
    if (event.key === 'Enter') {
      // Enter sends; Shift+Enter is a newline; Cmd/Ctrl+Enter also sends.
      if (event.shiftKey) return;
      event.preventDefault();
      if (streaming) return;
      void send();
    }
  });

  // Drop files anywhere over the composer.
  composer.addEventListener('dragover', (event) => {
    event.preventDefault();
    composer.classList.add('is-dragover');
  });
  composer.addEventListener('dragleave', () => composer.classList.remove('is-dragover'));
  composer.addEventListener('drop', (event) => {
    event.preventDefault();
    composer.classList.remove('is-dragover');
    if (event.dataTransfer?.files?.length) void handleFiles(event.dataTransfer.files);
  });

  // ---- boot --------------------------------------------------------------------
  showThreadEmpty();
  autoGrow();
  updateSendState();
  renderChips();
  void loadCommands();
  void loadConversations().then(() => {
    const saved = readSavedConversation();
    if (saved) void selectConversation(saved);
  });
  textarea.focus();

  // ---- teardown ----------------------------------------------------------------
  return () => {
    disposed = true;
    stream?.abort();
    stream = null;
    streaming = false;
    // Seal the live bubble so a detached node never keeps the streaming caret.
    if (run) {
      for (const node of run.msg ? [run.msg] : []) {
        node.querySelector('.cv-msg__content.is-streaming')?.classList.remove('is-streaming');
      }
      run = null;
    }
    controller?.abort();
    controller = null;
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = null;
    root.remove();
    toastRegion.remove();
    // The CSS link is shared across mounts and intentionally left in place.
  };
}


