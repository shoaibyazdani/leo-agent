# LEO Status

Current, code-backed state of the project. History lives in git, not in a
narrative changelog.

## Working today

- Provider-independent agent platform: streaming chat in the dashboard and in
  the terminal (`leo chat`), durable tasks, layered memory, specialist agents,
  native tools and skills, approvals with audit, integrations adapters.
- Terminal UI (Tier 1): `leo chat` on a tty has a startup banner, a persistent
  width-tiered status bar with a busy ticker, a multi-line composer with
  history, paste chips, a completion popup and ghost text, a streaming answer
  box, collapsible thinking and timed tool rows, selectable approval panels
  (including "tell LEO instead"), model/session/palette/agents/draft/queue
  panels, inline mid-turn `/steer`, plain-language errors, shell mode,
  push-to-talk (opt-in) and non-destructive conversation checkpoints. All
  colours come from one theme module (skins) and all copy from one string
  catalog. Pipes and Windows keep the line-mode fallback. See
  [docs/TUI.md](docs/TUI.md).
- Measured from the live `LeoApp.initialize()` composition root: 129
  registered tools on Linux (134 on Windows, which adds the five `computer_*`
  desktop tools, and 138 on macOS, which also adds the four legacy
  `computer_*` operator tools), 55 available slash commands (133 registered
  slash commands in total) and 24 specialist agents.
- Agent-managed skills: `skill_manage` creates documentation-only skills
  (no executable handler) with a fresh-read requirement, a 60-character
  index description, credential/bidi sanitization, audit and usage
  telemetry; native shipped skills are read-only to the agent.
- Post-turn review: after `learning.review.interval_turns` completed turns,
  LEO replays a bounded durable transcript through a small tool scope
  (`skill_manage`, `memory_propose`) and records one artifact plus one audit
  row. Harness and unfinished turns are skipped; a no-op is a successful
  outcome, and a write still needs a fresh `skill_read` of its target.
- Background skill writes are staged for review by default: `/skills pending`
  lists the exact payload and digest, `/skills diff <id>` shows it,
  `/skills approve <id>` replays it once through the same tool (operator
  principal only), and `/skills reject <id>` is terminal. `/refine [focus]`
  starts a review now. Interactive foreground writes remain direct.
- `/learn <path|URL|procedure>` authors a skill explicitly with read-only
  source tools; it writes through the same `skill_manage` validators and is
  not staged because the user asked for it.
- Skill curator: a deterministic, interval+idle-gated pass moves agent-authored
  skills `active -> stale -> archived`; archived skills leave the prompt index
  and remain restorable. Native/pinned skills are exempt, content is never
  edited or deleted, and `/skills pin|lock|archive|restore|curator` expose the
  operator controls. `/skills curator candidates` reports near-duplicate
  groups; it never merges them.
- Skill rollback: authored mutations snapshot their before-state (bounded to
  10 per skill in `kv`); `/skills snapshots <name>` lists them and
  `/skills rollback <id>` restores exactly one through the normal write path.
  Native skills are not snapshotted.
- LLM consolidation (opt-in, `skills.curator.consolidate`): deterministic
  near-duplicate groups are sent to the model for one strict-JSON decision;
  a valid merge becomes a staged multi-operation `read`/`manage`/`archive`
  plan. `/skills approve` replays it; nothing is rewritten automatically and
  native skills never enter a group.
- `/journey` (aliases `/learning`, `/memory-graph`) shows authored skills and
  memory notes on one oldest-first timeline.
- Durable conversation compaction: older turns are summarized once, the summary
  is stored in the `compactions` table, and later turns replay the summary plus
  a verbatim recent tail. `/compact [focus] [--preview|--clear]` runs it
  manually; automatic compaction triggers at a configurable share of the
  context budget. The transcript is never rewritten.
- Per-turn token breakdown: each turn's assembled input is split into system
  prompt, tool specs, memory, skills index, history and user message as an
  explicit characters/4 ESTIMATE (never a provider tokenizer count). Rows are
  stored in the `context_breakdowns` table (bounded by retention) with their
  outcome, so failed turns are excluded from p95. Read them with
  `leo model breakdown` or the `context_breakdown` tool (mean/p95 per part).
