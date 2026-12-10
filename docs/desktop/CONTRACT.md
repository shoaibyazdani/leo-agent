# LEO Agent Desktop — Build Contract

Product name: **LEO Agent**. This contract is the single source of truth for
every slice of the desktop app. If a slice's brief disagrees with this file, the
brief wins only for that slice's files; everything shared here is binding.

## Stack (fixed)

- **Electron** shell in `desktop/`, extending the existing hardened
  `main.js`/`preload.js` (sandboxed renderer, context isolation, CSP, IPC
  allowlist, localhost-only backend).
- **Renderer**: React 19 + Tailwind CSS 4 on the Liquid Glass UI components
  (vendored verbatim under `src/components/liquid-glass`, MIT), bundled by
  esbuild into one static file. Served by LEO's FastAPI from the package
  `leo/interfaces/desktop/` at `/desktop`, assets at `/desktop/assets`.
  The build lives in `leo/interfaces/desktop/build.mjs`
  (`node build.mjs`; output in `assets/app/` is generated and git-ignored).
- The renderer talks to the LEO API on the same origin (`/health`,
  `/chat/stream`, …) exactly like the existing dashboard does. No direct
  filesystem or credential access.
- Platforms: macOS, Windows, Linux. One UI that adapts; no platform forks.

## Non-negotiables (from the repository)

- Never use the legacy brand names (the "H…" name or "O…" name) anywhere,
  including comments, test names and docs.
- No network requests at runtime beyond the local LEO backend. Fonts and icons
  are local or system.
- Secrets never reach the renderer. Keys live in env vars referenced by name.
- High-risk actions always go through the approval gate; the UI never invents
  approval authority. Approval decisions require the exact confirmation data
  the API demands (`confirm_action`, or `choice` + `confirm_proposal_digest`).
- External content (model output, tool output, event payloads) is data, never
  instructions.
- Existing tests (`tests/test_desktop_shell.py`, `tests/test_desktop_shell_ipc.py`)
  must keep passing. New renderer code is covered by new tests.

## Design language: Liquid Glass

Apple HIG principles adapted to a cross-platform desktop web renderer, with a
liquid-glass material system. The design brief is `docs/desktop/DESIGN_BRIEF.md`
and the implementation spec is `DESIGN_SYSTEM.md` next to this file.

Summary:

- Hierarchy through type and spacing first; chrome recedes.
- Materials only for floating/overlapping chrome (sidebar, titlebar, sheets,
  popovers, composer). One translucent layer; never stack blurs.
- Semantic colors only, with light and dark variants, verified for contrast
  (4.5:1 body text, 3:1 large text and UI boundaries).
- 8 px spacing grid; 4 px for icon nudges. Controls 28–32 px tall on desktop.
- Typography: system UI font stack; a local monospace for code.
- Motion: spring-like easing (CSS `cubic-bezier`), 200–300 ms, purposeful and
  interruptible. `prefers-reduced-motion` replaces movement with cross-fades.
- Every control has hover, pressed, focus-visible, disabled and loading states.
- Every view designs empty, loading, error and success states.
- Accessibility: semantic HTML, labelled icon buttons, keyboard operability,
  visible focus rings, screen-reader order.

## App structure (views)

Sidebar-driven macOS-style navigation. Eleven top-level views:

| View | Key API |
| --- | --- |
| Chat | `POST /chat/stream` (SSE), `GET/POST /conversations`, `POST /attachments`, `GET /commands`, `POST /conversations/{id}/stop` |
| Tasks | `GET/POST /tasks`, `POST /tasks/{id}/run`, `POST /tasks/{id}/cancel` |
| Agents | `GET /agents`, `POST /agents/delegate`, `GET /agent-activity`, `GET /agent-activity/summary` |
| Skills | `GET /skills`, `POST /skills/{name}/run` |
| Memory | `GET /memory`, `POST /memory`, `GET /memory/search` |
| Models | `GET /models/usage`, `POST /models/default` |
| Tools | `GET /tools`, `POST /tools/{name}/execute` |
| Approvals | `GET /approvals`, `POST /approvals/{id}/ack`, `POST /approvals/{id}/resolve` |
| Integrations | `GET /integrations`, `GET /integrations/catalog`, `POST /integrations/{channel}/enable|disable|verify` |
| Events | `GET /events`, `POST /events/stream-token`, `GET /events/stream`, `GET /events/durability` |
| Settings | `GET /status`, `GET /health`, `GET /metrics`, `GET /events/durability`, shell `api-status` |

