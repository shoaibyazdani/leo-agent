# Proactive scheduling port: shipped contract

Status: Phases 0–10 are implemented on `feat/proactive-schedule-approvals`.
This document describes the LEO behavior that is actually in the tree. The
read-only source-project corpus remains the behavioral oracle; its tests were
never executed and are never LEO evidence.

## Authority and evidence

- LEO baseline: `18d8e6202e8fd643a96b6e8ea916b176debf99f3`.
- Source-project final head: `7cf9e92cd6277b327b36a51fb897cdc8403902d6`
  (read-only behavioral source, never executed).
- Machine-readable parity fixtures: `tests/fixtures/schedule_parity/`.
- LEO test evidence: `.venv/bin/python -m pytest`, JUnit XML and the release
  receipt under `scripts/release/evidence/`. Upstream test counts
  and CI results are not LEO evidence and are never copied into the receipt.

The frozen fixture set pins the source-project action names, shared schema,
field exposure, grammar examples, delivery tokens, literal card copy and the
four-section acceptance matrix (`Final-Head Parity`, `LEO Adaptations`,
`LEO Hardening`, `Deferred`). Source-project product names are neutralized in
public fixture text; exact source bytes remain bound by fixture hashes.

## Model tool surface

LEO registers nine model-callable tools through the one `ScheduleService`:

`schedule_create`, `schedule_list`, `schedule_get`, `schedule_update`,
`schedule_pause`, `schedule_resume`, `schedule_delete`, `schedule_run_now`,
`schedule_cancel`.

This nine-tool roster is an intentional LEO adaptation: the source project
exposes one compressed management tool with actions. Unknown tool names and
unknown schedule fields are rejected by validation, never ignored or displayed
as if they were honored. `schedule_pause` and `schedule_resume` change only the
enabled state: both take an expected `config_revision`, `schedule_pause` accepts
a bounded `paused_reason` for the audit trail, and neither re-anchors the
stored cadence or first run. `schedule_run_now` returns a durable background
task handle; `schedule_cancel` stops that run without deleting the job.

A paused one-shot has no live instant: an edit that *preserves* its stored
instant is accepted for operators and models, and the past check applies when
it is resumed. Creating or re-anchoring a one-shot to a past instant stays
rejected even while paused. If a stale anchor reaches the runtime, grace
retires that resumed one-shot as missed instead of dispatching it late.

## Conditional scheduling guidance

`automation.proactive_mode` is `offer` by default; `off` removes the guidance
line only and `create` is an opt-in for a later evaluation campaign. No mode
bypasses a card or a create grant. A short, neutral paragraph is appended to
the system prompt only when the trusted turn context reports a surface that can
present a card, wait for a decision, show full text and rewrite its result.
Blocking CLI/API turns, unattended turns (`scheduled`, `schedule`, `unattended`
and delegated `agent` sources) and turns with no trusted context get no such
guidance or create grant. The hint tells the model to list existing
schedules first, prefer a one-shot or finite run, call `schedule_create` only
for a clearly user-authorized future moment, describe a job as pending until
consent, and never retry after a decline.

Model-facing fields are `name`, `schedule`, `prompt`, `repeat`, `timezone`,
`deliver`, `failure_deliver`, `skills`, `catch_up`, `wrap_response`, `script`,
`monitor`, `no_agent`, `context_from`, `continuity`, `enabled_toolsets`,
`workdir`, `attach_to_session`, `pinned`, `paused` and `paused_reason`.
`provider`, `model`, `base_url`, `reasoning_effort`, `interpreter` and
`grace_minutes` are operator/programmatic-only and cannot be supplied by a
model. `request_key` is an idempotency control handled by trusted callers.

## Supported grammar

- ISO one-shots, with an offset or interpreted on the configured profile clock.
- `in <duration>` one-shots; a bare duration such as `30m`, `every 2h` or
  `every hour` recurs instead.
- Daily, weekday, weekend and named-weekday times, including comma/`and` day
  lists, and five- or six-field cron with named months/weekdays.
