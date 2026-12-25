"""Interactive terminal chat for LEO — ``leo chat`` (alias ``leo tui``).

A streaming REPL over the same in-process engine the dashboard uses: the
``ask_stream`` event pipeline (thinking deltas, message deltas, tool rows,
approval gates) rendered with ``rich``. No new dependencies are required.

On a tty :class:`leo.interfaces.tui_interactive.InteractiveTUI` layers the
key-driven surface on the same engine calls and the same event stream; this
module keeps the line-oriented fallback used by pipes and by tests, plus the
turn plumbing both surfaces share. Colours come from ``leo/tui/theme.py`` and
copy from ``leo/tui/strings.py`` so neither surface can drift.

Operator commands (``/approve``, ``/deny``) run as the trusted
``operator:cli`` principal; a chat actor can never resolve its own gate.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import sys
import threading
import time
from typing import Any, AsyncIterator, Callable

from rich.console import Console
from rich.text import Text

from ..activity import describe_approval, tool_summary
from ..contracts import TurnContext, surface_capabilities
from ..tui import errors as tui_errors
from ..tui.safety import clean
from ..tui.strings import configure, t
from ..tui.theme import ansi_foreground, theme_for

_LOG = logging.getLogger(__name__)
from ..security.approval_cards import (
    card_from_row,
    is_schedule_kind,
    paginate_text,
    schedule_terminal_text,
)


def parse_command(line: str) -> tuple[str, list[str]] | None:
    """Return ``(command, args)`` for a slash command, else ``None``."""
    text = str(line).strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split()
    if not parts:
        return None
    return parts[0].lower(), parts[1:]


# Commands the TUI handles itself (see ChatTUI.run_command); the backend
# registry adds everything else (skills, voice, channel-aware commands).
LOCAL_COMMANDS = ("help", "new", "id", "model", "tools", "agents", "approvals",
                  "approve", "deny", "stop", "voice", "quit", "exit")


def slash_catalog(app: Any) -> list[tuple[str, str]]:
    """``(name, help)`` for every command this surface offers, sorted by name.

    One source of truth: the backend command registry, filtered for the CLI
    surface, plus the TUI-local commands. A registry that is missing or
    errors must never break the prompt, so it degrades to the local list.
    """
    entries: dict[str, str] = {
        "help": t("command.help.help"),
        "new": t("command.help.new"),
        "id": t("command.help.id"),
        "model": t("command.help.model"),
        "tools": t("command.help.tools"),
        "agents": t("command.help.agents"),
        "approvals": t("command.help.approvals"),
        "approve": t("command.help.approve"),
        "deny": t("command.help.deny"),
        "stop": t("command.help.stop"),
        "voice": t("command.help.voice"),
        "quit": t("command.help.quit"),
        "steer": t("command.help.steer"),
        "thinking": t("command.help.thinking"),
        "last": t("command.help.last"),
        "skin": t("command.help.skin"),
        "resume": t("command.help.resume"),
        "palette": t("command.help.palette"),
        "checkpoints": t("command.help.checkpoints"),
        "checkpoint": t("command.help.checkpoint"),
        "rewind": t("command.help.rewind"),
        "rollback": t("command.help.rollback"),
        "queue": t("command.help.queue"),
        "drafts": t("command.help.drafts"),
        "goal": t("command.help.goal"),
    }
    commands = getattr(app, "commands", None)
    catalog = getattr(commands, "catalog", None)
    if callable(catalog):
        try:
            for entry in catalog(principal="local", surface="cli") or []:
                name = str(entry.get("name") or "").strip()
                if not name:
                    continue
                text = str(entry.get("help") or "").strip()
                hint = str(entry.get("args_hint") or "").strip()
                if hint:
                    text = f"{text} ({hint})" if text else hint
                if entry.get("available") is False:
                    text = f"{text} [unavailable]".strip()
                entries.setdefault(name, text)
        except Exception:  # noqa: BLE001 - completion is a convenience
            pass
    return sorted(entries.items())


def install_completer(names: list[str]) -> None:
    """Tab-complete slash commands at the start of a line (readline only)."""
    try:
        import readline
    except Exception:  # pragma: no cover - platform dependent
        return
    options = [f"/{name}" for name in names]

    def _complete(text: str, state: int) -> str | None:
        buffer = readline.get_line_buffer()
        # Only the command word is completed; arguments stay free text.
        if " " in buffer[: readline.get_endidx()]:
            return None
        matches = [item for item in options if item.startswith(text)]
        return matches[state] if state < len(matches) else None

    readline.set_completer(_complete)
    readline.set_completer_delims(" \t\n")
    readline.parse_and_bind("tab: complete")


def tool_line(name: str, arguments: Any, limit: int = 120) -> str:
    """One compact plain-English line for a tool call, safe for any shape."""
    summary = clean(tool_summary(name, arguments))
    if len(summary) > limit:
        summary = summary[:limit] + "…"
    return summary


class ChatTUI:
    """A streaming terminal session. The console is injectable for tests."""

    def __init__(
        self,
        app: Any,
        console: Console | None = None,
        conversation_id: str | None = None,
        input_fn: Callable[[str], str] | None = None,
    ) -> None:
        self.app = app
        self.console = console or Console(highlight=False)
        # Line mode paints through the same tokens as the interactive
        # surface; switching display.skin recolours both.
        self.theme = theme_for(getattr(app, "settings", None))
        self.conversation_id = conversation_id
        self._input = input_fn or input
        self._streamed_text = False
        self._thinking_open = False
        self._turning = False
        self._eof = False
        self._terminal_printed: set[str] = set()
        # Fire-and-forget spoken replies; kept referenced until they finish so
        # the garbage collector cannot cancel audio mid-sentence.
        self._speech_tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ run
    async def run(self) -> int:
        """Read lines until EOF or /quit. Returns a process exit code.

        Input is read by a persistent worker while a turn streams, so ``/stop``
        (and Ctrl+C) reach the turn that is running. Any other line typed
        mid-turn is queued for the next turn, except for the commands that
        must act on the live turn (``/stop`` and card decisions).
        """
        await self.app.initialize()
        interactive = sys.stdin.isatty() and self._input is input
        prompt = (
            ansi_foreground(self.theme) + t("prompt.you") + "\x1b[0m "
            if interactive else ""
        )
        if interactive:
            try:
                import readline  # noqa: F401 - history and line editing
            except Exception:  # pragma: no cover - platform dependent
                pass
            install_completer([name for name, _ in slash_catalog(self.app)])
            self.console.print(Text.from_markup(
                f"[bold {self.theme.skin.styles['primary']}]LEO[/] {t('banner.title')} · "
                f"{t('banner.conversation')} [dim]"
                f"{self.conversation_id or t('banner.new_conversation')}[/dim]\n"
                f"[dim]{t('banner.hint')}[/dim]\n"
            ))
        self._lines: asyncio.Queue[str | None] = asyncio.Queue()
        self._queued: list[str] = []
        self._start_reader(prompt)
        while True:
            try:
                line = await self._next_line()
            except KeyboardInterrupt:
                self.console.print()
                return 0
            if line is None:
                self.console.print()
                return 0
            text = line.strip()
            if not text:
                continue
            command = parse_command(text)
            if command is not None:
                name, args = command
                if name in {"quit", "exit", "q"}:
                    return 0
                if await self.run_command(name, args):
                    continue
                self.console.print(Text(t("command.unknown", name=name), style=self.theme.style("warn")))
                continue
            await self._turn_with_interrupts(text)

    def _start_reader(self, prompt: str) -> None:
        """Read stdin on a daemon thread so a turn keeps streaming while waiting.

        A daemon thread (not ``asyncio.to_thread``) matters: the built-in
        executor is joined at loop shutdown, and a worker still blocked in
        ``input()`` would hang the process on exit.
        """
        loop = asyncio.get_running_loop()

        def _deliver(value: str | None) -> None:
            try:
                loop.call_soon_threadsafe(self._lines.put_nowait, value)
            except RuntimeError:  # loop already closed at process exit
                pass

        def _read() -> None:
            while True:
                try:
                    line = self._input(prompt)
                except (EOFError, KeyboardInterrupt):
                    _deliver(None)
                    return
                _deliver(line)

        threading.Thread(target=_read, name="leo-tui-input", daemon=True).start()

    async def _next_line(self) -> str | None:
        if self._queued:
            return self._queued.pop(0)
        if self._eof:
            return None
        return await self._lines.get()

    async def _turn_with_interrupts(self, text: str) -> None:
        """Stream one turn while watching input for an interrupt-class command."""
        self._turning = True
        task = asyncio.create_task(self.turn(text))
        try:
            while not task.done():
                getter = asyncio.create_task(self._lines.get())
                try:
                    done, _ = await asyncio.wait(
                        {task, getter}, return_when=asyncio.FIRST_COMPLETED
                    )
                except KeyboardInterrupt:
                    getter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await getter
                    await self._request_stop()
                    continue
                if getter in done:
                    # Process the line even when the turn finished at the same
                    # moment: discarding it would lose user input (or the EOF
                    # sentinel) and park the next prompt forever.
                    line = getter.result()
                    if line is None:
                        self._eof = True
                    else:
                        parsed = parse_command(line)
                        if parsed is not None and parsed[0] in {"stop", "cancel"}:
                            await self._request_stop()
                        elif (
                            parsed is not None
                            and parsed[0] in {"approve", "deny"}
                            and parsed[1]
                        ):
                            # A schedule card can be decided while the turn is
                            # still running; ordinary input stays queued.
                            await self.run_command(parsed[0], parsed[1])
                        else:
                            # A plain message joins the running turn (issue
                            # #278) instead of waiting behind it. Without a
                            # conversation there is nothing to join, so the
                            # old queue remains the fallback.
                            folded = False
                            if self.conversation_id and not line.lstrip().startswith("/"):
                                from ..gateway.steer import enqueue_steer

                                try:
                                    await enqueue_steer(
                                        self.conversation_id,
                                        line,
                                        metadata={"kind": "followup", "source": "tui"},
                                    )
                                    folded = True
                                except Exception as exc:  # noqa: BLE001 - fall back to the queue
                                    _LOG.warning(
                                        "could not fold mid-turn input into the running turn: %s",
                                        exc,
                                    )
                                    folded = False
                            if folded:
                                self.console.print(
                                    Text(t("composer.joined"), style=self.theme.style("muted"))
                                )
                            else:
                                self._queued.append(line)
                                self.console.print(Text(t("composer.queued"), style=self.theme.style("muted")))
                    continue
                getter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await getter
                break
            await task
        except KeyboardInterrupt:
            await self._request_stop()
            try:
                await task
            except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
                _LOG.debug("tui turn failed: %s", tui_errors.loggable_detail(exc))
                self.console.print(Text(
                    tui_errors.plain_error(exc), style=self.theme.style("error")
                ))
        except Exception as exc:  # noqa: BLE001 - a TUI must not crash the session
            _LOG.debug("tui turn failed: %s", tui_errors.loggable_detail(exc))
            self.console.print(Text(
                tui_errors.plain_error(exc), style=self.theme.style("error")
            ))
        finally:
            self._turning = False

    async def _request_stop(self) -> None:
        """Ask the live turn to stop; the server owns the truthful final row."""
        if not self._turning:
            self.console.print(Text(t("stop.none"), style=self.theme.style("muted")))
            return
        if not self.conversation_id:
            self.console.print(Text(t("stop.nothing_yet"), style=self.theme.style("muted")))
            return
        await self.app.request_turn_stop(self.conversation_id, requested_by="tui:operator")
        self.console.print(Text(t("stop.requested"), style=self.theme.style("warn")))

    # ---------------------------------------------------------------- turns
    async def _prompt_secret(
        self, *, prompt: str, purpose: str = "secret"
    ) -> Any:
        """Line mode has no protected prompt, so it refuses rather than leaks.

        The reader thread and the interrupt watcher compete for the same line
        queue here, so a password typed during a turn could be delivered to the
        turn as an ordinary message. Only the full-screen TUI, which owns every
        key while its modal is open, can collect a secret.
        """
        from ..security.protected_input import ProtectedInputUnavailable

        raise ProtectedInputUnavailable(
            "line mode has no protected prompt; use the full-screen TUI"
        )

    def _protected_prompt_available(self) -> bool:
        """Whether this surface really can collect a secret.

        Advertising a requester that can only refuse would let the executor's
        protected-prompt gate pass and show a sudo approval card that is doomed
        after the decision. Line mode therefore advertises nothing; the
        interactive surface overrides this.
        """
        return False

    async def _ask_events(self, text: str) -> AsyncIterator[dict[str, Any]]:
        """The engine's event stream for one turn, with card events overlaid.

        Cached-none detection of the ``turn`` keyword keeps this working with
        older engine stubs. Both the line surface and the interactive surface
        consume this same generator, so they cannot drift.
        """
        from ..security.protected_input import (
            reset_protected_requester,
            set_protected_requester,
        )

        # The terminal is a card-capable surface even though the transport
        # channel is named "cli". Never let the channel name downgrade it.
        turn = TurnContext(
            principal="chat", channel="cli", conversation_id=self.conversation_id,
            surface="tui", capabilities=surface_capabilities("tui"),
            origin="tui", source="chat",
        )
        ask = self.app.ask_stream
        try:
            params = inspect.signature(ask).parameters.values()
            accepts_turn = any(
                param.name == "turn"
                or param.kind is inspect.Parameter.VAR_KEYWORD
                for param in params
            )
        except (TypeError, ValueError):
            accepts_turn = False
        kwargs = {"turn": turn} if accepts_turn else {}
        token = set_protected_requester(
            self._prompt_secret if self._protected_prompt_available() else None
        )
        try:
            async for event in self._card_event_stream(
                ask(text, "cli", None, self.conversation_id, **kwargs)
            ):
                yield event
        finally:
            try:
                reset_protected_requester(token)
            except ValueError:
                # The generator was finalized in another context; there is no
                # outer requester to restore, so clear the slot instead.
                set_protected_requester(None)

    async def turn(self, text: str) -> dict[str, Any]:
        """Stream one turn; returns the final event payload (or an error dict)."""
        self._streamed_text = False
        self._thinking_open = False
        started = time.monotonic()
        final: dict[str, Any] = {}
        error: dict[str, Any] | None = None
        tool_labels: dict[str, str] = {}
        async for event in self._ask_events(text):
            kind = event.get("type")
            if kind == "run.started":
                self.conversation_id = event.get("conversation_id") or self.conversation_id
            elif kind == "thinking.delta":
                delta = str(event.get("delta") or "")
                if delta:
                    if not self._thinking_open:
                        self.console.print(Text(t("thinking.live_prefix"), style=self.theme.style("thinking")))
                        self._thinking_open = True
                    self.console.print(Text(clean(delta), style=self.theme.style("muted")), end="")
            elif kind == "message.delta":
                delta = str(event.get("delta") or "")
                if delta:
                    if self._thinking_open:
                        self.console.print()
                        self._thinking_open = False
                    self._streamed_text = True
                    self.console.print(Text(clean(delta)), end="")
            elif kind == "tool.started":
                call_id = str(event.get("tool_call_id") or "")
                label = tool_line(str(event.get("name") or "tool"), event.get("arguments"))
                if call_id:
                    tool_labels[call_id] = label
                self.console.print(Text(
                    f"  ⚙ {label}",
                    style=self.theme.style("muted"),
                ))
            elif kind == "tool.finished":
                ok = not event.get("is_error") and event.get("success", True) is not False
                mark, style = ("✓", self.theme.style("ok")) if ok else ("✗", self.theme.style("error"))
                detail = "" if ok else first_line(event.get("result"))
                call_id = str(event.get("tool_call_id") or "")
                label = tool_labels.pop(call_id, "") or tool_line(
                    str(event.get("name") or "tool"), None
                )
                self.console.print(Text(
                    f"  {mark} {label}"
                    f"{(' — ' + detail) if detail else ''}",
                    style=style,
                ))
            elif kind in {"compaction.notice", "compaction.progress", "command.progress"}:
                text = str(event.get("message") or event.get("content") or "")
                if text:
                    self.console.print(Text(clean(text), style=self.theme.style("muted")))
            elif kind == "approval.required":
                info = describe_approval(
                    action=event.get("action"),
                    name=event.get("name"),
                    risk=event.get("risk"),
                    reason=event.get("reason"),
                    resource=event.get("resource"),
                    metadata=event.get("metadata"),
                    command=event.get("command"),
                )
                self.console.print(Text(
                    t("approval.needed", sentence=clean(info.sentence)),
                    style=self.theme.style("warn"),
                ))
                if info.command:
                    self.console.print(Text(
                        "    " + t("approval.command", command=clean(info.command)),
                        style=self.theme.style("warn"),
                    ))
                    if info.command_preview:
                        self.console.print(Text(
                            "    " + t("approval.preview"),
                            style=self.theme.style("warn", dim=True),
                        ))
                for fact in info.facts:
                    self.console.print(Text(
                        "    " + t("approval.fact", fact=clean(fact)),
                        style=self.theme.style("warn"),
                    ))
                if info.why:
                    self.console.print(Text(
                        "    " + t("approval.why", why=clean(info.why)),
                        style=self.theme.style("warn"),
                    ))
                if info.risk:
                    self.console.print(Text(
                        "    " + t("approval.meta", risk=clean(info.risk),
                                  tool=clean(info.tool_label)),
                        style=self.theme.style("warn", dim=True),
                    ))
                self.console.print(Text(
                    "    " + t("approval.how", id=event.get("approval_id")),
                    style=self.theme.style("warn", dim=True),
                ))
            elif kind in {"approval.presented", "schedule.approval_required"}:
                self._print_approval_card(event)
            elif kind == "message.finished":
                final = event
                if self._thinking_open:
                    self.console.print()
                    self._thinking_open = False
                if not self._streamed_text and str(event.get("content") or "").strip():
                    self.console.print(Text(clean(event.get("content"))))
                self._speak_in_background(str(event.get("content") or ""))
            elif kind == "error":
                error = event
                self.console.print(Text(
                    tui_errors.plain_error(event), style=self.theme.style("error")
                ))
        if self._thinking_open or self._streamed_text:
            self.console.print()
        status = clean(final.get("status") or ("error" if error else "completed"))
        elapsed = time.monotonic() - started
        provider = clean("/".join(
            part for part in (final.get("provider"), final.get("model")) if part
        ))
        meta = " · ".join(part for part in (status, provider, f"{elapsed:.1f}s") if part)
        self.console.print(Text(t("footer.base", status=meta), style=self.theme.style("muted")))
        if final:
            final.setdefault("status", status)
            return final
        return error or {"status": status}

    def _speak_in_background(self, text: str) -> None:
        """Queue a best-effort spoken reply; never block or fail the turn."""
        settings = getattr(self.app, "settings", None)
        config = getattr(settings, "speech", None)
        if config is None or not bool(getattr(config, "enabled", False)):
            return
        if not str(text or "").strip():
            return
        try:
            task = asyncio.create_task(self._speak(text))
        except RuntimeError:  # no running loop (e.g. a unit-test stub)
            return
        self._speech_tasks.add(task)
        task.add_done_callback(self._speech_tasks.discard)

    async def _speak(self, text: str) -> None:
        try:
            from ..integrations.speech import SpeechService

            await SpeechService(self.app.settings).speak_if_enabled(
                text, conversation_id=self.conversation_id
            )
        except Exception:  # noqa: BLE001 - audio is best effort
            return

    # ------------------------------------------------------------- approvals
    async def _card_event_stream(self, stream: Any) -> Any:
        """Surface schedule cards emitted on the event bus into this turn.

        The approval row is still the authority. This is only a live view: it
        prints the literal card when the server records presentation, and the
        kind-preserving terminal text when the card is decided elsewhere.
        """
        events = getattr(self.app, "events", None)
        if events is None:
            async for event in stream:
                yield event
            return

        async def on_presented(event: Any) -> None:
            payload = event.payload if hasattr(event, "payload") else {}
            if str(payload.get("presented_surface") or "") != "tui":
                return
            if self.conversation_id and payload.get("conversation_id") not in (
                None, self.conversation_id
            ):
                return
            self._print_approval_card(payload)
            approval_id = str(payload.get("approval_id") or "")
            if approval_id:
                # Acknowledgement is receipt, not a decision: shown_at is
                # already recorded by present_schedule_card.
                with contextlib.suppress(Exception):
                    await self.app.permissions.acknowledge_schedule_card(
                        approval_id, surface="tui"
                    )

        async def on_resolved(event: Any) -> None:
            payload = event.payload if hasattr(event, "payload") else {}
            if not is_schedule_kind(str(payload.get("kind") or "")):
                return
            if str(payload.get("presented_surface") or "") != "tui":
                return
            approval_id = str(payload.get("approval_id") or "")
            if not approval_id or approval_id in self._terminal_printed:
                return
            card = await self.app.permissions.get_schedule_card(approval_id)
            if card is None:
                return
            self._terminal_printed.add(approval_id)
            self._print_terminal(card, str(payload.get("status") or ""))

        for topic, handler in (
            ("approval.presented", on_presented),
            ("approval.resolved", on_resolved),
        ):
            events.subscribe(topic, handler)
        try:
            async for event in stream:
                yield event
        finally:
            for topic, handler in (
                ("approval.presented", on_presented),
                ("approval.resolved", on_resolved),
            ):
                events.unsubscribe(topic, handler)

    def _print_terminal(self, card: Any, status: str) -> None:
        text = schedule_terminal_text(card, status=status or str(card.status or ""))
        for line in text.splitlines():
            self.console.print(Text(clean(line)))

    def _print_approval_card(self, card: Any) -> None:
        """Render the full literal card plus every offered choice.

        This is a projection only: it neither records presentation nor decides
        anything. /approvals calls present_schedule_card first when the TUI is
        the surface that actually showed the card.
        """
        payload = card.model_dump(mode="json") if hasattr(card, "model_dump") else dict(card or {})
        title = clean(payload.get("title") or t("approval.title"))
        self.console.print(Text(t("approval.card_title", title=title), style=self.theme.style("warn")))
        body = clean(payload.get("body") or "")
        limit = surface_capabilities("tui").max_card_chars
        pages = paginate_text(body, limit)
        if len(pages) == 1:
            for line in body.splitlines() or [""]:
                self.console.print(Text("    " + line), markup=False)
        else:
            for index, page in enumerate(pages):
                self.console.print(Text(
                    t("approval.page", page=index + 1, total=len(pages)), style=self.theme.style("muted")
                ))
                for line in page.splitlines() or [""]:
                    self.console.print(Text("    " + line), markup=False)
        choices = payload.get("choices") or []
        labels = payload.get("choice_labels") or []
        rendered = []
        for index, item in enumerate(choices):
            if isinstance(item, dict):
                value = clean(item.get("value"))
                label = clean(item.get("label") or value)
            else:
                value = clean(item)
                label = clean(labels[index]) if index < len(labels) else value
            rendered.append(f"{label} [{value}]")
        if rendered:
            self.console.print(Text("    " + t("approval.choices", choices="  |  ".join(rendered)), style=self.theme.style("warn", dim=True)))
        jobs = payload.get("jobs") or []
        if jobs:
            # Checkbox rows: the index is what an include answer names.
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                self.console.print(Text(
                    "    " + t(
                        "approval.jobs", index=job.get("index"),
                        name=clean(job.get("name")),
                        status=clean(job.get("status")) or "pending",
                    ),
                    style=self.theme.style("muted"),
                ))
            self.console.print(Text(
                t("approval.jobs_hint"),
                style=self.theme.style("muted"),
            ))
        deadline = clean(payload.get("deadline")).strip()
        if deadline:
            self.console.print(Text("    " + deadline, style=self.theme.style("muted")))
        self.console.print(Text(
            "    " + t("approval.how_choice", id=payload.get("approval_id")),
            style=self.theme.style("warn", dim=True),
        ))

    async def _resolve_schedule_card_tui(
        self, approval_id: str, *, approved: bool, choice: str,
        deny_reason: str | None = None,
        include: list[int] | None = None,
    ) -> dict[str, Any]:
        """Present-on-display then decide a schedule card as the operator CLI."""
        from .. import db
        from ..security.approval_cards import normalize_choice

        row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is None:
            return {"success": False, "error": "approval not found"}
        card = card_from_row(row)
        canonical = normalize_choice("deny" if not approved else choice, card.kind)
        if canonical is None:
            return {
                "success": False,
                "error": f"choice must be one of: {', '.join(card.choices)}",
            }
        if not row["shown_at"]:
            try:
                await self.app.permissions.present_schedule_card(
                    approval_id, surface="tui"
                )
            except Exception as exc:  # noqa: BLE001 - report, never crash the REPL
                return {"success": False, "error": str(exc)}
        with contextlib.suppress(Exception):
            await self.app.permissions.acknowledge_schedule_card(
                approval_id, surface="tui"
            )
        try:
            resolution = await self.app.permissions.resolve_schedule_card(
                approval_id,
                choice=canonical,
                resolver="operator:cli",
                confirm_proposal_digest=str(row["digest"] or ""),
                deny_reason=deny_reason,
                include=include,
            )
        except Exception as exc:  # noqa: BLE001 - report, never crash the REPL
            return {"success": False, "error": str(exc)}
        self._terminal_printed.add(approval_id)
        updated = await self.app.permissions.get_schedule_card(approval_id)
        if updated is not None:
            self._print_terminal(updated, resolution.status)
        return {
            "success": resolution.status == "approved",
            "status": resolution.status,
            "outcome": resolution.outcome,
            "grant_id": resolution.grant_id,
            "error": (
                None if resolution.status == "approved"
                else resolution.outcome or resolution.reason
            ),
        }

    # ------------------------------------------------------------- commands
    async def _command_progress(self, stage: str, elapsed: int) -> None:
        from ..update.progress import label

        self.console.print(Text(label(stage, elapsed), style=self.theme.style("muted")))

    async def run_command(self, name: str, args: list[str]) -> bool:
        """Execute a slash command. False means unknown (caller prints help)."""
        if name == "help":
            self.console.print(Text.from_markup(t("help.body")))
            catalog = slash_catalog(self.app)
            if catalog:
                self.console.print(Text(t("help.count", count=len(catalog)), style=self.theme.style("text", bold=True)))
                for item, text in catalog:
                    self.console.print(Text(f"  /{item:<16} {text}", style=self.theme.style("muted")))
        elif name == "new":
            self.conversation_id = None
            self.console.print(Text(t("command.new"), style=self.theme.style("muted")))
        elif name == "id":
            self.console.print(Text(self.conversation_id or t("command.id"), style=self.theme.style("muted")))
        elif name == "model":
            status = self.app.settings.model_status()
            routable = ", ".join(status.get("routable_providers") or []) or "none"
            self.console.print(Text(
                t("command.model.status", default=clean(status.get("default")),
                  routable=clean(routable), simulated=status.get("simulated")),
                style=self.theme.style("muted"),
            ))
        elif name == "tools":
            specs = self.app.registry.list_specs() if hasattr(self.app.registry, "list_specs") else []
            self.console.print(Text(t("command.tools.count", count=len(specs),
                  names=clean(", ".join(s.name for s in specs))), style=self.theme.style("muted")))
        elif name == "agents":
            agents = await self.app.agent_registry.list() if hasattr(self.app, "agent_registry") else []
            self.console.print(Text(t("command.agents.count", count=len(agents),
                  names=clean(", ".join(a.name for a in agents))), style=self.theme.style("muted")))
        elif name == "approvals":
            pending = await self.app.permissions.pending_approvals()
            if not pending:
                self.console.print(Text(t("command.no_pending"), style=self.theme.style("muted")))
            for row in pending:
                if is_schedule_kind(row.get("kind")):
                    # Listing the full card on this capable surface is the
                    # presentation event; the decision still needs a choice.
                    try:
                        await self.app.permissions.present_schedule_card(
                            str(row.get("id")), surface="tui"
                        )
                    except Exception:  # noqa: BLE001 - listing must still show the row
                        pass
                    try:
                        self._print_approval_card(card_from_row(row))
                    except ValueError:
                        self.console.print(Text(
                            t(
                                "approval.card_unavailable",
                                id=clean(row.get("id")),
                                action=clean(row.get("action")),
                                risk=clean(row.get("risk")),
                            ),
                            style=self.theme.style("error"),
                        ))
                    continue
                self.console.print(Text(
                    t(
                        "approval.row",
                        id=clean(row.get("id")),
                        action=clean(row.get("action")),
                        risk=clean(row.get("risk")),
                        requested_by=clean(row.get("requested_by")),
                    ),
                    style=self.theme.style("warn"),
                ))
        elif name in {"stop", "cancel"}:
            if args:
                self.console.print(Text(t("command.usage", name=name, args="[choice]"), style=self.theme.style("warn")))
                return True
            await self._request_stop()
        elif name == "voice":
            # One implementation lives in the backend command catalog; the TUI
            # only forwards so /voice behaves the same on every surface.
            commands = getattr(self.app, "commands", None)
            dispatch = getattr(commands, "dispatch", None)
            if not callable(dispatch):
                self.console.print(Text(t("command.voice.unavailable"), style=self.theme.style("warn")))
                return True
            result = await dispatch(
                "/voice" + (f" {' '.join(args)}" if args else ""),
                app=self.app, principal="local", surface="cli", channel="cli",
                conversation_id=self.conversation_id,
            )
            self.console.print(Text(
                clean(getattr(result, "message", result) or ""),
                style=self.theme.style("muted"),
            ))
        elif name in {"approve", "deny"}:
            if not args:
                self.console.print(Text(t("command.usage", name=name, args="<approval_id> [choice]"), style=self.theme.style("warn")))
                return True
            from .. import db

            row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (args[0],))
            if row is not None and is_schedule_kind(row["kind"]):
                # Optional choice: once|session|always on create, once on edit.
                # A denial may carry a short reason; it is never a choice.
                include: list[int] | None = None
                if name == "deny":
                    choice = "deny"
                    reason = " ".join(args[1:]).strip() or None
                else:
                    choice = args[1].strip().lower() if len(args) > 1 else "once"
                    reason = None
                    selection = " ".join(args[2:]).strip()
                    try:
                        card = card_from_row(row)
                    except ValueError:
                        card = None
                    if card is not None and card.jobs and choice != "deny":
                        pending = [
                            int(job.index) for job in card.jobs
                            if str(job.status or "pending") == "pending"
                        ]
                        if not selection:
                            # Never default a batched allow to every job.
                            self.console.print(Text(
                                t("command.approvals.batch"),
                                style=self.theme.style("warn"),
                            ))
                            return True
                        if selection.lower() == "all":
                            include = pending
                        else:
                            try:
                                include = [
                                    int(part) for part in
                                    selection.replace(",", " ").split() if part
                                ]
                            except ValueError:
                                self.console.print(Text(
                                    t("command.approvals.batch_bad"),
                                    style=self.theme.style("warn"),
                                ))
                                return True
                result = await self._resolve_schedule_card_tui(
                    args[0], approved=(name == "approve"), choice=choice,
                    deny_reason=reason, include=include,
                )
            else:
                result = await self.app.operator_resolve_approval(
                    args[0], name == "approve", actor="operator:cli"
                )
            if result.get("success", True) is False:
                self.console.print(Text(t("command.approvals.failed", error=clean(result.get("error"))), style=self.theme.style("error")))
            else:
                self.console.print(Text(t("command.approvals.ok", verb=f"{name}d", approval_id=clean(args[0])), style=self.theme.style("ok")))
        else:
            # Not TUI-local: the backend registry owns the rest (skills,
            # channel commands, …). Unknown names still print /help.
            commands = getattr(self.app, "commands", None)
            dispatch = getattr(commands, "dispatch", None)
            if not callable(dispatch):
                return False
            from ..update.progress import follow

            command = "/" + name + (f" {' '.join(args)}" if args else "")
            async with follow(
                command,
                self._command_progress
                if name in {"update", "compact", "compress"} else None,
            ):
                result = await dispatch(
                    command, app=self.app, principal="local", surface="cli", channel="cli",
                    conversation_id=self.conversation_id,
                )
            message = str(getattr(result, "message", result) or "")
            if message:
                self.console.print(Text(message, style=self.theme.style("muted")))
        return True


def first_line(value: Any) -> str:
    text = clean(value).strip().splitlines()
    return text[0][:140] if text else ""


def run_tui(app: Any, conversation_id: str | None = None) -> int:
    """Entry point used by the CLI commands.

    ``LEO_TUI`` is set by the caller before the app initializes:
    configure_logging mutes its console handler while it is set, so log
    lines never interleave with a streaming reply. The interactive session
    falls back to this module's line mode on a pipe or unsupported tty, so
    the choice is made once, by the terminal itself.
    """
    from .tui_interactive import InteractiveTUI

    settings = getattr(app, "settings", None)
    display = getattr(settings, "display", None)
    configure(getattr(display, "language", "en"))
    return asyncio.run(InteractiveTUI(app, conversation_id=conversation_id).run())