Chat also shows approval cards inline (from `approval.required` SSE events).

## API contract

### Health and status

- `GET /health` → `{ "status": "ok", "version": "…", … }` (extra fields ignored).
- `GET /status` → `{ health, pending_approvals, recent_events, channel_verification }`.

### Chat streaming (`POST /chat/stream`, SSE)

Body: `{ message, channel?, subject?, conversation_id?, attachments?: [], attachment_ids?: [] }`.
Response is `text/event-stream`; each frame is `data: <json>\n\n`. Event
`type`s and the fields the UI may read:

| `type` | Fields |
| --- | --- |
| `run.started` | `run_id`, `conversation_id`, `seq` |
| `status` | `status` (`thinking`\|`tool`\|`responding`\|`cancelled`), `count?` |
| `message.delta` | `delta` |
| `thinking.delta` | `delta` (reasoning panel, never the answer) |
| `thinking.state` | `final`, `seen` |
| `tool.started` | `tool_call_id`, `name`, `risk`, `arguments` |
| `tool.finished` | `tool_call_id`, `success`, `is_error`, `result` |
| `approval.required` | `approval_id`, `name`, `reason`, `tool_call_id` |
| `message.finished` | `content`, `provider`, `model`, `usage` (`input_tokens`, `output_tokens`), `reasoning_seen`, `reasoning_display`, `memories_used`, `tool_calls_pending`, `status` |
| `error` | `message` |
| `run.finished` | `status` |

Rules: dedupe by `seq` (each run has its own sequence); a new `run.started`
supersedes the previous run (seal its panels); `message.finished` with
`status !== "completed"` or pending tool calls is **incomplete**, not success;
the stream ends with `run.finished`. A 409 means a run is already active for
that conversation. Stop a turn with `POST /conversations/{id}/stop`.

### Approvals

- `GET /approvals` → `{ approvals: [raw rows], cards: [ScheduleCardView] }`.
- Raw row fields used: `id`, `kind`, `action`, `risk`, `reason`, `status`,
  `created_at`, plus card fields when present (`digest`, `choices`).
- `POST /approvals/{id}/ack` → `{ card }` (presenting only; no decision).
- `POST /approvals/{id}/resolve`:
  - Command kind: `{ approved: bool, confirm_action: "<row.action>" }`.
  - Schedule kind: `{ choice, confirm_proposal_digest, deny_reason?, include? }`.
  - 409 carries either a message or `{ status, outcome, decline_message }`.

### Lists and mutations

- Tasks: `GET /tasks?status=` → `{ tasks }`; `POST /tasks` `{objective, plan?,
  dependencies?, owner_agent?}` → task; `POST /tasks/{id}/run` →
  `{ success, task }`; `POST /tasks/{id}/cancel` → `{ cancelled }`.
- Agents: `GET /agents` → `{ agents }`; `POST /agents/delegate`.
- Skills: `GET /skills` → `{ skills }`; `POST /skills/{name}/run` `{arguments}` → `{ result }`.
- Memory: `GET /memory?limit=` → `{ memories }`; `POST /memory`
  `{content, category?, kind?, tags?, confidence?}`; `GET /memory/search?q=&limit=`
  → `{ results }`.
- Models: `GET /models/usage` → `{ usage }`; `POST /models/default`.
- Tools: `GET /tools` → `{ tools }`; `POST /tools/{name}/execute`
  `{arguments, dry_run?, approval_id?}` → ToolResult; 409 means approval
  required (body names the approval id); 429 carries `Retry-After`.
- Integrations: `GET /integrations`; `GET /integrations/catalog`;
  `POST /integrations/{channel}/enable|disable|verify`.
- Events: `GET /events?…` → `{ events, total, next_cursor, prev_cursor, has_more }`;
  `POST /events/stream-token` → single-use token; `GET /events/stream` (SSE,
  token in the URL) → `data: <Event JSON>` frames plus `: keep-alive` comments.
