"""User-visible strings for the terminal UI, in one catalog.

Every user-facing word the TUI prints goes through this module. Renderers ask
for a key; they never embed prose. English is the only catalog today, but the
lookup is indirect (``t("banner.title")``) so a second language is a new
mapping, not a sweep through the renderers.

Formatting is ``str.format`` with named placeholders. An unknown key returns
the key itself and a missing placeholder leaves the template unchanged: a
catalog mistake must never crash a running turn.
"""

from __future__ import annotations

from typing import Any, Mapping


#: Rotating placeholder hints shown when the composer is empty. A different
#: one is chosen per launch (see ``placeholder_for_launch``).
PLACEHOLDERS: tuple[str, ...] = (
    "Ask LEO anything — /help lists every command",
    "Describe a task; LEO will plan and run it",
    "Type /ap for approved actions, or just start typing",
    "Paste a stack trace to have LEO diagnose it",
    "Ask about your files: “what changed in this repo today?”",
    "Type /model to switch models, /skin to switch palettes",
    "Ctrl+G opens your $EDITOR for a long message",
)

#: Busy-face ticker frames (R36). Plain ASCII/Unicode that every terminal has.
BUSY_FACES: tuple[str, ...] = ("◐", "◓", "◑", "◒")
BUSY_VERBS: tuple[str, ...] = (
    "Thinking", "Working", "Reasoning", "Reading", "Writing", "Checking",
)

# Two pixel rows per terminal cell. Dots preserve the terminal background.
PUPPY = (
    ".....vvv................",
    "...vvlllv...............",
    "..vlllllpv...ppppp......",
    ".vlppppppppplllllppvv...",
    "vpppppvpplllllllpppvvv..",
    "vpppvvpppppppppppppvvvv.",
    ".vvvd.pppkkpppppkkpvvpvv",
    "..dd..pppkkpppkkppppvppv",
    "......pppkkpppppppppvppv",
    "......ppssppwwwppsspvppv",
    "......pppwwkkkwwppp.vvv.",
    "......vppwwwkwwwppv.....",
    ".......vpwkwkwkwpv......",
    "........vpwkwkwpv.......",
    ".........vpppppv........",
    "...........vvv..........",
)

