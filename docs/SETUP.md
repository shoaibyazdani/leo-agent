# LEO setup guide

[← Back to LEO](../README.md) · [One-command install](../README.md#quick-install) · [Security](../LEO_SECURITY.md)

Use this guide to configure an existing installation or set up LEO from source.

- [Installation options](#installation-options)
- [Terminal and dashboard](#terminal-and-dashboard)
- [Updates and restarts](#follow-an-update-in-chat)
- [ChatGPT on a VPS or local computer](#use-a-chatgpt-plan-on-a-personal-leo-host)
- [WhatsApp linking](#whatsapp-device-linking-and-chat-opt-in)
- [Model configuration](#model-configuration)
- [Agent persona](#agent-persona)
- [Safety and shell permissions](#safety)
- [Dashboard design](#design-system)

## Installation options

The [installers](../README.md#quick-install) download a pinned `uv` binary and verify its SHA-256 checksum.
They use it to provision Python 3.12 in a private virtual environment. If that fails,
they try an existing Python 3.11+ installation. Without Git, the installer downloads
a source archive. Use a Git checkout if you want to install updates from chat.

### Onboarding and keys

Run `leo onboard` to choose a provider, model, channels and startup service.
The wizard runs `leo doctor` at the end. Use the arrow keys in a terminal or
the numbered choices when prompted. Secret input is hidden.

On macOS, `leo onboard` wraps the LaunchAgent (`com.leo.agent`) in
`~/Applications/LEO Agent.app` (when `clang` and `codesign` are available) so
macOS privacy prompts identify **LEO Agent** instead of `python3.12`. Existing
macOS LaunchAgent installs created before this change keep `/bin/sh` until you
re-run `leo onboard` (and re-approve **LEO Agent** once in System Settings if
you previously granted `python3.12`).

LEO writes settings to `leo.yaml` and keys to `~/.config/leo/env` (mode `0600` on Unix).
For OpenRouter, the primary, fallback and vision slots use separate variables
so you can rotate each key independently. The default names are
`OPENROUTER_API_KEY`, `OPENROUTER_FALLBACK_1_API_KEY` and `OPENROUTER_VISION_API_KEY`.
The wizard also accepts `--fallback-key-env`, `--fallback-key`, `--vision-key-env` and `--vision-key`.

### Existing checkout and maintenance

From an existing checkout use `sh install.sh` or
`powershell -ExecutionPolicy Bypass -File install.ps1`. Set
`LEO_SKIP_ONBOARD=1` (or pass `-SkipOnboard`) to skip the wizard, then run
`leo onboard` yourself.

After setup, `leo doctor` runs seven pass/fail checks and exits non-zero on
failure. `leo doctor --fix` applies safe repairs, and `leo doctor --json`
prints the compact health snapshot. `leo model list --all` reads the live
provider catalog.

You can change one setting without repeating onboarding. Each edit validates the config, keeps a backup and writes keys to the private env file.

| Change | Command |
| --- | --- |
| Main model | `leo configure --model <id>` |
| Fallback model | `leo configure --fallback <id>` |
| Vision model | `leo configure --vision-model <id>` |
| Provider key | `leo configure --provider <slot> --key <value> [--key-env <NAME>]` |
| Telegram owner | `leo configure --channel telegram --telegram-owner <id>` |
| Remove WhatsApp | `leo configure --remove-channel whatsapp` |

### Install from source

```bash
git clone https://github.com/shoaibyazdani/leo-agent.git
cd leo-agent
sh install.sh
leo
```

`sh install.sh` creates the virtual environment, installs LEO, initializes local state
and puts a `leo` launcher on your PATH. After that, bare `leo` opens the
terminal chat.

If you already have a checkout and prefer to manage the virtual environment yourself, use `uv`.

```bash
uv venv --python 3.12 .venv
uv pip install -e .
uv run python -m leo.interfaces.cli chat
```

## Terminal and dashboard

`leo chat` (alias `leo tui`) streams replies (and concise reasoning summaries
when enabled), shows tool rows and approval gates live, and accepts `/help`, `/new`, `/model`,
`/reasoning` (interactive effort/scope/display menu), `/tools`, `/agents`,
`/approvals`, `/approve <id>`, `/deny <id>`. On a terminal it also has a
status bar and busy ticker, multi-line compose with history and a completion
popup, selectable approval panels, model/session/palette/agents panels, inline
`/steer`, shell mode, checkpoints and skins. See [docs/TUI.md](TUI.md).
Resume a session with `leo chat --conversation <id>`. `leo serve` starts the
dashboard and API on <http://127.0.0.1:8765>. `leo --help` lists every command.

### Add a provider from the terminal

This example adds OpenRouter and sets it as the default.

```bash
leo model presets
leo model add openrouter --preset openrouter --model openrouter/auto \
    --api-key-env OPENROUTER_API_KEY --default
```

LEO stores the variable name in the configuration. The key stays in your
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

### Upgrading a split installation

Stop the old services and check for
leftover LEO processes from the same installation before starting the new
version. Older processes do not participate in the new database locks.
Use one standalone `leo serve`, or one `leo gateway run` and one
`leo serve --worker` with the same database. Use `leo serve --no-inbound` for
an additional dashboard. Upgrade both sides together. The gateway rejects
claims from workers missing the current command protocol before leasing a turn.
For parallel chats, set worker `--concurrency` instead of starting extra
workers against the same database.

## Use a ChatGPT plan on a personal LEO host

### Telegram and headless VPS login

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

The official WhatsApp Cloud API needs Meta business credentials. For a personal
account, the steps below use the unofficial WhatsApp Web protocol (Baileys).
This carries a risk of account suspension. Review WhatsApp’s terms before linking.

```bash
# one-time: install the pinned Node bridge dependencies
(cd leo/integrations/whatsapp_bridge && npm ci)

leo whatsapp status                       # readiness + saved-credential check
leo whatsapp link                         # QR page. Scan from Linked devices
leo whatsapp serve --allow +15551234567   # answer that sender (repeatable)
```

`link` serves the QR on a short-lived `127.0.0.1` page. Credentials stay in
`.leo/whatsapp/default/` (git-ignored) and are never printed. `serve` runs until
Ctrl+C, gives each allowed sender a durable LEO conversation, and sends the
agent's reply back through the same linked session. It is fail closed: with no
`--allow` and no explicit `--allow-all`, it answers nobody. Messages from the
linked account itself are ignored (no reply loops), and groups need `--groups`.

Modern WhatsApp may address a contact by a privacy **LID** instead of their
phone number. `serve` matches the phone-number alternative when Baileys supplies
it. If the log shows `Ignored message from <digits>`, add those digits as a
second `--allow` (repeatable). Replies need the same model-provider environment
as `leo chat`. `LEO_OPENCODE_SESSION` is a non-secret per-instance ID, not a key.

LEO treats inbound text as untrusted. High-risk tool calls still require approval under the default policy.

## Model configuration

Use environment settings or create `leo.yaml`. In this example, replace the
endpoint and model with values from your provider and set the key in your environment.

```yaml
models:
  default: my-provider
  providers:
    my-provider:
      kind: anthropic-compatible   # or openai-compatible | mock
      base_url: https://provider.example/v1
      api_key_env: MY_API_KEY_ENV  # name of env var holding the secret
      model: exact-model-id-from-provider-docs
      # Declare only what the model really supports. `vision` routes image
      # attachments to this provider as image content blocks. Without it an
      # image turn fails with "no enabled provider satisfies the request".
      capabilities: [text, streaming, tools, structured, usage, vision]
```

Set `base_url` to the provider's API root, not a full operation URL. An
explicit numeric version path component, such as `/v1`, `/v1beta/openai`,
or `/api/paas/v4`, is preserved. Older host-root or custom gateway
configurations without a version keep the usual `/v1` default. The known
bare-root OpenAI-compatible presets for Perplexity and the legacy GitHub
Models endpoint use their unversioned operation paths; endpoint availability
depends on the provider. The model catalog and chat adapters use the same
root, without changing an existing saved configuration.

When `ANTHROPIC_BASE_URL` names LEO's OpenCode Go inference gateway
(`https://opencode.ai/inference/go/anthropic`) and `ANTHROPIC_AUTH_TOKEN` is
set, LEO automatically registers an `opencode-go` provider using those values,
including the gateway's required `x-opencode-session` header (from
`LEO_OPENCODE_SESSION`) and User-Agent. A token alone injects nothing, and the
IDE's Anthropic endpoint is deliberately ignored: LEO never adopts a shared
shell's endpoint as its own. The model ID is whatever the gateway expects. This
checkout's `leo.yaml` pins `opencode-go` to `deepseek-v4.1-flash` and also
lists the other 30 models returned by
`GET /inference/go/anthropic/v1/models`, each as its own provider named by the
exact model id. Change `models.default` to any of those keys — or pick one in
the dashboard's Model & providers dialog — to switch models. Per-model context
windows (256k–1.05M), vision flags and pricing come from models.dev's
`opencode-go` metadata. `escalation_limit: 0` keeps a failed turn from silently
moving to another model. Transient model failures (connection drops, timeouts,
429/5xx) retry on the same provider, then fail over to `models.fallback`, then
the turn loop re-issues the failed model call — bounded by `models.retry`
(defaults: 3 retries, 1s/2s/4s backoff capped at 8s, 90s / 8-attempt turn
recovery budget; see `leo.yaml`). Failover only has a target when `fallback`
names a different slot than `default`; completed tool steps are never re-run,
and an exhausted recovery can be resumed by sending `continue`. A provider name is a local routing key only — never put
a model alias in the provider slot or a different vendor's model ID in `model`,
or traffic goes to the wrong backend. `mock` provider is always available for
offline use and tests. Never put a secret value in config, prompts, logs or
tool output.

`leo onboard` offers both OpenCode surfaces as presets: `opencode-go` (the
inference gateway above, keyed by `ANTHROPIC_AUTH_TOKEN`) and `opencode-zen`
(the separate OpenAI-compatible pay-as-you-go endpoint at
`https://opencode.ai/zen/v1`, keyed by `OPENCODE_ZEN_API_KEY`). They are
different product paths. Pick the preset that matches the service you mean.
For `opencode-go`, the wizard mints `LEO_OPENCODE_SESSION` once and keeps it in
the private env file when it is not already set, so a fresh install has the
session header the gateway requires. The value stays out of `leo.yaml`.
Re-running setup keeps transport fields the preset does not model (headers,
context window, costs, timeouts) for the primary, fallback and vision slots.
The advanced model menus list the entire live catalog (the selector windows
long lists) and let you pick several fallbacks.

## Agent persona

The repository ships **empty templates only** in `agent/templates/`. LEO loads
`SOUL.md` (character), `USER.md` (operator profile) and `MEMORY.md` (durable
facts) from `$LEO_HOME` or `~/.config/leo`, in that order and with
8,000 / 1,375 / 2,200 character caps. Copy the templates into the runtime
location and edit the local copies. Check for existing files first to avoid overwriting them.

```sh
mkdir -p ~/.config/leo
cp -i agent/templates/SOUL.md agent/templates/USER.md agent/templates/MEMORY.md ~/.config/leo/
```

Never commit a personal persona. `AGENTS.md` and `IDENTITY.md` are optional
reference files and are not injected into the prompt. The loader is read-only. Durable memory writes stay in the SQLite memory module.

## Safety

The default server binds to `127.0.0.1`. High-risk actions require explicit
approval (`leo approval list` / `approve` / `deny`), and all permission decisions are
audited in the SQLite database at `.leo/data/leo.db`. Run `leo approval cleanup --older-than 24` to preview stale approvals.
Add `--apply` to expire them without deleting the audit records.

To bind beyond the local host, set `LEO_API_TOKEN` first. The CLI refuses an
exposed bind without it. Interactive API routes then require
`Authorization: Bearer <token>`. The dashboard has a session-only token field.
Provider webhooks authenticate with their own HMAC signatures and fail closed
when verification secrets are absent.

### Shell policy

The `shell` tool runs through the platform shell for agents with the
`development` scope (Coding, QA, Computer Operator) and for the unscoped chat
loop. Set the shell policy in `leo.yaml`.

```yaml
security:
  shell_enabled: true
  shell_mode: smart        # smart | manual | off
  deny_commands:           # always deny, before approvals
    - "git push --force*"
```

| Mode | Behavior |
| --- | --- |
| `smart` (default) | Runs recognized read-only commands and tests. Requests approval for risky or unknown commands. |
| `manual` | Requests approval for every permitted command. |
| `off` | Skips ordinary prompts for risky commands. |

Deny rules and built-in blocks for destructive commands still apply in every mode.
Shell approvals are single-use and bound to the exact command. Commands run
with the privileges of LEO’s OS user. Use a container for untrusted work.
The older `terminal` tool uses an allowlist and runs without a shell.

## Design system

The [WebUI styles](../leo/interfaces/static/ui/) share a theme across views.
Start with `theme.css` for tokens, `components.css` for controls and
`quiet-depth.css` for the final appearance. See the [design brief](ui-design.md)
and [screenshot gallery](gallery/).

The conversation view streams replies over `POST /chat/stream` (SSE via
`fetch`), shows live status and tool-call rows, supports Stop/cancel, and
accepts images and files through `POST /attachments`. The long-conversation
observer harness is documented in [scripts/README.md](../scripts/README.md).