- Duration units: minutes (`m`, `min`, `mins`, `minute`, `minutes`), hours
  (`h`, `hr`, `hrs`, `hour`, `hours`) and days (`d`, `day`, `days`). A missing
  count means one; seconds and weeks are rejected. Counts are capped at about
  ten years, including absurd digit strings that would otherwise overflow.
- Repeats: omitted means forever; `once`, `one`, `1x`, numeric strings and the
  `forever` family normalize; zero, negative, fractional and boolean repeats
  are rejected by LEO hardening. Repeat 1 retires after one claimed run.
- Timezones: IANA names. A nonexistent local time advances to the first valid
  minute after a DST gap; a repeated local time uses the first fold. Existing
  legacy rows with no timezone remain UTC.
- `@every` is legacy-readable only: existing LEO rows still parse through the
  reader, while new schedules reject it with a stable `invalid_schedule` error
  and point at `30m` / `every 30m`. Legacy cadences are capped at the same ten
  years as new durations, so a corrupt row cannot create an unbounded interval.
  It is not a writable LEO extension and no source-parity claim is made for it.

Semantic equality is kind plus cadence/expression or exact instant. Relative
durations measure elapsed time; cron uses IANA wall time. An aware one-shot is
absolute; a naive one-shot uses the configured profile clock.

## Consent and the fail-closed divergence

Create cards show the validated job in short human lines: exact first run,
normalized repeat, full literal prompt and delivery, plus any non-default
execution field. Default execution values are omitted from the text; the card
stays bound to the full canonical spec by its proposal digest. Choices are `once`,
`session`, `always`, `deny`; edits use `Allow`/`Deny` (`once`, `deny`). A card is
bound to one canonical proposal digest and config revision, is shown before it
can be resolved, and expires at the earlier of the approval timeout and the
first run it displayed. Grants never cover edits, lifecycle actions, future
tools or workspace trust; chat actors cannot resolve their own cards.

Schedule cards are asked where the job was proposed. The create, edit and
remove proposals record the origin chat and forum topic from the trusted turn,
and the approval row keeps them in metadata; the notifier delivers to that chat
with its topic when the surface can present a decision, and otherwise to the
configured operator, with a short notice left in the origin. A live turn whose
flow presenter already sent the tappable card announces to the operator instead
of posting a second buttonless copy there; a buttonless origin copy also
announces to the operator, and an operator copy never carries the origin
group's forum thread. A failed origin delivery falls back to the operator.

A schedule answer is bound to the card's requester and address. Telegram button
taps and WhatsApp replies or poll votes share one rule
(`schedule_decider_refusal`): only the person who proposed the job or the
configured operator (`security.notify.target` on that channel, and only while
`notify.enabled`) may decide, and only from a chat the card reached (its origin
or the recorded delivered copy); the operator may decide a fallback copy in
their DM. A legacy row with no address is operator-only, and a requester that
is only a surface token (`chat`, `gateway`, `scheduled`, `operator`, ...) with
no operator identity fails closed - the channel allowlist is membership, not
consent. An incapable origin (for example `whatsapp_web`) gets a buttonless,
poll-less informational line pointing at the LEO app or TUI, never an
Approve/Deny poll. An expiry notice reaches the origin only when the card
actually reached it (delivered target, or the presented channel; presentation
is channel-level), otherwise only the operator.

A model turn that proposes several jobs in one tool round shows one batched
card instead of one card per job: `jobs[]` lists each job with a 1-based index,
and an allow must name the kept jobs (`include`). An absent or empty selection
is refused — it never means "all". Batching is presentation only: every job
keeps its own proposal digest and commits through its own single-use proposal.
A job already resolved is not shown again on a later card.

Telegram inline buttons carry a choice and a card locator only, so a deny tap
records the explicit sentinel `no reason supplied` in the approval row (shown
to the model as `no reason given` with a placeholder marker). That gap is
accepted: no interactive ask-for-reason flow is implemented on Telegram. Real
free-text reasons are captured on web, TUI and API only: a web prompt, TUI's
`/deny <id> [reason]`, or the API's `deny_reason` field.

