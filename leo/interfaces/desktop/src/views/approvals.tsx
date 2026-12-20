/* Approvals view: the human gate for high-risk actions.
 *
 *   GET  /approvals                  -> { approvals: [raw rows], cards: [...] }
 *   POST /approvals/{id}/resolve
 *     command kind:  { approved: bool, confirm_action: "<row.action>" }
 *     schedule kind: { choice, confirm_proposal_digest: "<card digest>",
 *                      deny_reason?, include? }
 *   POST /approvals/{id}/ack          (presentation receipt, see acknowledgeCard)
 *
 * The exact confirmation data is the contract: a command decision is a
 * two-step confirm that echoes the row's action, and a schedule decision echoes
 * the digest of the card that was displayed with the chosen frozen value. A
 * batched card's allow always names the kept 1-based jobs; an empty kept-job
 * allow is sent as an explicit deny. 409/403/404 are shown inline and the list is
 * refreshed: the server is the authority on what is still valid.
 *
 * One poll every 10s while the window is visible. A poll that changes nothing
 * does not touch the tree, so a half-typed deny reason and the focus stay put. */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ApiError, get, isAbortError, post } from '@/lib/api';
import { relativeTime, statusTone } from '@/lib/format';
import { Icon } from '@/lib/icons';
import { describeApproval } from '@/lib/activity';
import { Badge, ErrorState, SkeletonRows, ViewSection } from '@/shell/primitives';

/* -------------------------------------------------------------- types */

type ApprovalRow = {
  id: string | number;
  status?: string;
  kind?: string;
  action?: string;
  risk?: string;
  reason?: string;
  resource?: string;
  metadata?: string | Record<string, unknown>;
  created_at?: string;
};

type CardChoice = { value?: string; label?: string } | string;
type CardJob = { index: number; name?: string; summary?: string; status?: string };
type Card = {
  approval_id?: string | number;
  kind?: string;
  status?: string;
  card_revision?: number;
  title?: string;
  body?: string;
  choices?: CardChoice[];
  jobs?: CardJob[];
  proposal_digest?: string;
  deadline?: string;
  shown_at?: string;
  presented_at?: string;
};

type ApprovalPayload = { approvals?: ApprovalRow[]; cards?: Card[] };
type MessageKind = 'success' | 'info' | 'warning' | 'danger';
type Message = { kind: MessageKind; text: string };

const REFRESH_MS = 10_000;
const SCHEDULE_KINDS = new Set(['schedule_create', 'schedule_edit']);

/* -------------------------------------------------------- pure helpers */

/** Identity + mutable fields of each row and card, enough to tell whether a
 *  poll response differs from what is on screen. */
export function signatureOf(rows: ApprovalRow[], cards: Map<string, Card>): string {
  return JSON.stringify({
    rows: rows.map((row) => [row.id, row.status, row.kind, row.action, row.risk, row.reason, row.created_at]),
    cards: Array.from(cards.entries()).map(([id, card]) => [
      id,
      card.status,
      card.card_revision,
      card.proposal_digest,
      card.shown_at,
      (card.choices || []).map((choice) => (typeof choice === 'object' && choice ? choice.value : choice)),
    ]),
  });
}

/** The frozen (value, label) pairs of a card, as the server projected them. */
export function choicesOf(card: Card): { value: string; label: string }[] {
  return (Array.isArray(card.choices) ? card.choices : []).map((choice) => {
    const value = String((typeof choice === 'object' && choice ? choice.value : choice) ?? '');
    const label = String((typeof choice === 'object' && choice ? choice.label : '') || value);
    return { value, label };
  });
}

/** Default checked set for a batched card: every pending job (1-based index). */
export function defaultJobSelection(jobs: CardJob[]): Set<number> {
  return new Set(jobs.filter((job) => String(job.status || 'pending') === 'pending').map((job) => Number(job.index)));
}

/** What a choice button sends for a batched card.
 *
 *  An allow must name its kept jobs. An empty kept-job allow is never "all":
 *  it becomes the explicit deny. An unbatched card (`kept === undefined`) passes
 *  the choice through untouched; a deny keeps whatever selection was sent. */
export function answerFor(choice: string, kept?: number[]): { choice: string; include?: number[] } {
  if (Array.isArray(kept) && choice !== 'deny' && kept.length === 0) return { choice: 'deny' };
  return kept === undefined ? { choice } : { choice, include: kept };
}