- Vision: image attachments route to providers that declare the `vision`
  capability and reach the model as image content blocks.
- Autonomous memory learning: notes derived from the operator's own durable
  history (explicit statements, bounded tool/run trajectories) are written with
  evidence hashes after the secret/injection sanitizer; `learning.auto_notes`
  in `leo.yaml` controls source kinds and categories, and setting
  `learning.auto_notes.enabled: false` restores a HIGH-risk approval for every
  note. Superseding an existing memory always requires an approval.
- `/reasoning`: an interactive Telegram/CLI menu for effort
  (`none`…`ultra`), global vs session scope, persisted global defaults and
  opt-in concise summary display. Effort is translated to each provider's own
  reasoning parameter, clamped downward when unsupported, and inherited by
  subagents. Raw chain-of-thought is never shown. See
  [docs/REASONING.md](docs/REASONING.md).
- Onboarding: `leo onboard` uses one arrow-key selector (Up/Down or j/k,
  Home/End, Enter, Esc/q; windowed for long lists; a numbered prompt when
  stdin/stdout is not a TTY) for setup mode, provider preset, model, fallback,
  vision and channel choices, while secrets keep the hidden free-text prompt.
  A lone ESC no longer blocks: the selector reads the raw fd with a short
  timeout and parses complete CSI/SS3 sequences (Home/End ending in `~`
  included), consumes unknown sequences, keeps type-ahead and maps Ctrl-D to
  cancel. Redraws account for the prompt line, and provider or
  model text is stripped of C0/C1 controls before rendering. The advanced
  model menus offer the whole catalog (the selector windows it), repeat the
  fallback picker, and compare the vision skip option exactly. Presets include
  OpenCode Go (`opencode-go`, LEO's inference gateway) and OpenCode Zen
  (`opencode-zen`, the separate OpenAI-compatible pay-as-you-go surface), with
  `opencode`/`go` resolving to `opencode-go`; `LEO_OPENCODE_SESSION` is minted
  once and kept in the private env file, and a setup re-run preserves transport
  details a preset does not model for the primary, fallback and vision slots.
- `/update` follows a release channel (`stable` = `origin/main`, `dev` = the
  checked-out branch, `extended` = newest stable tag, or an explicit verified
  ref): the bare command reports channel/ref, behind/ahead and incoming
  commits; `apply` runs the guarded lock/receipt/snapshot/verify pipeline
  against that ref; non-git installs get their pip/uv/brew/standalone upgrade
  hint instead of a self-update claim.
- Local-first security model: loopback bind by default, `LEO_API_TOKEN`
  required for any non-loopback bind, HIGH-risk actions gated by approvals.
- Proactive schedules: nine model tools, durable consent cards, native
  script/monitor adapters and unified delivery use the existing SQLite, task
  engine and permission authority. Model-created jobs without an answerable
  surface stay as `approval_required` proposals; direct operator scheduling is
  unasked and audited. Details and capability matrix:
  [docs/SCHEDULES.md](docs/SCHEDULES.md).
- Schedule consent is asked in the chat/topic that proposed the job, not the
  operator DM: only the requester or the configured operator can decide it
  (Telegram taps and WhatsApp votes share one rule), and a chat that cannot
  present a card gets a notice, never a vote. The operator announcement is kept
  when the origin copy is buttonless, and expiry notices follow what was
  actually delivered.

## Limits

- Live messaging delivery needs platform credentials; the adapters are
  mock-tested until then.
- Remote node / VPS deployment needs a host, token and TLS endpoint.
- Scheduled scripts are opt-in operator-provisioned executables, not a sandbox;
  URL monitors are public-address HTTP(S) only. Live Telegram/gateway smoke, a
  production-copy migration drill, backup/restore and PTY/TUI verification are
  not claimed by the local suite; see the release receipt in
  `scripts/release/evidence/receipt.json`.
- See [LEO_KNOWN_ISSUES.md](LEO_KNOWN_ISSUES.md) for the itemized list.

## Testing

See [docs/TESTING.md](docs/TESTING.md).