LEO follows the source project's no-card rule (Hermes, Teknium PR #158289)
only for jobs that are safe without a card: where no card can be shown, a
`T1` model create saves at once, audited as `no-card save`, a semantic edit
that does not raise the job's tier saves at once, audited as `no-card edit`,
and a removal happens at once, audited as `no-card removal`. A `T2`/`T3`
create or a tier-raising edit on such a surface is never saved: the durable
proposal and its approval row stay pending (`approval_required`) for an
operator decision on a capable surface (for example `/approvals` in the TUI
can present and decide the card later), and the model is told nothing was
created. The approval row is what keeps the reservation from blocking the
name forever: its timeout expires the proposal too. YOLO/approvals-off is not
an authorization and does not change this; an explicit operator action or a
live create grant still can. A pending proposal replayed on a surface with no
card still returns `approval_required` - the save-at-once rule applies to
fresh creates and edits, not to a proposal the human has not answered.
Trusted direct operator scheduling (create/patch/delete over HTTP, operator
CLI, dashboard) stays unasked but audited as `api:<authenticated-principal>`
or `operator:<surface>`.

A live schedule create grant still makes `schedule_create` save immediately
with no card, in interactive turns only — it is what skips the card on an
answerable surface. It only covers a `T1` job: a grant is one capability, not
a standing tier waiver, so a `T2`/`T3` create with a grant still gets its own
card (or stays pending where none can be shown). It never covers edits,
scheduled, unattended or delegated-agent turns. Prompts are reworded while a
grant is live so the model does not describe an immediate save as pending
approval.

Each create is also given a capability tier, computed from the validated
record (never from model text) and recorded with its reason in the consent or
creation audit row:

- `T1` the user asked for it in this turn: the entry point recorded the
  operator's own message, that message carries a scheduling-intent cue and is
  not negated or a bare question, the job's own words appear in it as one
  contiguous phrase, the job is bounded to read-only tools (or no tools),
  delivers only to this chat / local history / the owner's home channel, and
  has no script, monitor or model pin. A pinned job is never T1.
- `T2` the model suggested it: notify-only, but unasked, not approved by a
  review, or pinned to a model.
- `T3` it acts outward: another destination (thread-aware - another thread in
  the same chat counts), a script or monitor (a monitor script runs before
  every occurrence; a monitor URL is network egress), MCP tools under any
  server name, or tools beyond the read-only allowlist. An inherited tool
  scope is not bounded to read-only, so it is T3 too.

`http_get`/`http_json`/`http_json_paths` are not read-only here: a fetch is
network egress, and in an unattended scheduled run nobody reviews each URL.
A monitor URL is T3 for the same reason. The model-facing web/search tools
stay read-only because their surface is the designed read-only one.

The tier (and a per-dimension capability fingerprint) is stored with the
schedule at create/update, so an edit is compared with the consent that was
actually given, not with a tier recomputed under today's turn. A row that
predates this record is compared conservatively: its known structural
dimensions are read from the row, and delivery is treated as local so an
unknown destination can never hide a raise. Rows consented before the
current fingerprint literals (older `url`/`script`/`yes` values or ranked tool
scopes) will spuriously raise on their first edit after the upgrade: one extra
card, fail-closed, and the edit records the new fingerprint.

Removal (`/schedule remove` and the service delete path) is limited to the
trusted operator, or to the caller who owns the schedule (`created_by` equals
the caller principal). A legacy row with no recorded owner, or the
migration's `legacy` sentinel, stays removable by anyone, because no
ownership claim exists to violate; anything else is denied.

The tier explains the decision; it never widens authority. A card-free save
also returns a structured `tell_user` undo line naming the durable schedule id
(`/schedule remove <id>`, which tombstones the job and cancels its pending
runs). The line is built from the outcome, never parsed out of tool output, so
untrusted text cannot plant an undo affordance.

## Delivery grammar