/** The resolve body for a schedule decision. The include list is sent whenever
 *  one was selected (the API validates it against the card); the deny reason
 *  only rides a deny choice, trimmed and capped. */
export function scheduleBody(answer: { choice: string; include?: number[] }, digest: string, denyReason: string): Record<string, unknown> {
  const body: Record<string, unknown> = { choice: answer.choice, confirm_proposal_digest: digest };
  if (answer.include) body.include = answer.include;
  const reason = String(denyReason || '').trim().slice(0, 500);
  if (answer.choice === 'deny' && reason) body.deny_reason = reason;
  return body;
}

/** Checked indexes, ascending, for the include field. */
export function sortedSelection(selected: Set<number>): number[] {
  return Array.from(selected).sort((a, b) => a - b);
}

/** Status + detail of a failed resolve, plus the message shown inline. */
export function describeResolveError(err: unknown): { status: number; text: string } {
  const status = err instanceof ApiError ? err.status : Number((err as { status?: number })?.status) || 0;
  const detail = err instanceof ApiError ? err.detail : (err as { body?: { detail?: unknown } })?.body?.detail;
  let text = (err as { message?: string })?.message || 'The decision could not be recorded.';
  if (detail && typeof detail === 'object' && (detail as { decline_message?: unknown }).decline_message) {
    text = String((detail as { decline_message: unknown }).decline_message);
  }
  return { status, text };
}

/* ----------------------------------------------------------------- view */