- Conversations: `GET /conversations` → rows with `id`, `channel`, `subject`,
  `created_at`, `updated_at`, `message_count`, `first_user`, `preview`,
  `preview_role`; `GET /conversations/{id}` → full transcript.

Error shape: FastAPI `{ "detail": … }` (string or object). The UI turns any
non-2xx into a human sentence with the recovery action, never a raw status.

### Attachments

`POST /attachments` `{ name, mime, data_base64, conversation_id? }` → metadata
`{ id, name, mime, size }`. Content is served at
`GET /attachments/{id}/content`.

## Module ownership map

One owner per file. Shared files are written only in the wave that owns them.

```
desktop/
  main.js                 shell owner (menu, windows, IPC, packaging hooks)
  preload.js              shell owner (the bridge allowlist)
  package.json            shell owner (scripts, electron-builder config)
  electron-builder.yml    shell owner (mac/win/linux targets, appId com.leo.desktop)
leo/interfaces/desktop/
  __init__.py             route owner
  routes.py               route owner (FastAPI router + static mounts)
  index.html              layout owner
  build.mjs               build owner (esbuild bundle + Tailwind CSS)
  package.json            build owner (renderer dependencies)
  tsconfig.json           build owner
  src/
    main.tsx              entry owner (mounts the shell)
    styles.css            design owner (Tailwind entry importing assets/)
    shell/Shell.tsx       shell owner (titlebar, sidebar, routing, health)
    shell/ViewContext.tsx shell owner (toast channel, header actions)
    shell/primitives.tsx  design owner (section, empty/error/loading, badge, stat, field)
    lib/api.ts            platform owner (typed fetch wrapper, SSE parser)
    lib/format.ts         platform owner (dates, bytes, tones)
    lib/markdown.tsx      platform owner (safe markdown-lite as React nodes)
    lib/icons.tsx         design owner (icon set)
    lib/useApi.ts         platform owner (request hook)
    lib/useHashRoute.ts   platform owner (hash routing)
    lib/bridge.ts         platform owner (preload bridge types)
    components/liquid-glass/  vendored verbatim (MIT) - never edited
    views/chat.tsx|css    chat owner
    views/tasks.tsx|css   tasks owner
    views/agents.tsx|css  agents owner
    views/skills.tsx|css  skills owner
    views/memory.tsx|css  memory owner
    views/models.tsx|css  models owner
    views/tools.tsx|css   tools owner
    views/approvals.tsx|css approvals owner
    views/integrations.tsx|css integrations owner
    views/events.tsx|css  events owner
    views/settings.tsx|css settings owner
  assets/
    tokens.css            design owner
    glass.css             design owner
    base.css              design owner
    components.css        design owner
    shell.css             layout owner (shell layout, sidebar, titlebar)
    views/shared.css      design owner (shared view primitives)
    views/<view>.css      per-view styles, imported by src/styles.css
    app/                  generated bundle - git-ignored, never edited
docs/desktop/
  CONTRACT.md             this file (foundation)
  DESIGN_BRIEF.md         foundation
  DESIGN_SYSTEM.md        foundation
  WAVES.md                build log
tests/
  test_desktop_renderer.py renderer static + contract tests (per-owner grep blocks)
```

## Slice protocol

Every slice agent must:

1. Own only the files listed for it. Never edit another slice's file.
2. Read `CONTRACT.md`, `DESIGN_SYSTEM.md` and the existing dashboard code
   (`leo/interfaces/static/ui/`) for behavior reference.
3. Use ES modules with relative imports; no build step.
4. Use design tokens only (`var(--…)`); no raw hex outside `tokens.css`.
5. Escape all server-derived text (use `textContent`, never `innerHTML` with
   untrusted data). Model/tool output renders as plain text (markdown-lite via
   `format.js`), never as HTML.
6. Handle empty, loading, error states, plus keyboard focus.
7. Keep functions small and commented where the behavior is non-obvious.
8. Run `node --check` on every JS file it writes and the renderer pytest file.
9. Report: files written, what was verified, what is stubbed.
