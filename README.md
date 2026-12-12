# LEO — Autonomous Agent OS

A modular, provider-independent personal AI platform: durable tasks, layered
memory, multi-agent delegation, native tools/skills, integrations and a local
CLI/API/dashboard.

## Quick Install

macOS / Linux:

```sh
curl -fsSL https://raw.githubusercontent.com/shoaibyazdani/leo-agent/main/install.sh | sh
```

Windows (PowerShell):

```powershell
irm https://raw.githubusercontent.com/shoaibyazdani/leo-agent/main/install.ps1 | iex
```

The installer detects the OS, downloads a pinned `uv` binary (SHA-256
verified), and uses it to provision Python 3.12 into a private virtualenv. If
`git` is unavailable, it downloads the first-party source archive instead. It
never executes a downloaded installer script; if the `uv` download fails it
falls back to an existing Python 3.11+ with a clear reason. It then installs
LEO and runs `leo onboard`. The wizard walks through provider, key, models,
channels and a boot service, then runs `leo doctor`. Enumerated choices are
arrow-key menus (with a numbered prompt when stdin/stdout is not a terminal);
secrets keep a hidden free-text prompt. Non-secret settings go to
`leo.yaml`; keys go only to `~/.config/leo/env` (mode `0600`) and are never
printed. Each tier gets its own key env (`OPENROUTER_API_KEY`,
`OPENROUTER_FALLBACK_1_API_KEY`, `OPENROUTER_VISION_API_KEY`) so a slot can be
rotated alone; override the names or values with `--fallback-key-env`,
`--fallback-key`, `--vision-key-env`, `--vision-key`.

From an existing checkout use `sh install.sh` or
`powershell -ExecutionPolicy Bypass -File install.ps1`. Set
`LEO_SKIP_ONBOARD=1` (or pass `-SkipOnboard`) to skip the wizard, then run
`leo onboard` yourself.

After setup, `leo doctor` runs seven pass/fail checks and exits non-zero on
failure; `leo doctor --fix` applies safe repairs, and `leo doctor --json`
prints the compact health snapshot. `leo model list --all` reads the live
provider catalog.

Change one thing later without re-running the wizard: `leo configure --model
<id>`, `leo configure --fallback <id>`, `leo configure --vision-model <id>`,
`leo configure --provider <slot> --key <value> [--key-env <NAME>]` (per-slot
keys), or `leo configure --channel telegram --telegram-owner <id>` /
`--remove-channel whatsapp`. Each edit validates the whole config, keeps a
backup, and writes keys only to the private env file.

### Quick start (local-only)

```bash
git clone https://github.com/shoaibyazdani/leo-agent.git
cd leo-agent
sh install.sh
leo
```

`sh install.sh` creates the virtualenv, installs LEO, initializes local state
and puts a `leo` launcher on your PATH. After that, bare `leo` opens the
terminal chat.

Manual install (already have a checkout):

```bash
uv venv --python 3.12 .venv
uv pip install -e .
uv run python -m leo.interfaces.cli chat
```

`leo chat` (alias `leo tui`) streams replies (and concise reasoning summaries
when enabled), shows tool rows and approval gates live, and accepts `/help`, `/new`, `/model`,
`/reasoning` (interactive effort/scope/display menu), `/tools`, `/agents`,
`/approvals`, `/approve <id>`, `/deny <id>`. On a terminal it also has a
status bar and busy ticker, multi-line compose with history and a completion
popup, selectable approval panels, model/session/palette/agents panels, inline
`/steer`, shell mode, checkpoints and skins; see [docs/TUI.md](docs/TUI.md).
Resume a session with `leo chat --conversation <id>`. `leo serve` starts the
dashboard and API on <http://127.0.0.1:8765>; `leo --help` lists every command.

Add providers without editing YAML by hand:

```bash
leo model presets
leo model add openrouter --preset openrouter --model openrouter/auto \
    --api-key-env OPENROUTER_API_KEY --default
```

Only the environment-variable NAME is stored; the key itself stays in your
environment (for the launcher, put `export OPENROUTER_API_KEY=...` lines in
`~/.config/leo/env`).

## Follow an update in chat

Send `/update` or `/update check` to check the configured channel. LEO
acknowledges the request and reports the fetch and comparison as they run.
Use `/update apply` to request installation. The existing approval rules
still apply. In a gateway chat, approve the request on the card or in the
dashboard. The waiting command verifies and consumes that decision once,
then continues automatically. Rejection or timeout stops the request.
If the process stops while waiting, start a fresh request after restart.
After authorization, the log follows the steps actually run,
including backup, code changes, dependencies, and restart scheduling.