Accepted tokens: omitted (`origin` when capturable, else `local`), `origin`,
`all`, `local`, `local:<id>`, `home`, `bot-chat`, `bot-chat:<profile>`,
`room:<id>`, bare platform home targets, `platform:chat[:thread]`, comma lists
and list/object inputs. `failure_deliver` uses the same grammar on a separate
lane. Unknown tokens are rejected before a schedule is persisted.

`bot-chat` and `bot-chat:<profile>` are durable local conversations, not
byte-identical source-project profiles. `room:<id>` needs a room-capable adapter
plus a configured default room channel, otherwise validation rejects it.
`home`, `local:<id>` and object targets are LEO-native extensions.

Preview and runtime use one resolver. Receipts are keyed by
`platform:chat:thread`; the result and failure lanes stay separate, a `nowhere`
receipt is honest rather than sending to a placeholder, and a legacy
`{channel: target}` caller keeps its old projection. Telegram cards are literal
plain text in lossless chunks; an over-cap body becomes `deny_only` with the
full card retained in the dashboard.

## Native execution contract

Every surviving field has a runtime consumer:

- `script` is an operator-provisioned executable path, off by default
  (`automation.allow_scripts: false`) and confined to
  `automation.scripts_root`. It uses an args array with no shell, minimal
  environment, workdir anchoring into allowed roots, timeout/byte caps and
  durable evidence. It is not a sandbox and is not inline model-authored code.
- `no_agent` is a distinct script-only reminder mode, not inline authoring or a
  per-job state directory.
- `monitor` is an egress-checked public HTTP(S) URL or the restricted script
  runner. First success baselines, unchanged suppresses, change wakes, and a
  failure uses the failure lane and never overwrites the good baseline.
  Headers, cookies, userinfo, private targets, browser execution and JavaScript
  rendering are unsupported and rejected.
- `context_from` injects bounded latest completed outputs with cycle rejection;
  `continuity` injects bounded own previous output; `workdir` anchors tools and
  scripts inside allowed roots (not an OS chroot).
- `enabled_toolsets` intersects the agent scope (`[]` means no tools); `skills`
  injects a frozen creation-time documentation snapshot; `wrap_response`
  controls delivered framing and participates in edit fingerprints.
- `attach_to_session` uses a durable job conversation; `pinned` stores the
  operator-owned provider/model at creation and fails closed with a needs-you
  notice when the target disappears; `grace_minutes` is an operator-only
  late-run window admitted by compilation for exactly the kinds the runtime
  honours it on: cron, interval and one-shot. An occurrence older than the
  window is skipped; a one-shot is retired as missed rather than dispatched
  late. Validation and runtime therefore treat the same kinds consistently,
  including a one-shot that resumes with a stale anchor. Zero clears the
  window.

Removed intermediate scope stays absent: watcher skills/templates, inline
script content, per-job script state directories, gate-context/watchdog and a
connector-call facade.

## Surface capability matrix

Only surfaces with full-text presentation, real inbound identity and terminal
rewrite can receive a card. Unknown surfaces are incapable by default.

| Surface | Card | Wait | Full text | Rewrite | Max card chars |
|---|---|---|---|---|---|
| `tui` | yes | yes | yes | yes | 8000 |
| `web` | yes | yes | yes | yes | 20000 |
| `electron` | yes | yes | yes | yes | 20000 |
| `telegram` | yes | yes | yes | yes | 4096 |
| `cli`, `api` | no | no | yes (`cli`) | no | notify only |
| `a2a`, `whatsapp`, `whatsapp_web`, `agent`, `scheduled`, `chat`, unknown | no | no | no | no | 0 |

Electron adds a notification-only IPC: a notification never carries approval
authority. Notifier-blind, send-only and split gateways that do not advertise
the card protocol save at once, audited, instead of showing a card.

## Security hardening

- Scheduled/unattended calls deny MEDIUM/HIGH outbound, browser, computer,
  plugin and shell side effects before `PermissionManager`, before quota and
  before any handler. One durable `automation.needs_you` notice is emitted per
  refusal; no invisible approval row is created.
- Prompts are scanned before persistence and again at execution; a tampered
  stored prompt fails the task closed with a needs-you notice and no agent run.