export default function ApprovalsView() {
  const [approvals, setApprovals] = useState<ApprovalRow[]>([]);
  const [cards, setCards] = useState<Map<string, Card>>(new Map());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [confirmingId, setConfirmingId] = useState<string | null>(null);
  const [messages, setMessages] = useState<Map<string, Message>>(new Map());
  const [drafts, setDrafts] = useState<Map<string, string>>(new Map());
  const [jobs, setJobs] = useState<Map<string, Set<number>>>(new Map());
  // Relative times only move when the list is rebuilt; a quiet poll that
  // changed nothing leaves the cards (and their text) untouched.
  const [now, setNow] = useState(() => Date.now());

  // Refs for values an in-flight load must read at response time without
  // restarting the loader, and for a synchronous double-submit guard (state
  // updates only land on the next render).
  const alive = useRef(true);
  const loadSeq = useRef(0);
  const signature = useRef('');
  const busy = useRef<string | null>(null);

  const setMessage = useCallback((id: string, message: Message | null) => {
    setMessages((previous) => {
      const next = new Map(previous);
      if (message) next.set(id, message);
      else next.delete(id);
      return next;
    });
  }, []);

  // The request of the latest load; a newer load (or unmount) aborts it.
  const request = useRef<AbortController | null>(null);

  const load = useCallback(async ({ quiet = false }: { quiet?: boolean } = {}) => {
    const seq = ++loadSeq.current;
    const current = () => alive.current && seq === loadSeq.current;
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    if (!quiet) {
      setLoading(true);
      setError(null);
    }
    try {
      const payload = await get<ApprovalPayload>('/approvals', { signal: controller.signal });
      if (!current()) return;
      const nextApprovals = Array.isArray(payload?.approvals) ? payload.approvals : [];
      const nextCards = new Map<string, Card>(
        (Array.isArray(payload?.cards) ? payload.cards : [])
          .filter((card): card is Card & { approval_id: string | number } => Boolean(card && card.approval_id))
          .map((card) => [String(card.approval_id), card]),
      );
      const nextSignature = signatureOf(nextApprovals, nextCards);

      // A quiet poll that changed nothing must not touch state at all: every
      // setter below hands React a fresh Map, which is never Object.is-equal,
      // so running them would re-render (and could disturb focus) every ten
      // seconds for nothing. Relative times move on the next real rebuild.
      if (quiet && nextSignature === signature.current) return;
      signature.current = nextSignature;

      const live = new Set(nextApprovals.map((row) => String(row.id)));

      // Drop stale confirmations, messages and drafts for rows that no longer
      // exist - except 409/403 warnings, which stay as notes until dismissed.
      setConfirmingId((currentId) => (currentId && !live.has(currentId) ? null : currentId));
      setMessages((previous) => {
        const next = new Map(previous);
        for (const [id, message] of Array.from(next.entries())) {
          const keep = message.kind === 'warning' || message.kind === 'danger';
          if (!live.has(id) && !keep) next.delete(id);
        }
        return next;
      });
      setDrafts((previous) => {
        const next = new Map(previous);
        for (const id of Array.from(next.keys())) if (!live.has(id)) next.delete(id);
        return next;
      });
      // Seed each batched card's selection once (every pending job checked)
      // and prune rows that left. Done here, not during render, so a typed
      // reason or a box toggle survives an explicit refresh too.
      setJobs((previous) => {
        const next = new Map(previous);
        for (const id of Array.from(next.keys())) if (!live.has(id)) next.delete(id);
        for (const row of nextApprovals) {
          const id = String(row.id);
          const card = nextCards.get(id);
          const kind = String(row.kind || card?.kind || 'command');
          if (next.has(id) || !SCHEDULE_KINDS.has(kind) || !card) continue;
          if (Array.isArray(card.jobs) && card.jobs.length) next.set(id, defaultJobSelection(card.jobs));
        }
        return next;
      });

      setApprovals(nextApprovals);
      setCards(nextCards);
      setLoading(false);
      setError(null);
      setNow(Date.now());
    } catch (err) {
      if (!current() || isAbortError(err)) return;
      // A quiet refresh failure keeps the last good list; only a first load or
      // an explicit refresh replaces it with an error state.
      if (!quiet) {
        setLoading(false);
        setError(err instanceof Error ? err : new Error(String(err)));
      }
    }
  }, []);

  useEffect(() => {
    alive.current = true;
    void load();
    // Poll while mounted and visible; the interval is cleared on unmount and a
    // load already in flight is ignored by its sequence check afterwards.
    const timer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      void load({ quiet: true });
    }, REFRESH_MS);
    return () => {
      alive.current = false;
      loadSeq.current += 1;
      request.current?.abort();
      clearInterval(timer);
    };
  }, [load]);

  /* ------------------------------------------------------------- errors */

  // 409 means the row moved on (expired, already resolved) or the request
  // lacked confirmation data: show the server's message inline and refresh.
  const handleResolveError = useCallback(
    (id: string, err: unknown, onKeep: () => void) => {
      const { status, text } = describeResolveError(err);
      // Any failure means the pending confirm step is stale: leave it so the
      // card's message and buttons are visible again.
      setConfirmingId(null);
      if (status === 409) {
        setMessage(id, { kind: 'warning', text: `Needs attention: ${text}` });
        void load({ quiet: true });
      } else if (status === 403) {
        setMessage(id, { kind: 'danger', text: `Not allowed: ${text}` });
      } else if (status === 404) {
        setMessage(id, { kind: 'warning', text: 'This approval no longer exists. Refreshing.' });
        void load({ quiet: true });
      } else {
        setMessage(id, { kind: 'danger', text });
        onKeep();
      }
    },
    [load, setMessage],
  );

  /* --------------------------------------------------------- command rows */

  const resolveCommand = useCallback(
    async (row: ApprovalRow, approved: boolean) => {
      const id = String(row.id);
      if (busy.current) return;
      busy.current = id;
      setBusyId(id);
      setMessage(id, null);
      try {
        // confirm_action is the row's own action string - the server compares
        // it to the durable row and refuses a stale or blind client.
        await post(`/approvals/${encodeURIComponent(id)}/resolve`, {
          approved: approved === true,
          confirm_action: String(row.action || ''),
        });
        if (!alive.current) return;
        setConfirmingId(null);
        setMessage(id, { kind: approved ? 'success' : 'info', text: approved ? 'Command approved.' : 'Command denied.' });
      } catch (err) {
        if (!alive.current) return;
        handleResolveError(id, err, () => setConfirmingId(approved ? id : null));
      } finally {
        if (!alive.current) return;
        busy.current = null;
        setBusyId(null);
        void load({ quiet: true }); // show the outcome now; the refresh may drop the row
      }
    },
    [handleResolveError, load, setMessage],
  );

  /* -------------------------------------------------------- schedule rows */

  // Acknowledge is presentation only: it records that this surface displayed
  // the card (and sets shown_at if it was never shown), which a schedule
  // resolve requires. It never grants authority, so a failure here is not
  // fatal - resolve reports the real problem if presentation is still missing.
  const acknowledgeCard = useCallback(async (id: string, card: Card) => {
    if (card?.presented_at || card?.shown_at) return; // already presented
    try {
      await post(`/approvals/${encodeURIComponent(id)}/ack`, {});
    } catch {
      /* resolve will report the real problem if presentation is still missing */
    }
  }, []);

  const resolveSchedule = useCallback(
    async (row: ApprovalRow, card: Card, choice: string, denyReason: string, include?: number[]) => {
      const id = String(row.id);
      if (busy.current) return;
      const digest = String(card.proposal_digest || '');
      if (!digest) {
        setMessage(id, { kind: 'danger', text: 'This card has no proposal digest, so it cannot be decided here. Refresh and try again.' });
        return;
      }
      const answer = answerFor(choice, include);
      busy.current = id;
      setBusyId(id);
      setMessage(id, null);
      try {
        // Presentation receipt first, decision second: a resolve requires the
        // card to have been shown. Ack grants nothing; its failure is ignored.
        await acknowledgeCard(id, card);
        await post(`/approvals/${encodeURIComponent(id)}/resolve`, scheduleBody(answer, digest, denyReason));
        if (!alive.current) return;
        setMessage(id, {
          kind: answer.choice === 'deny' ? 'info' : 'success',
          text: answer.choice === 'deny' ? 'Schedule denied.' : 'Schedule approved.',
        });
      } catch (err) {
        if (!alive.current) return;
        handleResolveError(id, err, () => {});
      } finally {
        if (!alive.current) return;
        busy.current = null;
        setBusyId(null);
        void load({ quiet: true });
      }
    },
    [acknowledgeCard, handleResolveError, load, setMessage],
  );

  /* --------------------------------------------------------- interactions */

  const setDraft = useCallback((id: string, value: string) => {
    setDrafts((previous) => new Map(previous).set(id, value));
  }, []);

  const toggleJob = useCallback((id: string, index: number, checked: boolean, cardJobs: CardJob[]) => {
    setJobs((previous) => {
      const next = new Map(previous);
      const selected = new Set(next.get(id) ?? defaultJobSelection(cardJobs));
      if (checked) selected.add(index);
      else selected.delete(index);
      next.set(id, selected);
      return next;
    });
  }, []);

  /* ------------------------------------------------------------- render */

  const countText = loading ? 'Loading approvals…' : `${approvals.length} pending`;

  // Messages whose row left the list: a 409 on the last row would otherwise
  // vanish with its card, so it moves to the banner above the list.
  const bannerItems = useMemo(() => {
    if (loading || error) return [];
    const live = new Set(approvals.map((row) => String(row.id)));
    return Array.from(messages.entries()).filter(([id]) => !live.has(id));
  }, [approvals, error, loading, messages]);

  return (
    <div className="approvals">
      <ViewSection
        title="Pending approvals"
        actions={
          <>
            <span className="approvals__auto">Auto-refresh 10s</span>
            <button type="button" className="btn btn--secondary approvals__refresh" onClick={() => void load()} disabled={loading}>
              <Icon name="refresh" /> Refresh
            </button>
          </>
        }
      >
        <p className="approvals__count" role="status" aria-live="polite">
          {countText}
        </p>

        {bannerItems.length > 0 && (
          <div className="approvals__banner" aria-live="polite">
            {bannerItems.map(([id, message]) => (
              <div
                key={id}
                className={`approvals__message approvals__message--${message.kind} approvals__banner-item`}
                role={message.kind === 'danger' ? 'alert' : 'status'}
              >
                <span>
                  {message.text} ({id})
                </span>
                <button type="button" className="icon-btn approvals__banner-close" aria-label="Dismiss message" onClick={() => setMessage(id, null)}>
                  ×
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="approvals__list" aria-busy={loading || undefined}>
          {loading ? (
            <SkeletonRows rows={3} className="approvals__skeletons" />
          ) : error ? (
            <ErrorState title="Could not load approvals" message={error.message || 'The LEO service did not respond.'} onRetry={() => void load()} />
          ) : !approvals.length ? (
            <div className="empty approvals__empty">
              <span className="empty__icon">
                <Icon name="approvals" />
              </span>
              <span className="empty__title">All clear</span>
              <span className="empty__hint">No high-risk actions are waiting for a human decision.</span>
            </div>
          ) : (
            approvals.map((row) => {
              const id = String(row.id);
              const card = cards.get(id) ?? null;
              const kind = String(row.kind || card?.kind || 'command');
              if (!(SCHEDULE_KINDS.has(kind) && card)) {
                return (
                  <CommandCard
                    key={id}
                    row={row}
                    now={now}
                    confirming={confirmingId === id}
                    busy={busyId === id}
                    message={messages.get(id)}
                    onApprove={() => setConfirmingId(id)}
                    onBack={() => setConfirmingId(null)}
                    onConfirm={() => void resolveCommand(row, true)}
                    onDeny={() => void resolveCommand(row, false)}
                  />
                );
              }
              const cardJobs = Array.isArray(card.jobs) ? card.jobs : [];
              const checked = jobs.get(id) ?? defaultJobSelection(cardJobs);
              return (
                <ScheduleCard
                  key={id}
                  row={row}
                  card={card}
                  now={now}
                  busy={busyId === id}
                  message={messages.get(id)}
                  draft={drafts.get(id) || ''}
                  checked={checked}
                  onDraft={(value) => setDraft(id, value)}
                  onToggle={(index, value) => toggleJob(id, index, value, cardJobs)}
                  onChoose={(choice) =>
                    void resolveSchedule(
                      row,
                      card,
                      choice,
                      drafts.get(id) || '',
                      cardJobs.length ? sortedSelection(checked) : undefined,
                    )
                  }
                />
              );
            })
          )}
        </div>
      </ViewSection>
    </div>
  );
}

/* ------------------------------------------------------- card components */

function CardHead({ row, kindLabel, now }: { row: ApprovalRow; kindLabel: string; now: number }) {
  const riskValue = String(row.risk || 'unknown');
  return (
    <header className="approvals__head">
      <span className="approvals__kind">{kindLabel}</span>
      <Badge tone={statusTone(riskValue)}>{`${riskValue} risk`}</Badge>
      <span className="approvals__created">{relativeTime(row.created_at, now)}</span>
    </header>
  );
}

function MessageLine({ message }: { message?: Message }) {
  if (!message) return null;
  return (
    <p className={`approvals__message approvals__message--${message.kind}`} role={message.kind === 'danger' ? 'alert' : 'status'}>
      {message.text}
    </p>
  );
}

function CommandCard({
  row,
  now,
  confirming,
  busy,
  message,
  onApprove,
  onBack,
  onConfirm,
  onDeny,
}: {
  row: ApprovalRow;
  now: number;
  confirming: boolean;
  busy: boolean;
  message?: Message;
  onApprove: () => void;
  onBack: () => void;
  onConfirm: () => void;
  onDeny: () => void;
}) {
  const action = String(row.action || '');
  const info = describeApproval({
    action: row.action,
    risk: row.risk,
    reason: row.reason,
    resource: row.resource,
    metadata: row.metadata,
  });
  const loadingClass = busy ? ' is-loading' : '';
  return (
    <article className="approvals__card" data-approval-id={String(row.id)}>
      <CardHead row={row} kindLabel={info.toolLabel} now={now} />
      {/* Plain-English sentence first; the exact command below is what the
          human is authorising and what must be echoed back. */}
      <p className="approvals__sentence">{info.sentence}</p>
      {info.command && <pre className="approvals__action">{info.command}</pre>}
      {info.commandPreview && (
        <p className="approvals__reason">Stored preview — the full command is not kept on this approval.</p>
      )}
      {info.facts && info.facts.length > 0 && (
        <ul className="approvals__facts">
          {info.facts.map((fact, index) => <li key={`${index}-${fact}`}>{fact}</li>)}
        </ul>
      )}
      {info.why && <p className="approvals__reason">Why: {info.why}</p>}
      <MessageLine message={message} />

      {/* Explicit confirm step: echo what will be authorised and require a
          press. A preview is labelled as one; it is never called exact. */}
      {confirming && (
        <p className="approvals__confirm">
          <span>Approve this action? It will authorise:</span>
          <code className="approvals__confirm-action">{info.command || action}</code>
          {info.commandPreview && <span>This is the stored preview, not the full command.</span>}
        </p>
      )}

      <div className="approvals__actions">
        {confirming ? (
          <>
            <button type="button" className={`btn btn--plain${loadingClass}`} disabled={busy} onClick={onBack}>
              Back
            </button>
            <button type="button" className={`btn btn--primary${loadingClass}`} disabled={busy} onClick={onConfirm}>
              Confirm approve
            </button>
          </>
        ) : (
          <>
            <button type="button" className={`btn btn--danger${loadingClass}`} disabled={busy} onClick={onDeny}>
              Deny
            </button>
            <button type="button" className={`btn btn--primary${loadingClass}`} disabled={busy} onClick={onApprove}>
              Approve…
            </button>
          </>
        )}
      </div>
    </article>
  );
}

function ScheduleCard({
  row,
  card,
  now,
  busy,
  message,
  draft,
  checked,
  onDraft,
  onToggle,
  onChoose,
}: {
  row: ApprovalRow;
  card: Card;
  now: number;
  busy: boolean;
  message?: Message;
  draft: string;
  checked: Set<number>;
  onDraft: (value: string) => void;
  onToggle: (index: number, checked: boolean) => void;
  onChoose: (choice: string) => void;
}) {
  const id = String(row.id);
  const jobs = Array.isArray(card.jobs) ? card.jobs : [];
  const choices = choicesOf(card);
  const digest = String(card.proposal_digest || '');
  const reasonId = `deny-reason-${id}`;
  const loadingClass = busy ? ' is-loading' : '';

  return (
    <article className="approvals__card approvals__card--schedule" data-approval-id={id}>
      <CardHead row={row} kindLabel="Schedule" now={now} />
      <h3 className="approvals__card-title">{String(card.title || 'Schedule approval')}</h3>
      {card.body && <pre className="approvals__card-body">{String(card.body)}</pre>}
      {card.deadline && <p className="approvals__deadline">{String(card.deadline)}</p>}
      {/* The digest this card was frozen with: sent back verbatim so the server
          can refuse a stale card, shown so the binding is visible. */}
      {digest && (
        <p className="approvals__digest" title={digest}>
          digest {digest.slice(0, 16)}…
        </p>
      )}
      <MessageLine message={message} />

      {/* A batched card batches the presentation, never the authorization: an
          allow must name the 1-based jobs to keep. Boxes default to every
          pending job; an empty selection is sent as a deny instead. */}
      {jobs.length > 0 && (
        <div className="approvals__jobs">
          {jobs.map((job) => (
            <label key={Number(job.index)} className="approvals__job">
              <input
                type="checkbox"
                checked={checked.has(Number(job.index))}
                disabled={String(job.status || 'pending') !== 'pending' || busy}
                onChange={(event) => onToggle(Number(job.index), event.target.checked)}
              />
              <span>{`${job.index}. ${job.name || 'job'}${job.summary ? ` — ${job.summary}` : ''} (${job.status || 'pending'})`}</span>
            </label>
          ))}
        </div>
      )}

      {/* Optional deny reason: only sent with a deny choice, kept in state so a
          background refresh cannot wipe it. */}
      <div className="approvals__field">
        <label className="approvals__label" htmlFor={reasonId}>
          Reason (optional, used when denying)
        </label>
        <textarea
          className="field"
          id={reasonId}
          rows={2}
          maxLength={500}
          placeholder="Why should this be denied?"
          value={draft}
          disabled={busy}
          onChange={(event) => onDraft(event.target.value)}
        />
      </div>

      {choices.length === 0 ? (
        // The server owns the choice set; this view never invents one.
        <p className="approvals__reason">This card offers no choices here. Decide it in LEO.</p>
      ) : (
        <div className="approvals__actions">
          {choices.map(({ value, label }) => (
            <button
              key={value}
              type="button"
              className={`btn ${value === 'deny' ? 'btn--danger' : 'btn--primary'}${loadingClass}`}
              disabled={busy}
              data-choice={value}
              // A batched card always sends its kept-job selection, even empty:
              // answerFor turns an empty allow into an explicit deny. Omitting
              // it would make the server reject the allow ("must name include").
              onClick={() => onChoose(value)}
            >
              {label}
            </button>
          ))}
        </div>
      )}
    </article>
  );
}