STRINGS: dict[str, str] = {
    # -- banner ----------------------------------------------------------
    "banner.wordmark": "LEO",
    "banner.title": "terminal chat",
    # Brand mark: the puppy. Every line is 12 cells wide; keep it that way
    # so the banner stays aligned. The open eye and wink echo the site logo.
    "banner.logo": (
        "  __    __  \n"
        " /  \\__/  \\ \n"
        "(  o    <  )\n"
        "(    ▽     )\n"
        " \\   ‿   /  \n"
        "  \\_____/   "
    ),
    "banner.model": "model",
    "banner.cwd": "cwd",
    "banner.conversation": "conversation",
    "banner.counts": "{tools} tools · {skills} skills · {agents} agents",
    "banner.hint": "Type /help for commands. /stop or Ctrl+C interrupts a turn.",
    "banner.new_conversation": "(new)",
    # -- composer / prompt ------------------------------------------------
    "prompt.you": "you ›",
    "prompt.continuation": "… ",
    "prompt.shell": "!",
    "composer.queued": "(queued for the next turn)",
    "composer.joined": "(added to the running turn)",
    "composer.queue.edit_hint": "↑/↓ choose · Enter edit · Esc cancel · Ctrl+K dequeue",
    "composer.paste_chip": "📎 pasted {lines} lines — Ctrl+P to expand",
    "composer.ghost_hint": "Tab accepts",
    "composer.stash.saved": "draft stashed",
    "composer.stash.restored": "draft restored",
    "composer.draft.discarded": "draft discarded — Up recalls it",
    "composer.nothing_to_stash": "no draft to stash",
    # -- response box ----------------------------------------------------
    "response.header": "LEO",
    "response.header_timed": "LEO · {time}",
    "response.user_echo": "● {text}",
    "response.markdown_note": "",
    "last.empty": "no finished answer yet",
    # -- thinking --------------------------------------------------------
    "thinking.live": "Thinking ({chars} chars)",
    "thinking.done": "Thinking ({chars} chars, {seconds}s)",
    "thinking.collapsed": "Thinking ({chars} chars)",
    "thinking.live_prefix": "◇ thinking",
    "thinking.none": "nothing to collapse — no thinking yet",
    # -- tools -----------------------------------------------------------
    "tool.running": "⚙ {name}",
    "tool.running_with_args": "⚙ {name} {args}",
    "tool.ok": "✓ {name} — {duration}",
    "tool.error": "✗ {name} — {detail}",
    "tool.error_with_duration": "✗ {name} — {detail} ({duration})",
    # -- turn footer -----------------------------------------------------
    "footer.base": "— {status}",
    "footer.provider": "— {status} · {provider}",
    "footer.elapsed": "— {status} · {provider} · {elapsed}",
    "footer.tokens": "{tokens} tokens",
    "footer.context": "ctx {pct}%",
    # -- status bar ------------------------------------------------------
    "status.context": "ctx {pct}%",
    "status.context_bare": "{pct}%",
    "status.elapsed": "{elapsed}",
    "status.idle": "idle {elapsed}",
    "status.tokens": "{tokens} tok",
    "status.latency": "{seconds}s",
    "status.compactions": "⤓{count}",
    "status.tasks": "⚙{count}",
    "status.subagents": "⧉{count}",
    "status.busy": "{face} {verb} {elapsed}",
    "status.off": "",
    # -- approvals -------------------------------------------------------
    "approval.title": "Approval needed",
    "secret.title": "Protected input",
    "secret.hint": "hidden as you type · enter submits · esc cancels",
    "secret.cancelled": "protected input cancelled",
    "secret.unavailable": "this surface has no protected prompt for secrets",
    "approval.card_title": "⏰ {title}",
    "approval.expires": "expires in {seconds}s",
    "approval.expired": "expired",
    "approval.choices": "choices: {choices}",
    "approval.page": "[page {page}/{total}]",
    "approval.jobs": "[ ] {index}. {name} ({status})",
    "approval.jobs_hint": "keep some: /approve <id> <choice> 1,3   (or 'all')",
    "approval.hint": "↑/↓ or number · Enter decide · Esc deny",
    "approval.tell_label": "No, and tell LEO what to do instead",
    "approval.tell_prompt": "Tell LEO what to do instead ›",
    "approval.tell_empty": "Type an instruction, or press Esc to cancel.",
    "approval.deny_reason_prompt": "Reason (optional, Enter to deny) ›",
    "approval.deny_reason_hint": "Enter denies · Esc returns to the choices",
    "approval.decided": "{choice} {approval_id}",
    "approval.denied": "denied {approval_id}",
    "approval.failed": "could not decide {approval_id}: {error}",
    "approval.tell_sent": "instruction sent to the running turn",
    "approval.tell_queued": "instruction queued for the next model step",
    "approval.tell_unavailable": "no running turn to steer; denying only",
    "approval.required": "⚠ approval required for {name}: {reason}",
    "approval.needed": "⚠ {sentence}",
    "approval.command": "Command: {command}",
    "approval.preview": "(stored preview; the full command is not kept)",
    "approval.fact": "• {fact}",
    "approval.why": "Why: {why}",
    "approval.meta": "{risk} risk · {tool}",
    "approval.how": "/approve {id}   or   /deny {id}",
    "approval.how_choice": "/approve {id} <choice>   or   /deny {id}",
    "approval.card_unavailable": "{id}  {action}  risk={risk}  (card body unavailable)",
    "approval.row": "{id}  {action}  risk={risk}  requested_by={requested_by}",
    # -- update confirmation --------------------------------------------
    "update.title": "Update LEO",
    "update.body": (
        "This will check the release channel, install the update and restart LEO."
    ),
    "update.body_detail": (
        "The conversation is kept; the session returns when the new version "
        "is verified."
    ),
    "update.choice.apply": "Update Now -- install and restart",
    "update.choice.cancel": "Cancel -- keep this session",
    "update.hint": "Type 1/2, or use ↑/↓ then Enter. Esc cancels.",
    "update.cancelled": "update cancelled -- nothing changed",
    # -- steer / stop ----------------------------------------------------
    "steer.sent": "↪ steering the running turn",
    "steer.empty": "usage: /steer <correction>",
    "steer.no_turn": "no turn is running — type the message normally",
    "steer.queued": "↪ queued for the next model step",
    "steer.too_long": "the correction is too long (max {limit} chars)",
    "steer.failed": "could not steer the turn: {error}",
    "stop.requested": "⏹ stop requested — this turn ends at its next step",
    "stop.none": "no turn is running",
    "stop.nothing_yet": "nothing is running yet",
    "interrupt.once": "Ctrl+C again within 2s to exit",
    # -- commands --------------------------------------------------------
    "command.unknown": "unknown command /{name} — /help",
    "command.new": "new conversation",
    "command.id": "(none yet)",
    "command.usage": "usage: /{name} {args}",
    "command.no_pending": "no pending approvals",
    "command.approvals.failed": "failed: {error}",
    "command.approvals.ok": "{verb} {approval_id}",
    "command.approvals.batch": (
        "This card lists several jobs: name the ones to keep, "
        "e.g. /approve <id> once 1,3 (or 'all')."
    ),
    "command.approvals.batch_bad": "include must be job numbers, e.g. 1,3 or 'all'",
    "command.skin.current": "skin: {name}",
    "command.skin.set": "skin: {name}",
    "command.skin.unknown": "unknown skin {name} — available: {names}",
    "command.model.status": (
        "default={default}  routable={routable}  simulated={simulated}"
    ),
    "command.tools.count": "{count} tools: {names}",
    "command.agents.count": "{count} agents: {names}",
    "command.voice.unavailable": "voice commands are not available here",
    "command.voice.result": "{message}",
    "command.help.help": "list every command",
    "command.help.new": "start a new conversation",
    "command.help.id": "show the conversation id",
    "command.help.model": "model status / picker (Ctrl+O)",
    "command.help.tools": "registered tools",
    "command.help.agents": "registered agents",
    "command.help.approvals": "pending approvals",
    "command.help.approve": "decide a pending gate",
    "command.help.deny": "deny a pending gate",
    "command.help.stop": "stop the running turn",
    "command.help.voice": "spoken replies on/off",
    "command.help.quit": "leave the chat",
    "command.help.steer": "correct the turn that is running now",
    "command.help.thinking": "collapse or expand the thinking section (Ctrl+Y)",
    "command.help.last": "show the last finished answer again",
    "command.help.skin": "switch terminal palettes",
    "command.help.resume": "list or resume recent conversations",
    "command.help.palette": "command palette (Ctrl+P)",
    "command.help.checkpoints": "list conversation checkpoints",
    "command.help.checkpoint": "save a conversation checkpoint now",
    "command.help.rewind": "fork to an earlier checkpoint",
    "command.help.rollback": "alias of /rewind",
    "command.help.queue": "show queued messages",
    "command.help.drafts": "list stashed drafts",
    "command.help.goal": "show the active goal",
    # -- errors (R33: what happened + what to do) ------------------------
    "error.prefix": "LEO couldn't finish that.",
    "error.rate_limit": (
        "The model provider is rate-limiting requests right now. Wait a minute "
        "and press Enter to retry, or switch models with /model."
    ),
    "error.auth": (
        "The provider rejected LEO's credentials. Run `leo onboard` to set the "
        "API key for {provider}, then retry."
    ),
    "error.network": (
        "LEO could not reach the model provider. Check your connection, then "
        "press Enter to retry."
    ),
    "error.timeout": (
        "The model did not answer in time. Press Enter to retry, or try a "
        "smaller request."
    ),
    "error.no_provider": (
        "No model provider is configured. Run `leo onboard` to add one."
    ),
    "error.context": (
        "This conversation is too long for the model's context window. LEO can "
        "compact it — run /compact, then retry."
    ),
    "error.tool_failed": (
        "A tool the turn needed failed. The transcript shows which one; retry "
        "or adjust the request."
    ),
    "error.unknown": (
        "Something went wrong while running the turn. The full error is in the "
        "log; press Enter to retry."
    ),
    "error.detail": "Details: {detail}",
    # -- panels ----------------------------------------------------------
    "panel.close_hint": "Esc closes",
    "panel.model.title": "Switch model",
    "panel.model.providers": "Providers",
    "panel.model.models": "Models — type to filter",
    "panel.model.effort": "Reasoning effort",
    "panel.model.current": "← current",
    "panel.model.paste_key": "Paste the {provider} API key to activate",
    "panel.model.scope_session": "scope: session",
    "panel.model.scope_global": "scope: global",
    "panel.model.unavailable": "not configured",
    "panel.sessions.title": "Sessions — Enter resume · n new · d close",
    "panel.sessions.empty": "no conversations yet",
    "panel.sessions.new": "new session",
    "panel.palette.title": "Commands — type to filter",
    "panel.agents.title": "Agents — live activity",
    "panel.agents.empty": "no active agents",
    "panel.drafts.title": "Drafts — Enter restore · d delete",
    "panel.drafts.empty": "no stashed drafts",
    "panel.goals.title": "Goals",
    "panel.goals.empty": "no active goal",
    "panel.goals.progress": "{used}/{limit} turns · {status}",
    "panel.todos.title": "Plan",
    "panel.todos.empty": "no plan for this turn",
    "panel.todos.item": "{mark} {text}",
    "panel.queue.title": "Queued messages",
    "panel.queue.hint": "↑/↓ choose · Enter edit · Esc cancel · Ctrl+K dequeue",
    "panel.queue.delete_hint": "message removed from the queue",
    "panel.queue.dequeued": "dequeued: {text}",
    "panel.select_hint": "↑/↓ move · Enter select · Esc close",
    "completion.no_matches": "no matching commands",
    "completion.unavailable": "unavailable",
    "panel.select.empty": "nothing here yet",
    # -- sessions / resume ----------------------------------------------
    "resume.title": "Recent conversations — type a number to resume, /resume again to cancel",
    "resume.empty": "no recent conversations",
    "resume.row": "{index}. {when}  {preview}",
    "resume.armed": "type a number 1-{count} to resume, Esc to cancel",
    "resume.cancelled": "resume cancelled",
    "resume.invalid": "no conversation at that number",
    "resume.resumed": "resumed conversation {id}",
    "resume.when.just_now": "just now",
    "resume.when.minutes_ago": "{minutes}m ago",
    "resume.when.hours_ago": "{hours}h ago",
    "resume.when.days_ago": "{days}d ago",
    # -- checkpoints / rewind -------------------------------------------
    "checkpoint.list_title": "Checkpoints",
    "checkpoint.empty": "no checkpoints yet",
    "checkpoint.row": "{index}. {when}  {label}",
    "checkpoint.created": "checkpoint {index} saved",
    "checkpoint.rewound": "rewound to checkpoint {index}",
    "checkpoint.unknown": "no checkpoint at that number",
    "checkpoint.confirm": "Rewind to checkpoint {index}? This restores the transcript boundary. [y/N]",
    # -- voice -----------------------------------------------------------
    "voice.off": "not configured — set display.voice_record_command",
    "voice.recording": "● recording — press Ctrl+B to transcribe",
    "voice.cap_stopped": "recording stopped at the {seconds}s cap",
    "voice.transcribing": "transcribing…",
    "voice.empty": "no speech detected",
    "voice.inserted": "transcribed {chars} chars",
    "voice.failed": "transcription failed: {error}",
    # -- shell mode ------------------------------------------------------
    "shell.running": "! {command}",
    "shell.empty": "usage: !<command>",
    "shell.failed": "command failed ({code})",
    "shell.interpolated": "inserted {chars} chars from !{command}",
    "shell.truncated": "…[{chars} chars truncated]…",
    # -- misc ------------------------------------------------------------
    "check.operator_denied": "operator only",
    "quit.bye": "bye",
    "editor.not_set": "$EDITOR is not set",
    "session.close_unsupported": (
        "closing sessions is not supported yet — use /new for a fresh one"
    ),
    "model.scope": "scope: {scope}",
    "help.count": "\n{count} commands available:",
    "help.title": "LEO terminal chat",
    "help.body": (
        "[bold]LEO terminal chat[/bold]\n\n"
        "  Type a message and press Enter. Shift+Enter or a trailing \\ inserts a\n"
        "  new line. Streaming replies, thinking, tool rows and approval gates are\n"
        "  shown live. Ctrl+C interrupts the current turn.\n\n"
        "[bold]Commands[/bold]\n"
        "  /help              this help\n"
        "  /new               start a new conversation\n"
        "  /resume [n]        list recent conversations, or resume one by number\n"
        "  /id                show the current conversation id\n"
        "  /model             model picker (Ctrl+O)\n"
        "  /skin [name]       switch palettes\n"
        "  /tools             registered tools\n"
        "  /agents            registered specialist agents\n"
        "  /approvals         pending high-risk approvals\n"
        "  /approve <id> [once|session|always]   decide a pending gate (operator)\n"
        "  /deny <id> [reason]                  deny a pending gate\n"
        "  /steer <text>      correct the turn that is running now\n"
        "  /thinking           collapse or expand the live thinking (Ctrl+Y)\n"
        "  /last               show the last finished answer again\n"
        "  /palette           command palette (Ctrl+P)\n"
        "  /checkpoints       list conversation checkpoints\n"
        "  /checkpoint        save a checkpoint now\n"
        "  /rewind N          fork to checkpoint N (alias /rollback)\n"
        "  /queue /drafts     queued messages and stashed drafts\n"
        "  /goal              progress of the active goal\n"
        "  /stop              stop the turn that is running now\n"
        "  /voice [on|off|tts|status]           toggle spoken replies (text-to-speech)\n"
        "  /quit or /exit     leave the chat\n"
    ),
    # -- Ink frontend (T8) ------------------------------------------------
    # The full-screen client asks the protocol for these keys; the Python
    # catalog stays the single source of prose for both terminal surfaces.
    "ink.approval.title": "approval · {title}",
    "ink.approval.hint.command": "[y] approve  [n] deny  [t] tell  [esc] later",
    "ink.approval.hint.card": "number selects · enter confirms · t tells · esc defers",
    "ink.approval.tell.prompt": "tell LEO what to do instead:",
    "ink.approval.tell.hint": "enter steers the turn and denies · esc back",
    "ink.approval.tell.empty": "write an instruction first",
    "ink.approval.tell.sent": "instruction steered · approval denied",
    "ink.approval.jobs.hint": (
        "jobs to keep · space toggle · a pending · n none · enter approve · esc back"
    ),
    "ink.approval.jobs.selected": "selected {selected} / {total}",
    "ink.approval.jobs.fixed": " · fixed",
    "ink.approval.jobs.none": "select at least one job",
    "ink.composer.placeholder": "ask LEO · / for commands · ! for shell",
    "ink.welcome.intro": "LEO — personal agent for your shell, files, and workflows.",
    "ink.welcome.try": "Try asking:",
    "ink.welcome.example.1": "  • Summarize the recent git changes in this repo",
    "ink.welcome.example.2": "  • Find what is using disk space here",
    "ink.welcome.example.3": "  • Draft a daily check-in schedule",
    "ink.welcome.hints": "/help for commands · Ctrl+O to pick a model",
    "ink.status.ready": "ready",
    "ink.status.hint": "^Y fold · ^T tools · ^C exit",
    "ink.status.press_again": "press Ctrl+C again to exit",
    "ink.status.new_conversation": "new conversation",
    "ink.status.resumed": "resumed {id}",
    "ink.status.cancelling": "cancelling…",
    "ink.error.stream": "stream disconnected: {error}",
    "ink.status.disconnected": "disconnected",
    "ink.error.stream_eof": "stream disconnected: event stream ended; restart LEO TUI to continue",
    "ink.error.stream_submit": "event stream disconnected; restart LEO TUI to submit",
    "ink.role.user": "You: ",
    "ink.role.assistant": "LEO: ",
    "ink.role.thinking": "Thinking: ",
    "ink.role.tool": "Tool: ",
    "ink.role.system": "System: ",
    "ink.role.error": "Error: ",
    "ink.resume.none": "no recent conversations",
    "ink.resume.unknown": "no session {index}",
    "ink.checkpoint.none": "no checkpoints",
    "ink.checkpoint.saved": "checkpoint saved: {label}",
    "ink.checkpoint.rewound": "rewound to {label}",
    "ink.checkpoint.no_conversation": "no conversation yet",
    "ink.checkpoint.list_first": "run /checkpoints first",
    "ink.picker.sessions.title": "sessions",
    "ink.picker.sessions.hint": "↑/↓ or j/k move · enter resume · n new · d close info · esc close",
    "ink.picker.sessions.empty": "no recent conversations",
    "ink.picker.sessions.delete": "closing a session is not available on this surface",
    "ink.picker.sessions.stale": "could not refresh sessions; the list may be stale",
    "ink.picker.busy": "finish or cancel the running turn first",
    "ink.model.title": "model · {stage}",
    "ink.model.stage.provider": "provider",
    "ink.model.stage.endpoint": "endpoint",
    "ink.model.stage.effort": "reasoning effort",
    "ink.model.hint": "↑/↓ or j/k move · enter select · esc back",
    "ink.model.selected": "model: {provider} · {model}",
    "ink.model.selected_effort": "model: {provider} · {model} · effort {effort} ({source})",
    "ink.model.warning": "model: {provider} · {model} · {warning}",
    "ink.model.unconfigured": "no API key",
    "ink.model.setup_hint": "{provider} has no API key set — run `leo onboard` to configure it",
    "ink.model.effort.default": "default (inherit)",
    "ink.skills.title": "skills",
    "ink.skills.hint": "type to filter · ↑/↓ move · enter inserts · esc close",
    "ink.skills.empty": "no matching skills",
    "ink.plugins.title": "plugins",
    "ink.plugins.hint": "type to filter · ↑/↓ move · esc close",
    "ink.plugins.empty": "no plugins loaded",
    "ink.plugins.no_matches": "no matching plugins",
    "ink.plugins.disabled": "plugins are disabled in this configuration",
    "ink.plugins.problems": "{count} manifest problem(s)",
    "ink.plugins.warnings": "{count} manifest warning(s)",
    "ink.agents.title": "agents",
    "ink.agents.hint": "type to filter · ↑/↓ move · esc close",
    "ink.agents.empty": "no agent runs yet",
    "ink.agents.no_matches": "no matching agent runs",
    "ink.skills.disabled": "disabled",
    "ink.skills.archived": "archived",
    "ink.skills.unavailable": "{name} is not enabled",
    "ink.tool.running": "⚙ {name} …",
    "ink.tool.done": "{mark} {name}",
    "ink.clarify.title": "operator input",
    "ink.clarify.hint": "enter answers · esc declines",
    "ink.clarify.options_hint": "↑/↓ choose · enter answers · esc declines",
    "ink.clarify.secret_title": "protected input",
    "ink.clarify.secret_hint": "hidden as you type · enter submits · esc declines",
    "ink.clarify.cancelled": "operator input cancelled: {reason}",
}


