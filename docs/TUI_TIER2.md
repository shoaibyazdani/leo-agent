# LEO TUI, Tier 2

Tier 2 moves the screen out of the Python process: a separate Node + React +
Ink frontend is a client of LEO's local API, and the Python side only locates
the built bundle, forwards launch options, and waits. The Tier-1 `rich` REPL
stays the fallback and is unchanged.

```sh
leo --tui                    # try the Ink frontend, fall back to rich
leo tui --ink                # same, as a subcommand option
leo tui --ink --url http://127.0.0.1:8765
```

The frontend needs a running local API (`leo serve` or the LEO service) and a
built bundle:

```sh
npm --prefix ui-tui install
npm --prefix ui-tui run build      # writes ui-tui/dist/index.mjs
```

`LEO_NODE` points at a Node binary when it is not on `PATH`; `LEO_TUI_DIST`
overrides the bundle path; `LEO_API_URL` overrides the API base URL. If Node or
the bundle is missing, LEO prints why and opens the Tier-1 TUI instead of
failing the launch.

## Gateway protocol (v1)

The envelope is versioned in `leo/gateway/tui_protocol.py`; the HTTP transport
is `leo/interfaces/tui_routes.py`.

| Endpoint | Purpose |
|---|---|
| `POST /tui/connect` | allocate a connection; returns protocol version, model, cwd, command catalog, recent sessions, pending approvals |
| `GET /tui/stream?connection_id=…` | sequenced SSE pushes (`event: <op>`, `data: <TuiEvent JSON>`) |
| `POST /tui/rpc` | one `TuiRequest` in, exactly one `TuiReply` out |

Every request has `{id, op, params, protocol}` and every reply echoes `id` with
`ok` plus either `result` or `error {code, message, detail}`. The connection id
travels in the `x-tui-connection` header (or `params.connection_id`).

Client operations:

| Op | Params | Result |
|---|---|---|
| `ping` | — | protocol version |
| `prompt.submit` | `message`, optional `conversation_id`, `attachments` | `run_id`, `conversation_id` |
| `prompt.cancel` | `run_id` | `status: cancelling` |
| `approval.list` | — | raw approval rows plus projected cards |
| `approval.resolve` | `approval_id` plus the card's binding fields | the same decision body as the HTTP route |
| `approval.tell` | `approval_id`, `instruction`, bound conversation | steers the held turn, then denies the card |
| `clarify.respond` | `request_id`, optional `answer` | answers the pending operator question; a `secret: true` request delivers the value only to the tool, and nothing echoes it |
| `session.list` | optional `limit` | recent conversations |
| `session.resume` | `conversation_id` | conversation row plus a bounded transcript tail (200 newest messages); binds the connection |
| `session.feed` | `conversation_id`, optional `after_id`, `limit` | oldest-first transcript page with `next_cursor` and `has_more`, for live paging |
| `commands.catalog` | — | slash catalog for this surface |
| `models.catalog` | — | provider rows, live default, effort vocabulary |
| `models.select` | `provider`, optional `reasoning_effort` | switches the live default (and effort), persisting the provider |
| `skills.list` | — | registered skills with category, description and enabled state |
| `plugins.list` | — | loaded declarative plugin manifests and manifest problems |
| `agents.tree` | optional `limit` | recent agent runs with task lineage for the rollup tree |
| `tasks.plan` | bound conversation | newest task plan, current step and status |
| `complete.slash` | `query` | ranked command completions |
| `complete.path` | `query` | filesystem names only (no content) |
| `checkpoint.list` | conversation bound, optional `limit` | saved message boundaries, newest first |
| `checkpoint.save` | conversation bound, optional `label` | a new boundary at the current message |
| `checkpoint.rewind` | `checkpoint_id` | forks a new conversation up to the boundary; the source is untouched |

Server pushes: `hello`, `run.started`, `message.delta`, `message.complete`,
`thinking.delta`, `tool.start`, `tool.complete`, `approval.request`,
`approval.resolved`, `command.progress`, `status`, `error`, `run.finished`, and
`event` for any engine event without a dedicated mapping. Unknown ops and
events are additive: a client must ignore what it does not know.

A turn is submitted with the trusted `tui` surface context; the transport's
authenticated principal (`local` on loopback, `api-token` when
`LEO_API_TOKEN` is set) is the operator identity, never a request-body field.

## This slice

Implemented: protocol envelope and validation, the three endpoints, prompt
streaming/cancel, approval listing and resolution (shared binding rules with
the HTTP route), session discovery plus protocol-native transcript
hydration/paging, command catalog, slash and path completion, the launcher
and `leo --tui`, a seed-derived theme engine (WCAG-checked tokens shared by
the rich TUI and the Ink frontend), and a minimal Ink screen with transcript,
composer (`ctrl+a`/`ctrl+e` line start/end, `ctrl+u`/`ctrl+k` kill to line
start/end, `ctrl+w` delete word), completion popup,
session switcher overlay (`ctrl+x`), approval
overlay (including explicit per-job
`include` selection on batched cards and `t` to tell LEO what to do instead
before denying), turn separators with a sticky `↳` prompt line, collapsible
thinking/tool trails with
counts (`ctrl+y` / `ctrl+t`), a scrollable transcript with a scrollbar
(`pageup`/`pagedown`, `home`/`end`, and SGR mouse wheel — hold `Shift` while
dragging in most terminals for native text selection while mouse reporting is
active), width-aware status rule, and an i18n catalog
bridge: the Python catalog is the single source of prose, shipped to Ink over
the protocol with per-key English fallback. Assistant replies render as
streaming Markdown blocks with stable boundaries (paragraph, heading, fence,
list, quote, rule; the last block stays live while it grows). Checkpoint
browsing and
non-destructive rewind (`/checkpoints`, `/checkpoint`, `/rewind N`) reuse the
Tier-1 fork service through the protocol. The 3-stage model picker
(`ctrl+o`: provider → endpoint → reasoning effort) selects through the same
service as `POST /models/default`. `/skills` opens a filterable skills hub that
inserts the chosen slash command into the composer (it never runs a skill by
itself), and `/plugins` opens a read-only manifest hub with the selected
plugin's grants and any load problems. `/agents` rolls recent agent runs into
a tree with descendant and running counts, derived from the durable task
lineage. The todo panel rides above the composer with the active task's plan
window (`✓` done, `▸` active, `○` pending), refreshed when a turn finishes.
The `ask_operator` tool raises a server→client `clarify.request` (short
question, optional choice list) and the turn resumes with the operator's
`clarify.respond` answer; unattended surfaces simply report the tool as
unavailable.
`/resume N` rehydrates a session through the protocol; a launch-time
`LEO_TUI_CONVERSATION` hydrates the same way.

`sudo` elevation and `secret` requests now share one protected-input channel:
the owner types the password into a masked prompt (Ink overlay, terminal
modal, or the web/Electron field), it is used for exactly one approved `sudo`
command and is never recorded; chat channels have no such prompt and refuse.
See [PROTECTED_INPUT.md](PROTECTED_INPUT.md).
Markdown rendering is block-level by design: inline emphasis/code/links and
tables still render literally.

The connection registry is in-process, so the local API must run as one
worker (the default). Scaling the API across workers would need a shared
queue or a sticky connection, which is deliberately out of scope here.
