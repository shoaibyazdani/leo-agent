# LEO terminal UI (Tier 1)

`leo chat` (alias `leo tui`) is LEO's terminal surface. On a tty it runs the
interactive session described here; on a pipe, or on a platform without the
POSIX raw-mode path, it falls back to the line-oriented REPL with the same
engine calls and command semantics. No new runtime dependency is added: the
surface is `rich` + `termios`.

Tier 2 (a separate full-screen client process and gateway protocol) lives in
[`docs/TUI_TIER2.md`](TUI_TIER2.md); the Tier-1 surface documented here stays
the fallback and keeps working unchanged.

## Launch

```sh
leo chat                     # new conversation
leo chat --conversation ID   # resume a conversation by id
leo tui                      # alias
```

## Keys

| Key | Action |
|---|---|
| Enter | Submit; Shift+Enter or Ctrl+Enter inserts a newline (xterm modifyOtherKeys is enabled on entry; terminals without it can use `\`+Enter) |
| `\` + Enter | Continue on a new line (the backslash is dropped) |
| Tab | Accept the completion popup or the ghost suggestion |
| ↑ / ↓ | Move in the popup or the composer; at the first/last line, input history |
| Esc | Close a popup/panel; Esc Esc discards the draft (it stays in Up history) |
| Ctrl+C | Interrupt the running turn; a second Ctrl+C within 2 s exits |
| Ctrl+O | Model picker (provider → model → reasoning effort, `^G` scope) |
| Ctrl+T | Live agents panel |
| Ctrl+X | Session switcher |
| Ctrl+P | Command palette (or expand the paste chip under the cursor) |
| Ctrl+G | Compose in `$VISUAL`/`$EDITOR` |
| Ctrl+S | Stash the draft (or open the stash when the composer is empty) |
| Ctrl+K | Dequeue the next queued message |
| Ctrl+B | Start/stop push-to-talk recording (opt-in) |
| Ctrl+Y | Collapse or expand the live thinking section |
| Ctrl+L | Redraw |
| Ctrl+A/E, Ctrl+U/K/W | Line start/end, kill to start/end, delete word |
| Alt+←/→ | Word movement |

Multi-line pastes longer than `display.paste_collapse_lines` collapse to a
chip; Ctrl+P expands it.

## Commands added to the surface

`/skin [leo|mono|contrast]`, `/palette`, `/resume [n]`, `/checkpoints`,
`/rewind N` (alias `/rollback`), `/steer <text>`, `/thinking` (collapse or
expand the live thinking section, same as Ctrl+Y), `/last` (show the last
finished answer again as its box), `/queue`, `/drafts`,
`/goal`. `/model` with no argument opens the picker; `/help` renders the full
catalog. Every command the terminal does not handle itself is dispatched
through the backend registry exactly as before.

`/steer` typed during a turn is applied to that turn at its next model
boundary; it is never queued for the next turn. A plain message typed during a
turn now does the same (it joins the turn as a follow-up the agent must
classify - correction, context or new task - and handle before finishing), so
`/steer` is only an explicit alias. `/stop`, `/approve` and
`/deny` also act inline. `/bg` and `/btw` are dispatched inline rather than
queued; their backend primitives remain unavailable exactly as the command
catalog reports. `/update` and `/update apply` open a confirmation card before
installing; the read-only verbs `check`, `status`, `history` and `channel`, plus
`rollback` (which has its own literal `yes` confirmation), run immediately.

Shell mode: `!<command>` runs in the terminal without starting a model turn;
`{!<command>}` interpolates the bounded output into the prompt. Output is
untrusted data, stripped of terminal control sequences and capped.

## Configuration

```yaml
display:
  skin: leo                 # leo | mono | contrast
  seed_primary: ""          # Tier 2: derive every token from this hex…
  seed_background: ""       # …and this background (either one is enough)
  seed_mode: auto           # auto | dark | light
  language: en              # UI language (unknown codes fall back to en)
  timestamps: true
  tui_statusbar: top        # off | top | bottom
  history_file: ""          # empty => $XDG_CONFIG_HOME/leo/history
  history_limit: 500
  paste_collapse_lines: 10
  placeholders: true
  markdown: true
  live_rows: 8
  voice_record_command: ""  # e.g. "rec -q -t wav"; empty disables voice input
  voice_record_seconds: 30
```

`LEO_TUI_SKIN` overrides the skin for one session. History is stored as
JSON-lines (0600), capped and deduplicated, so multi-line messages survive a
restart.

## Requirement map (Tier 1)

| Req | Status | Notes |
|---|---|---|
| R1 startup banner | Done | wordmark, model, cwd, conversation id, tool/skill/agent counts |
| R2 theme module | Done | tokens + skins; no colour literal outside `leo/tui/theme.py` |
| R3 response box | Done | bordered box, `LEO` header, optional `HH:MM`; the finished answer keeps the box in scrollback (markdown or not), and `/last` re-shows it for the current conversation only |
| R4 user echo | Done | rule + `●` echo, multi-line preserved |
| R5 markdown | Done | final answers render as Markdown; live text stays plain; the committed scrollback copy keeps the answer box (plain text inside) rather than bare Markdown |
| R6 status bar | Done | width tiers at 72/90/110, whole segments drop; off/top/bottom; the context bar shows 0% before the first turn instead of being omitted |
| R7 live segments | Done | tokens and latency from the turn; compressions, active tasks and recent subagents are read from durable counters after each turn |
| R8 multiline compose | Done | Shift+Enter, Ctrl+Enter, `\`+Enter |
| R9 persistent history | Done | JSON-lines, 0600, capped, multi-line safe |
| R10 completion popup | Done | full catalog, descriptions, wrap, Tab/Enter, Esc, filter |
| R11 placeholder/ghost | Done | rotating hint per launch; Tab accepts ghost |
| R12 paste collapse | Done | atomic chip; Ctrl+P expands |
| R13 shell mode | Done | `!cmd`, `{!cmd}` interpolation, bounded/clean output |
| R14 collapsible thinking | Done | live section collapsible with `/thinking` or Ctrl+Y; the commit keeps the operator's collapsed state (a collapsed section commits as its one-line header) |
| R15 tool spinner/duration | Done | spinner while running, `✓ name — 3.2s` on finish |
| R16 footer tokens/ctx | Done | appended only when usage is reported; the footer shows the whole turn's tokens (accumulated across tool rounds), matching the session total in the status bar; ctx% uses the turn's peak input, not the summed input |
| R17 mid-turn steer | Done | `/steer` acts on the live turn; `/bg`/`/btw` dispatch inline; idle `/steer` says "queued for the next model step" instead of claiming to steer a running turn |
| R18 Esc / double Ctrl+C | Done | Esc Esc keeps the draft in history; double Ctrl+C exits |
| R19 hotkeys | Done | Ctrl+O/T/X/G/L/Y; Esc closes panels |
| R20 draft stash | Done | Ctrl+S parks/opens; Enter restores, `d` deletes |
| R21 approval panel | Done | rounded card, pointer on the highlighted row, arrows/digits/Enter; opens with deny highlighted so a stray Enter denies; Esc/Ctrl+C resolves a deny |
| R22 tell-instead | Done | instruction steers the held turn before the deny |
| R23 exact action | Done | the full command/body is shown, never just a tool name; the fallback prefers the full `command` field over the truncated `command_preview` — for new approvals only the preview is stored (the full command is unredacted and deliberately never persisted), so the panel shows the preview there |
| R24 countdown | Done | ticks from the approval's durable deadline |
| R25 session switcher | Partial | Ctrl+X lists/selects/new; durable "close" has no backend primitive, so `d` explains instead of pretending |
| R26 `/resume` list | Done | 10 most recent, bare-number pick |
| R27 model picker | Partial | 3 stages, filter, current marker, key entry, `^G` scope; "global" updates the running process, it does not rewrite `leo.yaml` |
| R28 palette | Done | type-to-filter, insert into composer |
| R29 rewind/checkpoints | Done | a checkpoint is saved before each turn and by `/checkpoint`; `/checkpoints` lists and `/rewind` forks a new conversation to the boundary (non-destructive) |
| R30 agents panel | Done | live activity rows with task/state |
| R31 goal/todo | Partial | `/goal` shows progress; the per-turn todo list is not rendered because turn events carry no plan |
| R32 queue editing | Done | listed above the composer, editable, Ctrl+K dequeues |
| R33 plain errors | Done | what happened + what to do; raw detail only in the log |
| R34 string catalog | Done | all TUI strings come from `leo/tui/strings.py`; a contract test pins it |
| R35 voice input | Partial | opt-in recorder, toggle (terminals do not report key release), capped at `display.voice_record_seconds`, batch transcription; no live partial words |
| R36 busy indicator | Done | rotating face + verb + elapsed in the status bar |

## Architecture

```
leo/interfaces/tui.py             line-mode REPL, shared turn/event plumbing
leo/interfaces/tui_interactive.py key loop, drawing, panels, turn rendering
leo/tui/theme.py                  tokens and skins (only colour literals)
leo/tui/theme_seeds.py            seed-derived palette, WCAG contrast floors
leo/tui/strings.py                the string catalog
leo/tui/safety.py                 strips terminal controls from untrusted text
leo/tui/keys.py                   incremental key/escape/paste parser
leo/tui/terminal.py               raw mode, key thread, bottom-region screen
leo/tui/composer.py               multi-line buffer, chips, history
leo/tui/history.py                durable input history
leo/tui/statusbar.py              width-tiered bar, context bar, busy ticker
leo/tui/render.py                 banner, boxes, thinking, tool rows, footer
leo/tui/completion.py             popup, filtering, ghost, palette
leo/tui/cards.py                  rounded choice-card layout shared by panels
leo/tui/approval.py               approval panel state machine
leo/tui/update_panel.py           /update confirmation card
leo/tui/pickers.py                select panels, model picker, queue, drafts
leo/tui/sessions.py               recent conversations and /resume arming
leo/tui/shell.py                  shell mode and interpolation
leo/tui/errors.py                 plain-language error mapping
leo/tui/steer.py                  mid-turn steer and inline dispatch
leo/tui/voice.py                  recorder and transcription front end
leo/tui/checkpoints.py            non-destructive conversation checkpoints
```

Every module is pure or injectable: the full session loop runs under pytest
with a fake terminal and a key source, so panel behaviour, steering and turn
rendering do not need a tty.

Untrusted text on both surfaces (model output, tool results, transcript
previews, approval bodies, activity rows) is stripped of ANSI escape sequences, C0/C1 controls and
bidi overrides before it becomes a Rich `Text`; otherwise a reply could move
the cursor or erase the screen. `leo/tui/safety.py` is the one boundary and
`tests/test_tui_safety.py` pins it.

## Tests

`tests/test_tui*.py` cover the foundation, renderers, completion, approvals,
pickers, sessions/shell/errors, steer/voice, checkpoints, the interactive
loop, the existing line-mode contract, and the static rules (all string keys
exist, no colour literals outside the theme, no new dependency).

## Limits

- The interactive raw-mode path is POSIX-only. Windows uses line mode.
- Voice input needs an operator-configured recorder; LEO never invents an
  audio device, and batch transcription cannot show live partial words.
- Rewind is a fork, never a destructive truncation. Checkpoint rows are capped
  at 50 per conversation (the newest win); the global maintenance pass does
  not prune them.
- Tier 2 (separate full-screen client, gateway event protocol) is documented
  in [`TUI_TIER2.md`](TUI_TIER2.md); this file describes only the Tier-1
  surface that remains the fallback.