class Strings:
    """A catalog lookup with safe formatting and an English fallback."""

    def __init__(
        self,
        catalog: Mapping[str, str] | None = None,
        language: str = "en",
        fallback: Mapping[str, str] | None = None,
    ) -> None:
        self.fallback = dict(STRINGS if fallback is None else fallback)
        self.catalog = dict(self.fallback if catalog is None else catalog)
        self.language = language

    def get(self, key: str, default: str | None = None) -> str:
        if key in self.catalog:
            return self.catalog[key]
        # A partial translation must never surface a raw key.
        if key in self.fallback:
            return self.fallback[key]
        return key if default is None else default

    def __call__(self, key: str, /, **values: Any) -> str:
        template = self.get(key)
        try:
            return template.format(**values)
        except (KeyError, IndexError, ValueError):
            # Never let a catalog typo take down a turn: show the raw template.
            return template


#: The fallback every catalog is merged over.
LANGUAGE_FALLBACK = "en"

#: Shipped catalogs. A language only needs the keys it translates; the rest
#: resolve from English, so a partial catalog is safe by construction.
CATALOGS: dict[str, Mapping[str, str]] = {LANGUAGE_FALLBACK: STRINGS}


def normalize_language(language: str | None) -> str:
    """``en-US`` / ``EN_us`` -> a shipped short code, else the fallback."""
    raw = str(language or "").strip().lower().replace("_", "-")
    short = raw.split("-", 1)[0]
    return short if short in CATALOGS else LANGUAGE_FALLBACK