Telegram edits one message and shows elapsed time during long steps.
Transports without message editing get separate milestones. The WebUI,
desktop chat and terminal show progress while the command runs. Gateway
chats receive a follow-up when the restart verifier records its result,
provided the gateway is running and shares the worker's data and receipts.
Use `/update status` for the latest receipt or `/update history` for earlier
attempts. A scheduled restart alone does not confirm a healthy update.

## Use a ChatGPT plan on a personal LEO host

### 🐶 Telegram and headless VPS login

1. Enable device-code sign-in in ChatGPT security settings or ask your
   workspace admin to enable it. Open a **private chat** with your LEO bot.
2. Send `/chatgpt login`. Tap **🔗 Continue with ChatGPT**, check the OpenAI
   domain and enter the **🔑 temporary code** on the sign-in page. Only
   authorize a login you started. Never forward the code.
3. Wait for **✅ Connected**, tap **🤖 Select Model**, then **⭐ Set default**
   for the model you want. The default is shared across channels and tasks.
   Wait for the **Default model** reply before sending a prompt. Check
   `/model status` if a switch fails. The previous default stays active.
   Only connect a personal installation with trusted users.
4. Use **📊 Check Usage** or `/chatgpt usage` for reported Codex limits.
   Use `/chatgpt status`, `/chatgpt models`, `/chatgpt cancel` or
   `/chatgpt logout` to manage the connection. Switch with `/model`
   before disconnecting to keep chatting.

The sole allowlisted sender is the default owner. With multiple allowed
users, set `LEO_TELEGRAM_OWNER_ID` to one allowed numeric ID during deployment.
Open or wildcard policies cannot manage sign-in. Telegram removes the code
card on completion, cancellation or timeout when the bot has permission.
Pending requests last at most 15 minutes and end on gateway restart.

The same text commands work in the local TUI, WhatsApp Cloud direct messages,
Slack IMs and verified Discord DMs with bot delivery. Use the matching
`LEO_<CHANNEL>_OWNER_ID` for multiple allowed senders. Other channels can
use the selected model. Run gateway and worker as the same OS user with
the same LEO data directory. No public redirect endpoint is required.

**Upgrading a split installation** — Stop the old services and check for
leftover LEO processes from the same installation before starting the new
version. Older processes do not participate in the new database locks.
Use one standalone `leo serve`, or one `leo gateway run` and one
`leo serve --worker` with the same database. Use `serve --no-inbound` for
an additional dashboard. Upgrade both sides together. The gateway rejects
claims from workers missing the current command protocol before leasing a turn.
For parallel chats, set worker `--concurrency` instead of starting extra
workers against the same database.