- Secret preflight precedes authorization, quota, dispatch and persistence.
  Refused tools persist only a digest plus a stable category/rule. All tools
  get intrinsic secret redaction at the sink; vendor-prefixed keys, private-key
  headers and unmatched high-shape tokens are detected without a prefix catalog.
- API schedule mutations require `LEO_API_TOKEN` when configured, validate
  `Host`, `Origin` and `Sec-Fetch-Site`, and record `api:<principal>` as the
  actor. Ordinary command approvals keep their `approved`/`confirm_action`
  compatibility wrapper.
- Occurrences are claimed atomically with task/cursor/counter writes and events
  are published only after commit; existing delivery receipts and one-shot
  retirement semantics remain authoritative.

## Centralized copy, contracts and intentional test updates

LEO has no locale subsystem and no system-prompt cache; the system prompt is
rebuilt every turn. Card copy is centralized English in `KIND_CONFIG`, and
contract stability is checked through DTO, event, API and UI projections instead
of locale catalogs or cache invalidation.

Changed assertions from the port are intentional contract updates, never waived
regressions:

| Area | Intentional update | Evidence |
|---|---|---|
| Tool roster | four legacy tools → seven final-head tools → nine with explicit pause/resume | `tests/test_tools_automation.py`, `tests/test_schedule_compat.py`, `tests/test_secret_sinks.py`, `tests/test_tool_agent_integration.py` |
| Specialist grants | one card through the canonical proposal, exact gates kept for enqueue/delete/trigger | `tests/test_agents_automation_operator.py` |
| Delivery projection | `platform:chat:thread` receipts plus legacy `{channel: target}` view | `tests/test_schedule_delivery_receipts.py`, `tests/test_gateway_delivery.py` |
| Approval UI | shared `LEO_APPROVALS` renderer with literal text and choices | `tests/test_approval_ui_contracts.py`, `tests/test_playwright_approval_cards.py` |
| Desktop IPC | notify-only `notify(title, body)`; no approval IPC | `tests/test_desktop_shell_ipc.py` |
| Gateway split | present/update/ack RPCs, mixed-version fallback to no card | `tests/test_gateway_split.py` |
| API route fixture | unasked schedule mutation tests now use a trusted loopback `Host` | `tests/test_tool_agent_integration.py`, `tests/test_schedule_security.py` |
| Docs truthfulness | status and this contract match the shipped tree | `tests/test_docs_truthfulness.py` |
| Conditional guidance | absent without an answerable trusted turn or with `proactive_mode: off` | `tests/test_proactive_guidance.py` |
| Pause/resume | explicit tools with edit consent, bounded reason and no cadence re-anchor | `tests/test_schedule_pause_resume.py` |

## Single-instance scheduler lease

The scheduler fires jobs, so exactly one scheduler may run per database. On
startup it takes a lease: one `kv` row (`scheduler.lease`) holding an owner id
(`host:pid:boot-id:nonce`), the acquisition and heartbeat instants, and a
numeric UTC expiry epoch. Acquisition is a `BEGIN IMMEDIATE` read-then-write,
so two processes racing for the same lease cannot both win. A stored expiry
more than an hour in the future is treated as a clock jump and not honoured.

By default a second instance keeps the gateway, outbox and API/dashboard
running while it waits for the lease. It logs the holder and expiry and sends
one standby alert to the configured operator when `security.notify` is enabled
and `LEO_NO_NOTIFY` is unset. With `automation.require_lease: true` it refuses
to start instead.

The holder renews every TTL/3 and releases the lease on clean shutdown. A
waiting instance retries every TTL/3 (10 s by default). If the holder crashes,
its lease expires after the TTL (30 s by default) and a waiting instance can
start scheduling without a manual restart.

If the enabled state retention schedule was due during downtime and its
timing is unchanged, the first scheduler tick can queue one cleanup pass.
It skips the rest of the backlog and returns to the configured timing.