def available_languages() -> list[str]:
    return sorted(CATALOGS)


def catalog_for(language: str | None) -> tuple[str, dict[str, str]]:
    """Return ``(resolved_language, merged_catalog)`` for a request."""
    resolved = normalize_language(language)
    merged = dict(STRINGS)
    if resolved != LANGUAGE_FALLBACK:
        merged.update(
            {
                key: value
                for key, value in CATALOGS[resolved].items()
                if key in STRINGS
            }
        )
    return resolved, merged


DEFAULT = Strings()


def configure(language: str | None) -> Strings:
    """Point the module-level lookup at a language's merged catalog.

    Called once when a terminal surface starts; renderers keep calling ``t``
    and pick up the new default without threading a language through every
    signature.
    """
    global DEFAULT
    resolved, catalog = catalog_for(language)
    DEFAULT = Strings(catalog, language=resolved)
    return DEFAULT


def t(key: str, /, **values: Any) -> str:
    """Module-level lookup used by renderers (``t("tool.running", name=...)``)."""
    return DEFAULT(key, **values)


def placeholder_for_launch(seed: int | None = None) -> str:
    """A rotating composer hint; varies between launches, stable within one."""
    import random

    rng = random.Random(seed) if seed is not None else random.Random()
    return rng.choice(PLACEHOLDERS)