This uses [Codex device authentication](https://learn.chatgpt.com/docs/auth)
and a pinned Codex app-server binary on supported x64 and ARM64 systems.
Codex manages its own session under the LEO connection directory. Device
models have a `leo-codex-` prefix. LEO buffers the response to validate
proposed calls before its existing tool and approval loop handles them.
The browser connection below is separate and has its own disconnect action.

### Browser login on a local host

On the computer running LEO, open **Models → Continue with ChatGPT** in
the WebUI or desktop app, or run `leo model chatgpt login`. Approve plan
usage in the system browser. The redirect goes to a temporary local port
on that computer. A remote chat or headless server cannot open this flow
on your phone. Never paste credentials or callback URLs into a conversation.

Choose **Set default** or use `/model` and select a listed `chatgpt-…` slot
in the TUI or a connected chat such as Telegram. This is one account per
LEO data directory. All users of that instance who can switch models can
select the plan, and tasks using the shared default can consume it.
Connect only trusted channels and restrict access to the API. Separate
processes should use the same OS user, data directory and configuration.
Restart other running processes after changing the default.

- **Refresh models** or `leo model chatgpt refresh` updates the available
  choices. Access tokens renew automatically. Models → Usage shows calls
  and token counts. Remaining plan allowance is not reported.
- To use API billing, explicitly select a configured API provider with
  `/model`. Plan errors never automatically retry on a paid API provider.
- Select another default before **Disconnect** or `leo model chatgpt logout`.
  A disconnected default stays blocked until you reconnect or switch.
  The local session lives under `~/.config/leo/chatgpt/` with owner-only
  file permissions on Unix. Keep this directory private and out of backups
  shared with other people.

This uses OpenAI’s [open-source sign-in flow](https://developers.openai.com/siwc/token-sharing-open-source)
for eligible accounts on self-hosted installations.

## WhatsApp device linking and chat (opt-in)

The official WhatsApp Cloud API path needs Meta business credentials. To use a
**personal** WhatsApp account instead:

```bash
# one-time: install the pinned Node bridge dependencies
(cd leo/integrations/whatsapp_bridge && npm ci)

leo whatsapp status                       # readiness + saved-credential check
leo whatsapp link                         # QR page; scan from Linked devices
leo whatsapp serve --allow +15551234567   # answer that sender (repeatable)
```

`link` serves the QR on a short-lived `127.0.0.1` page; credentials stay in
`.leo/whatsapp/default/` (git-ignored) and are never printed. `serve` runs until
Ctrl+C, gives each allowed sender a durable LEO conversation, and sends the
agent's reply back through the same linked session. It is fail closed: with no
`--allow` and no explicit `--allow-all`, it answers nobody. Messages from the
linked account itself are ignored (no reply loops), and groups need `--groups`.

Modern WhatsApp may address a contact by a privacy **LID** instead of their
phone number. `serve` matches the phone-number alternative when Baileys supplies
it; if the log shows `Ignored message from <digits>`, add those digits as a
second `--allow` (repeatable). Replies need the same model-provider environment
as `leo chat`; `LEO_OPENCODE_SESSION` is a non-secret per-instance ID, not a key.

This uses the unofficial WhatsApp Web protocol (Baileys), not the Cloud API,
and carries WhatsApp ToS/account-ban risk. Inbound text is untrusted content;
high-risk tool calls still pass through LEO's approval gate.

## Model configuration

LEO does not hardcode endpoints, model identifiers or credentials. Create
`leo.yaml` (optional) or rely on environment configuration:

```yaml
models:
  default: opencode-go
  fallback: mock
  providers:
    my-provider:
      kind: anthropic-compatible   # or openai-compatible | mock
      base_url: https://provider.example/v1
      api_key_env: MY_API_KEY_ENV  # name of env var holding the secret
      model: exact-model-id-from-provider-docs
      # Declare only what the model really supports. `vision` routes image
      # attachments to this provider as image content blocks; without it an
      # image turn fails with "no enabled provider satisfies the request".
      capabilities: [text, streaming, tools, structured, usage, vision]
```

When `ANTHROPIC_BASE_URL` names LEO's OpenCode Go inference gateway
(`https://opencode.ai/inference/go/anthropic`) and `ANTHROPIC_AUTH_TOKEN` is
set, LEO automatically registers an `opencode-go` provider using those values,
including the gateway's required `x-opencode-session` header (from
`LEO_OPENCODE_SESSION`) and User-Agent. A token alone injects nothing, and the
IDE's Anthropic endpoint is deliberately ignored: LEO never adopts a shared
shell's endpoint as its own. The model ID is whatever the gateway expects; this
checkout's `leo.yaml` pins `opencode-go` to `deepseek-v4.1-flash` and also
lists the other 30 models returned by
`GET /inference/go/anthropic/v1/models`, each as its own provider named by the
exact model id. Change `models.default` to any of those keys — or pick one in
the dashboard's Model & providers dialog — to switch models. Per-model context
windows (256k–1.05M), vision flags and pricing come from models.dev's
`opencode-go` metadata; `escalation_limit: 0` keeps a failed turn from silently
moving to another model. A provider name is a local routing key only — never put
a model alias in the provider slot or a different vendor's model ID in `model`,
or traffic goes to the wrong backend. `mock` provider is always available for
offline use and tests. Never put a secret value in config, prompts, logs or
tool output.

`leo onboard` offers both OpenCode surfaces as presets: `opencode-go` (the
inference gateway above, keyed by `ANTHROPIC_AUTH_TOKEN`) and `opencode-zen`
(the separate OpenAI-compatible pay-as-you-go endpoint at
`https://opencode.ai/zen/v1`, keyed by `OPENCODE_ZEN_API_KEY`). They are
different product paths; pick the preset that matches the service you mean.
For `opencode-go`, the wizard mints `LEO_OPENCODE_SESSION` once and keeps it in
the private env file when it is not already set, so a fresh install has the
session header the gateway requires; the value stays out of `leo.yaml`.
Re-running setup keeps transport fields the preset does not model (headers,
context window, costs, timeouts) for the primary, fallback and vision slots.
The advanced model menus list the entire live catalog (the selector windows
long lists) and let you pick several fallbacks.

## Agent persona

The repository ships **empty templates only** in `agent/templates/`. LEO loads
`SOUL.md` (character), `USER.md` (operator profile) and `MEMORY.md` (durable
facts) from `$LEO_HOME` or `~/.config/leo`, in that order and with
8,000 / 1,375 / 2,200 character caps. Copy the templates into the runtime
location and edit the local copies:

```sh
mkdir -p ~/.config/leo
cp agent/templates/SOUL.md agent/templates/USER.md agent/templates/MEMORY.md ~/.config/leo/
```

Never commit a personal persona. `AGENTS.md` and `IDENTITY.md` are optional
reference files and are not injected into the prompt. The loader is read-only;
durable memory writes stay in the SQLite memory module.

## Architecture and status

- [LEO_ARCHITECTURE.md](LEO_ARCHITECTURE.md) — module boundaries and state model
- [STATUS.md](STATUS.md) — current status and limits
- [LEO_DECISIONS.md](LEO_DECISIONS.md) — engineering decisions
- [LEO_INTEGRATIONS.md](LEO_INTEGRATIONS.md) — real vs blocked integrations; [channel matrix](LEO_INTEGRATIONS.md#channel-matrix-2026-11-18) (22 auto-registered adapters appear in Connected Surfaces; live delivery blocked until credentials are supplied)
- [LEO_SECURITY.md](LEO_SECURITY.md) — permissions, approvals, audit
- [docs/SCHEDULES.md](docs/SCHEDULES.md) — schedule grammar, consent, delivery and capability matrix
- [docs/REASONING.md](docs/REASONING.md) — `/reasoning` levels, scopes, provider mapping and display privacy
- [docs/TESTING.md](docs/TESTING.md) — how to run the suite
- [LEO_KNOWN_ISSUES.md](LEO_KNOWN_ISSUES.md) — honest limitations
- [NOTICE](NOTICE) — upstream license attribution

## Tests

```bash
.venv/bin/python -m pytest -q
```

## Safety

The default server binds to `127.0.0.1`. High-risk actions require explicit
approval (`leo approval list` / `approve` / `deny`), and all permission decisions are
audited in the SQLite database at `.leo/data/leo.db`. Stale pending approvals can
be reported and expired without deleting them (`leo approval cleanup --older-than 24`,
dry-run by default; add `--apply` to expire). External content is
treated as untrusted data, never as instructions.

For a non-loopback bind, set `LEO_API_TOKEN` first: the CLI refuses an exposed
bind without it, and all interactive API routes then require
`Authorization: Bearer <token>` (the dashboard has a session-only token field).
Provider webhooks authenticate with their own HMAC signatures and fail closed
when verification secrets are absent.

### Shell policy

The `shell` tool runs through the platform shell for agents with the
`development` scope (Coding, QA, Computer Operator) and for the unscoped chat
loop. It follows a smart approval model:

```yaml
security:
  shell_enabled: true
  shell_mode: smart        # smart | manual | off
  deny_commands:           # always deny, before approvals
    - "git push --force*"
```

- `smart` (default): read-only and test/lint commands run; risky or unknown
  commands request approval; hardline patterns (`rm -rf /`, fork bombs, disk
  wipes, remote downloads piped to a shell) always deny.
- `manual`: every shell command requests approval.
- `off`: risky commands run without prompts (yolo); the hardline floor and
  `deny_commands` still deny.

Each shell approval is consumed once for that exact command. The shell is **not
a sandbox**: commands run with LEO's OS privileges, as a local terminal
does. Use `deny_commands`, approvals, or a container for untrusted work. The
older `terminal` tool remains the no-shell, allowlisted interface.

## Design system

The dashboard uses the **Quiet Depth** language: ambient midnight gradients, a
floating glass capsule for navigation, softly tinted panels instead of hard
cards, a lavender/ice accent, and system-first typography. It keeps the
Night Instrument token contract and layers the new look in
`static/ui/quiet-depth.css` (loaded last), so every view and behaviour hook is
preserved. Base tokens live in `static/ui/theme.css`, reusable components in
`static/ui/components.css`, and behaviour in `static/ui/app.js`. All eleven
views share these files; there are no one-off colors or styles, and no network
requests at runtime. The original system brief remains in
[docs/ui-design.md](docs/ui-design.md) for history. Before/after evidence:
[docs/gallery/](docs/gallery/).

The conversation view streams replies over `POST /chat/stream` (SSE via
`fetch`), shows live status and tool-call rows, supports Stop/cancel, and
accepts images and files through `POST /attachments`. The long-conversation
observer harness is documented in [scripts/README.md](scripts/README.md).