The lease is checked on every tick **and every drain**: a holder that lost its
lease (a long stall or a frozen process) fires nothing and dispatches or
delivers nothing, because another process may already own it.
`/schedule status` reports the holder, the time left, or a stale/reclaimable
lease, plus the schedules it would fire. This is a single-database guard, not
cluster membership: it assumes schedulers share one SQLite file and roughly
one wall clock.

## Migration, rollback and replay

Drain the scheduler and stop workers before migrating. Back up the database
with a WAL checkpoint, then run initialization on a copy: duplicate active
names produce a durable blocker report and block startup with remediation
instructions. Occurrence keys move to the schedule ID with a legacy alias and a
backfill marker so an in-flight occurrence cannot produce two tasks. Restart
replays terminals, live-run cancels never resurrect a task, and a finite
schedule retires with a tombstone while a one-shot keeps its hard-delete path.

Legacy approval rows with a NULL `expires_at` are backfilled with
`created_at + 15 minutes` during initialization. This changes old behaviour:
an approval that was pending for more than 15 minutes at upgrade time becomes
unresolvable immediately after the migration. Resolve or let those approvals
expire **before** upgrading, or re-request them afterwards; the backfill does
not distinguish pending from terminal rows.

Rollback after jobs have executed requires restoring the backup or running the
documented down-migration: older code cannot read `kind=once` rows or the new
approval-card columns. A feature flag alone is not a rollback. Mixed-version
split gateways must not claim new schedule rows or present schedule cards.

## Proactivity dial and briefing

The dial is opt-in operator configuration in `automation.proactivity`:

```yaml
automation:
  proactivity:
    mode: normal            # off | important | normal | eager (optional)
    quiet_hours: {start: "22:00", end: "07:00"}   # optional, local wall clock
    timezone: Europe/Berlin # optional; defaults to the process clock's zone
```

An absent or empty block is the shipped default and changes nothing: every
scheduled result is delivered exactly as before. `automation.proactive_mode`
remains the model-guidance switch it always was (`off`/`offer`/`create`); the
dial is a separate delivery decision and never grants or removes consent.
Setting any dial field opts in; `mode` then defaults to `normal`.

The modes form a ladder from quietest to loudest, applied to a terminal
scheduled outcome:

- `off`: only a result that needs the operator's decision is delivered.
- `important`: a decision, or a job the operator marked `important`.
- `normal`: meaningful changes; an unchanged outcome, a silent no-op and quiet
  hours are suppressed.
- `eager`: every completed result outside quiet hours.

The "worth interrupting" gate (`leo/schedules/proactivity.py`) is consulted by
the scheduled outcome adapter. It never suppresses a result that needs a
decision (an approval wait, a blocking question, a non-completed status) or a
result marked `important`. A `reminder` is treated as important because it is
the operator's own sentence at the time they chose. Quiet hours never suppress
a decision or an important result; they hold back `normal` and `eager`.

Suppression stores a bounded SHA-256 fingerprint of `(status, normalized text)`
in the schedule runtime kv (`proactivity_last_delivered`), never the text. A
suppressed result does not overwrite the last delivered fingerprint, so a
digest held back by quiet hours is still delivered once the window ends. The
decision is written to the task's delivery metadata and every suppression
leaves a durable `audit_log` row (`schedule.delivery_suppressed`) plus the
existing delivery receipt path. Manual runs are never suppressed.

`important` is an operator-only schedule field; the model cannot mark its own
output important. `deliver` and `failure_deliver` are unchanged: the failure
lane is never silenced by the dial.

`/briefing create --sources <urls/paths/topics> [--cadence daily|weekdays|weekly|hourly]
[--at 08:00] [--deliver home] [--name brief] [--prompt text] [--timezone tz]
[--important]` is a template, not a new schedule kind. It builds ordinary
`schedule_create` arguments: the prompt is a briefing prompt, the structured
sources and cadence live in the schedule config (`briefing.sources`,
`briefing.cadence`), and the job goes through the same proposal/consent path,
tiers, delivery resolution and audit as any other schedule. The prompt stays
editable with the ordinary update path; at run time any source added to the
config after the prompt was written is appended to the brief.

## Verification limits

- Playwright DOM tests assert literal rendering, all choices and lossless
  pagination whenever a browser is installed. Chromium is absent in this
  checkout, so the browser tests skip; the static asset contract checks pass.
  No browser verification is claimed.
- Telegram MockTransport and the two-process gateway are covered by offline
  tests. No live Telegram send and no live gateway smoke was performed; those
  checks are recorded as unverified in the release receipt.
- A migration drill on a production copy, backup/restore and a PTY/TUI smoke
  are not part of the local test run and are marked unverified in the receipt.
- External delivery is at-least-once unless the provider supplies idempotency.
  A shown card proves presentation, not human attention.
- Task concurrency, script byte/time caps and monitor egress bound a scheduled
  job, but native scripts still run with the LEO process's OS privileges.

## Reproducing LEO evidence

```bash
cd /Users/macbook/LEO
.venv/bin/python -m pytest -q
.venv/bin/python scripts/release/check_schedule_release.py
```

The Phase 0 baseline command is documented in
`scripts/schedule_parity/run_baseline.py`; it is reproducible only at the
recorded baseline commit and lock hash. The current full-suite and honesty
receipt is LEO-owned and lives in
`scripts/release/evidence/receipt.json`.

## Proactive look (opt-in, default off)

Separate from the dial, `automation.proactive_look` enables a periodic
judgment pass over LEO's own durable state (pending approvals, goal
deadlines, stale goals, recently failed/blocked tasks). It sends at most
one labelled message per look, only inside the allowed window
(default 09:00-21:30 Asia/Karachi, looks at 09:30/13:30/19:30), only when
an item clears the worth-it bar, and never re-raises the same unchanged
item. Daily cap (default 2) and minimum gap (default 3h) bias toward
silence. The look performs no outward action; anything the operator asks
for in reply goes through the ordinary approval path.

```yaml
automation:
  proactive_look:
    enabled: true
    channel: telegram   # or rely on home_channels / approval-notify target
    target: "<operator chat id>"
    disabled_topics: [stale_goals]   # approvals|deadlines|stale_goals|failures
```

`/proactive-look status|on|off|dismiss|topic <topic> on|off` controls it at
runtime; changes take effect on the next scheduler tick. `status` shows the
resolved destination (or that none is configured, in which case looks send
nothing); `dismiss` permanently suppresses the most recently raised item.
Approvals are only surfaced after they have waited 4h (fresh ones are
already mirrored by the approval notifier), and
`max_messages_per_day: 0` means send nothing.

## Conversation look-back (opt-in, default off)

`automation.lookback` adds one review pass after a conversation has been
quiet for `idle_minutes` (default 45). A new message resets the idle
clock, and each quiet period is reviewed exactly once — the claim is
durable, so a restart neither loses nor duplicates a look-back (a claim
left outcome-less by a crash is retried once stale; the send idempotency
key prevents a duplicate message). The scan runs at most once a minute
and pages past already-claimed conversations, so old chats cannot
starve newer ones. Silence is the default outcome: a reminder counts
only from the operator's own turns, and a thread a later turn resolved
(done, sorted, never mind) is not resurrected. A concrete carry-forward
is either prepared silently as a tracked goal (any hour) or, for an
unanswered offer or an explicit follow-up request, sent as one short
labelled message to the same chat — forum topic included — inside the
allowed window (default 09:00-21:30 Asia/Karachi; held as a pending item
until the window opens, without re-reviewing on every tick). Trivial
chats (fewer than `min_messages`, default 4) are claimed and skipped,
look-backs are capped per day (default 4), and fingerprint dedup plus
the daily message cap are shared with the proactive look: a goal
prepared here records the fingerprints the proactive look would compute
for it, so the two never double-message about the same item, and a
message held by the daily cap is retried on a later day. The look-back
performs no outward action beyond that one message; anything asked for
in reply goes through the ordinary approval path.

```yaml
automation:
  lookback:
    enabled: true
    idle_minutes: 45
```

`/lookback status|on|off` controls it at runtime; changes take effect on
the next look-back scan (within a minute).
