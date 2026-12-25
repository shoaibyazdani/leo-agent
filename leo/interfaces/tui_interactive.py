"""The interactive terminal session behind ``leo chat`` / ``leo tui``.

This is the key-driven surface. :class:`~leo.interfaces.tui.ChatTUI` remains
the line-oriented fallback used by pipes and tests; this module adds the
bottom-region UI on top of the same engine calls:

- a banner, a persistent width-tiered status bar and a busy ticker,
- a multi-line composer with history, paste chips, a completion popup and
  ghost text,
- a live turn area (collapsible thinking, tool rows with a spinner and
  duration, a streaming answer box) that commits finished rows to scrollback,
- modal panels: approval, model picker, session switcher, command palette,
  agents, queue editing, draft stash, goals/plan,
- mid-turn ``/steer`` (and inline dispatch of the other interrupt-class
  commands) instead of queueing,
- plain-language errors, shell mode, push-to-talk, and conversation
  checkpoints.

The session is deliberately injectable: a fake ``Terminal`` and a
``key_source`` coroutine let the whole loop run under pytest without a tty.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable

from rich.console import Console, Group
from rich.text import Text

from .. import db
from ..activity import describe_approval
from ..tui import approval as approval_mod
from ..tui import checkpoints as checkpoints_mod
from ..tui import completion as completion_mod
from ..tui import errors as errors_mod
from ..tui.safety import clean
from ..tui import pickers as pickers_mod
from ..tui import render as render_mod
from ..tui import sessions as sessions_mod
from ..tui import shell as shell_mod
from ..tui import statusbar as statusbar_mod
from ..tui import strings as strings_mod
from ..tui import theme as theme_mod
from ..tui import update_panel as update_panel_mod
from ..tui import voice as voice_mod
from ..tui.composer import Composer
from ..tui.history import HistoryStore, history_path
from ..tui.keys import Key
from ..tui.statusbar import StatusData
from ..tui.terminal import LineScreen, Screen, Terminal
from ..security.approval_cards import card_from_row, is_schedule_kind
from .tui import ChatTUI, first_line, parse_command, slash_catalog

t = strings_mod.t


@dataclass
class _ToolRow:
    """One tool call in the live turn area."""

    name: str
    arguments: Any
    call_id: str = ""
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    ok: bool = True
    detail: str = ""

    def render(self, theme: theme_mod.Theme, now: float) -> Text:
        if self.finished is None:
            return render_mod.tool_started(
                self.name, self.arguments, theme,
                frame=render_mod.spinner_frame(now - self.started),
            )
        return render_mod.tool_finished(
            self.name, ok=self.ok, seconds=self.finished - self.started,
            detail=self.detail, theme=theme, arguments=self.arguments,
        )


@dataclass
class _SecretPrompt:
    """One protected prompt: masked buffer and the future the tool awaits."""

    question: str
    future: asyncio.Future[Any]
    buffer: str = ""

    def masked(self) -> str:
        return "•" * len(self.buffer)


class InteractiveTUI(ChatTUI):
    """The full-screen-in-scrollback terminal session."""

    def __init__(
        self,
        app: Any,
        console: Console | None = None,
        conversation_id: str | None = None,
        *,
        terminal: Terminal | None = None,
        key_source: Callable[[], Awaitable[Key | None]] | None = None,
    ) -> None:
        if console is None and terminal is not None:
            console = terminal.console
        super().__init__(app, console=console, conversation_id=conversation_id)
        self.terminal = terminal or Terminal(
            stdout=console.file if console is not None else sys.stdout,
            console=console,
        )
        self.screen = Screen(self.terminal) if self.terminal.interactive else LineScreen(self.console)
        settings = getattr(app, "settings", None)
        self.display = getattr(settings, "display", None)
        self.theme = theme_mod.theme_for(settings)
        self.composer = Composer(
            paste_collapse_lines=int(getattr(self.display, "paste_collapse_lines", 10) or 10)
        )
        try:
            self.history = HistoryStore(
                history_path(settings),
                limit=int(getattr(self.display, "history_limit", 500) or 500),
            )
        except Exception:  # noqa: BLE001 - history is a convenience
            self.history = HistoryStore(tempfile.gettempdir() + "/leo-history-unavailable")
        self.composer.set_history(self.history.entries)
        self._key_source = key_source
        self._keys: asyncio.Queue[Key] | None = None
        self._ticker: asyncio.Task[Any] | None = None
        self._turn_task: asyncio.Task[Any] | None = None
        self._started_at = time.monotonic()
        self._last_turn_elapsed = 0.0
        self._session_tokens = 0
        self._context_pct: float | None = None
        self._latency: float | None = None
        # R7 live segments: filled after a turn, from durable counters.
        self._compressions = 0
        self._tasks = 0
        self._subagents = 0
        self._placeholder = strings_mod.placeholder_for_launch()
        self._popup: completion_mod.CompletionPopup | None = None
        self._ghost = ""
        self._panel: Any = None
        self._approvals: list[approval_mod.ApprovalPanel] = []
        self._secret: _SecretPrompt | None = None
        self._live_tools: list[_ToolRow] = []
        self._thinking: render_mod.ThinkingSection | None = None
        self._box: render_mod.ResponseBox | None = None
        # The last finished answer, kept for /last (R3 follow-up): re-showing
        # it is the only way back to an answer that scrolled off a small
        # screen during a long, tool-heavy turn.
        self._last_answer_text = ""
        self._last_answer_stamp: str | None = None
        # Which conversation the kept answer belongs to: /last must not
        # re-show the previous conversation's answer after /resume, /new
        # or a rewind fork.
        self._last_answer_conversation: str | None = None
        self._live_committed = 0
        self._last_esc = 0.0
        self._last_ctrl_c = 0.0
        self._resume = sessions_mod.ResumeArming()
        self._queued: list[str] = []
        self._eof = False
        self._drafts = pickers_mod.DraftStash()
        self._recorder: voice_mod.Recorder | None = None
        self._voice_timer: Any = None
        self._model = str(getattr(getattr(settings, "models", None), "default", "") or "")
        self._exit_requested = False
        self._closing = False

    # ---------------------------------------------------------------- helpers
    @property
    def _interactive(self) -> bool:
        return bool(self.terminal.interactive)

    def _protected_prompt_available(self) -> bool:
        """The full-screen surface owns every key while its modal is open."""
        return self._interactive

    def _width(self) -> int:
        return self.terminal.size().width

    def _height(self) -> int:
        return self.terminal.size().height

    def _now_stamp(self) -> str:
        return datetime.now().strftime("%H:%M")

    def _timestamps(self) -> bool:
        return bool(getattr(self.display, "timestamps", True))

    def _markdown_on(self) -> bool:
        return bool(getattr(self.display, "markdown", True))

    def _status_position(self) -> str:
        value = str(getattr(self.display, "tui_statusbar", "top") or "top").lower()
        return value if value in {"off", "top", "bottom"} else "top"

    async def _request_stop(self) -> None:
        """Ask the live turn to stop; the server owns the truthful final row."""
        if not self._turning:
            self._commit(Text(t("stop.none"), style=self.theme.style("muted")))
            return
        if not self.conversation_id:
            self._commit(Text(t("stop.nothing_yet"), style=self.theme.style("muted")))
            return
        await self.app.request_turn_stop(
            self.conversation_id, requested_by="tui:operator"
        )
        self._commit(Text(t("stop.requested"), style=self.theme.style("warn")))

    def _commit(self, *renderables: Any) -> None:
        """Commit renderables to scrollback above the live region."""
        if not renderables:
            return
        if len(renderables) == 1:
            self.screen.emit(renderables[0])
        else:
            self.screen.emit(Group(*renderables))

    def _commit_text(self, text: str, style: str | None = None) -> None:
        for line in str(text or "").splitlines() or [""]:
            self._commit(Text(clean(line), style=style))

    # ------------------------------------------------------------------- run
    async def run(self) -> int:
        if not self._interactive:
            return await super().run()
        await self.app.initialize()
        self.terminal.enter()
        self._keys = asyncio.Queue()
        self.terminal.start_reader(self._keys, asyncio.get_running_loop())
        self._ticker = asyncio.create_task(self._tick())
        try:
            await self._commit_banner()
            self._draw()
            while True:
                key = await self._next_key()
                if key is None:
                    return 0
                if await self._handle_key(key):
                    return 0
        finally:
            await self._shutdown()

    async def _next_key(self) -> Key | None:
        if self._key_source is not None:
            return await self._key_source()
        assert self._keys is not None
        return await self._keys.get()

    def _cancel_secret(self) -> None:
        """Fail an open protected prompt when its turn ends underneath it."""
        from ..security.protected_input import ProtectedInputCancelled

        prompt, self._secret = self._secret, None
        if prompt is not None and not prompt.future.done():
            prompt.future.set_exception(
                ProtectedInputCancelled("the turn ended before an answer")
            )

    async def _shutdown(self) -> None:
        # Stop accepting new work first: an after-turn callback that is already
        # scheduled must not start a queued message after the terminal is
        # restored.
        self._closing = True
        self._cancel_secret()
        for task in (self._ticker,):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._turn_task is not None and not self._turn_task.done():
            self._turn_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._turn_task
        if self._voice_timer is not None:
            self._voice_timer.cancel()
            self._voice_timer = None
        if self._recorder is not None:
            self._recorder.cancel()
        with contextlib.suppress(Exception):
            self.history.save()
        self.screen.clear_bottom()
        self.terminal.restore()

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.2)
            if self._turning or self._approvals:
                self._draw()

    # ---------------------------------------------------------------- banner
    async def _commit_banner(self) -> None:
        settings = getattr(self.app, "settings", None)
        status = "live"
        try:
            if callable(getattr(settings, "model_status", None)):
                status = str(settings.model_status().get("status") or "live")
        except Exception:  # noqa: BLE001 - the banner never blocks a session
            status = "live"
        info = render_mod.BannerInfo(
            model=self._model,
            cwd=str(getattr(settings, "root", "") or ""),
            conversation_id=self.conversation_id or "",
            tools=self._count_tools(),
            skills=await self._count_skills(),
            agents=await self._count_agents(),
            status=status,
        )
        console = self.screen.console
        pixel_logo = (
            self._width() >= 24
            and not console.no_color
            and console.color_system in ("truecolor", "256")
        )
        self._commit(*render_mod.startup_banner(
            info, self.theme, timestamps=self._timestamps(), pixel_logo=pixel_logo,
        ))

    def _count_tools(self) -> int:
        registry = getattr(self.app, "registry", None)
        try:
            specs = registry.list_specs() if hasattr(registry, "list_specs") else []
            return len(specs)
        except Exception:  # noqa: BLE001
            return 0

    async def _count_skills(self) -> int:
        registry = getattr(self.app, "skills", None)
        try:
            items = registry.list() if hasattr(registry, "list") else []
            if hasattr(items, "__await__"):
                items = await items
            return len(list(items))
        except Exception:  # noqa: BLE001
            return 0

    async def _count_agents(self) -> int:
        registry = getattr(self.app, "agent_registry", None)
        try:
            items = registry.list() if hasattr(registry, "list") else []
            if hasattr(items, "__await__"):
                items = await items
            return len(list(items))
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------ draw
    def _draw(self) -> None:
        if not self._interactive:
            return
        size = self.terminal.size()
        if getattr(self, "_last_size", None) != size:
            # The previous region was painted at the old width; erase it with
            # the old row count before painting at the new size.
            self.screen.clear_bottom()
            self._last_size = size
        width = size.width
        height = size.height
        position = self._status_position()
        status = self._status_line(width)
        composer = self._composer_lines(width)
        popup = self._popup_lines(width)
        status_rows = 0 if position == "off" else 1
        # One spare row keeps the cursor-up escape from clamping at the top.
        budget = max(1, height - 1 - len(composer) - status_rows - len(popup))
        panel = self._panel_lines(width, budget)[:budget]
        live_budget = max(0, budget - len(panel))
        live = self._live_lines(live_budget)
        rows: list[Text] = []
        if position == "top":
            rows.append(status)
        rows.extend(panel)
        rows.extend(live)
        rows.extend(composer)
        rows.extend(popup)
        if position == "bottom":
            rows.append(status)
        self.screen.set_bottom(rows)

    def _status_line(self, width: int) -> Text:
        # Before the first turn there is no usage yet, so the context bar
        # would be omitted and the row reads "model · <session id> · elapsed"
        # — a bare number-like id with no bar beside it. 0% is truthful
        # here: nothing has been consumed this session yet.
        data = StatusData(
            model=self._model,
            context_pct=self._context_pct if self._context_pct is not None else 0.0,
            session=(self._session_title() or ""),
            elapsed_s=self._last_turn_elapsed or (time.monotonic() - self._started_at),
            tokens=self._session_tokens or None,
            latency_s=self._latency,
            compressions=self._compressions or None,
            tasks=self._tasks or None,
            subagents=self._subagents or None,
        )
        data = statusbar_mod.busy_data(
            data, getattr(self, "_busy_started", None), time.monotonic()
        )
        if self._status_position() == "off":
            return Text("")
        return statusbar_mod.compose_status(data, width, self.theme)[0]

    def _session_title(self) -> str:
        if self.conversation_id:
            return self.conversation_id[-8:]
        return os.path.basename(str(getattr(getattr(self.app, "settings", None), "root", "") or "")) or ""

    def _live_lines(self, cap: int | None = None) -> list[Text]:
        width = self._width()
        rows: list[Text] = []
        if self._thinking is not None:
            rows.extend(self._thinking.render(seconds=None))
        for tool in self._live_tools:
            rows.append(tool.render(self.theme, time.monotonic()))
        if self._box is not None:
            rows.extend(self._box.render(width, streaming=True))
        if cap is None:
            cap = max(1, self._height() - len(self._composer_lines(width)) - 4)
        if cap <= 0:
            return []
        # The live area is a bounded window: the newest rows are visible, and
        # the whole turn is committed to scrollback once, at the end. Never
        # commit a prefix here — thinking rows are prepended and tools append,
        # so a numeric prefix would freeze and re-emit the wrong rows.
        return rows[-cap:]

    def _composer_lines(self, width: int) -> list[Text]:
        display = self.composer.display_text()
        empty = not display.strip()
        if empty and bool(getattr(self.display, "placeholders", True)):
            from ..tui.strings import t as tr

            return [Text.assemble(
                (tr("prompt.you") + " ", self.theme.style("prompt")),
                (self._placeholder, self.theme.style("placeholder")),
            )]
        lines = display.split("\n") or [""]
        cursor = self.composer.display_cursor()
        row = display.count("\n", 0, cursor)
        col = cursor - (display.rfind("\n", 0, cursor) + 1)
        out: list[Text] = []
        for index, line in enumerate(lines):
            prefix = t("prompt.you") if index == 0 else t("prompt.continuation")
            text = Text(prefix + " ", style=self.theme.style("prompt"))
            if index == row:
                before, at, after = line[:col], line[col:col + 1] or " ", line[col + 1:]
                text.append(before, style=self.theme.style("text"))
                text.append(at, style=self.theme.style("cursor"))
                text.append(after + self._ghost, style=self.theme.style("ghost"))
            else:
                text.append(line, style=self.theme.style("text"))
            out.append(text)
        if self._ghost and row != self.composer.row():
            out[-1].append(self._ghost, style=self.theme.style("ghost"))
        return out

    def _popup_lines(self, width: int) -> list[Text]:
        if self._popup is None or not self._popup.visible:
            return []
        try:
            return self._popup.render(width, self.theme)
        except Exception:  # noqa: BLE001 - a popup must never break the prompt
            return []

    def _panel_lines(self, width: int, height: int) -> list[Text]:
        if self._approvals:
            panel = self._approvals[0]
            try:
                return panel.render(
                    width, self.theme, now=time.time(), height=max(3, height)
                )
            except Exception:  # noqa: BLE001
                return [Text(t("approval.title"), style=self.theme.style("warn"))]
        if self._secret is not None:
            return [
                Text(
                    f"{t('secret.title')}: {self._secret.question}",
                    style=self.theme.style("warn"),
                ),
                Text(
                    self._secret.masked() or " ",
                    style=self.theme.style("text"),
                ),
                Text(t("secret.hint"), style=self.theme.style("muted")),
            ]
        panel = self._panel
        if panel is None:
            return []
        try:
            return panel.render(width, max(3, height), self.theme)
        except TypeError:
            return panel.render(width, self.theme)
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------- key router
    async def _handle_key(self, key: Key) -> bool:
        """Handle one key. Returns True when the session should exit."""
        if key.kind == "eof":
            return True
        now = time.monotonic()
        # Ctrl+C is global: the second press within 2 s always exits, including
        # while a panel is open (where the first press closes/denies instead).
        if key.ctrl and key.name == "c":
            if now - self._last_ctrl_c <= 2.0:
                return True
            self._last_ctrl_c = now
            if self._approvals:
                await self._apply_approval(self._approvals[0], self._approvals[0].cancel())
                self._draw()
            elif self._panel is not None:
                self._panel = None
                self._draw()
            elif self._turning:
                await self._request_stop()
            else:
                self._commit(Text(t("interrupt.once"), style=self.theme.style("muted")))
                self._draw()
            return False
        if self._approvals:
            await self._approval_key(key)
            self._draw()
            return False
        if self._secret is not None:
            await self._secret_key(key)
            self._draw()
            return False
        if self._panel is not None:
            await self._panel_key(key)
            self._draw()
            return False
        if key.kind == "paste":
            self.composer.insert_paste(key.text)
            self._after_edit()
            return False
        if key.kind == "text" and not key.ctrl:
            self.composer.insert(key.text)
            self._after_edit()
            return False

        ctrl = key.ctrl
        name = key.name

        # Global hotkeys first.
        if ctrl and name == "l":
            self.screen.redraw()
            self._draw()
            return False
        if ctrl and name == "o":
            await self._open_model_picker()
            return False
        if ctrl and name == "t":
            await self._open_agents_panel()
            return False
        if ctrl and name == "x":
            await self._open_session_switcher()
            return False
        if ctrl and name == "g":
            await self._open_editor()
            return False
        if ctrl and name == "s":
            if self.composer.is_empty and self._drafts.drafts:
                self._open_drafts_panel()
            else:
                self._stash_draft()
            return False
        if ctrl and name == "b":
            await self._toggle_voice()
            return False
        if ctrl and name == "y":
            self._toggle_thinking()
            return False
        if ctrl and name == "k" and self._queued:
            await self._dequeue_next()
            return False
        if ctrl and name == "p":
            if self.composer.chip_at_cursor() is not None:
                self.composer.expand_paste_at_cursor()
            else:
                self._open_palette()
            self._after_edit()
            return False

        # Completion popup keys.
        if self._popup is not None and self._popup.visible:
            if name in {"up", "down"}:
                self._popup.move(-1 if name == "up" else 1)
                self._draw()
                return False
            if name == "enter" and not key.shift:
                current = self._popup.current()
                word = self.composer.current_word()[2]
                # An exactly typed command should submit, not be "completed"
                # into the same text with a trailing space and need a second
                # Enter. Enter still applies a partial completion (R10).
                if current is not None and word == current.display_name:
                    self._popup = None
                else:
                    insert = self._popup.accept()
                    self._popup = None
                    if insert is not None:
                        self._apply_completion(insert)
                    self._after_edit()
                    return False
            elif name == "tab":
                insert = self._popup.accept()
                self._popup = None
                if insert is not None:
                    self._apply_completion(insert)
                self._after_edit()
                return False
            elif name == "esc":
                self._popup = None
                self._draw()
                return False

        if name == "esc":
            if self._ghost:
                self._ghost = ""
                self._draw()
                return False
            if now - self._last_esc <= 0.7:
                self._discard_draft()
                self._last_esc = 0.0
            else:
                self._last_esc = now
            self._draw()
            return False

        if name == "enter":
            if key.shift or key.ctrl:
                self.composer.newline()
            elif not self.composer.add_continuation():
                await self._submit()
                if self._exit_requested:
                    return True
            self._after_edit()
            return False
        if name == "tab":
            self._accept_ghost_or_complete()
            self._after_edit()
            return False
        if name == "backspace":
            self.composer.backspace()
            self._after_edit()
            return False
        if name == "delete":
            self.composer.delete()
            self._after_edit()
            return False
        if name == "left":
            if key.alt:
                self.composer.move_word_left()
            else:
                self.composer.move_left()
            self._after_edit()
            return False
        if name == "right":
            if key.alt:
                self.composer.move_word_right()
            else:
                self.composer.move_right()
            self._after_edit()
            return False
        if name == "home":
            self.composer.home()
            self._after_edit()
            return False
        if name == "end":
            self.composer.end()
            self._after_edit()
            return False
        if name == "up":
            if self._popup is not None and self._popup.visible:
                self._popup.move(-1)
            else:
                self.composer.up()
            self._after_edit()
            return False
        if name == "down":
            if self._popup is not None and self._popup.visible:
                self._popup.move(1)
            else:
                self.composer.down()
            self._after_edit()
            return False
        if ctrl and name == "a":
            self.composer.home()
            self._after_edit()
            return False
        if ctrl and name == "e":
            self.composer.end()
            self._after_edit()
            return False
        if ctrl and name == "u":
            self.composer.kill_to_start()
            self._after_edit()
            return False
        if ctrl and name == "k":
            self.composer.kill_to_end()
            self._after_edit()
            return False
        if ctrl and name == "w":
            self.composer.delete_word_back()
            self._after_edit()
            return False
        return False

    def _after_edit(self) -> None:
        # Typing between two Esc presses is not a double-Esc.
        self._last_esc = 0.0
        self._update_completion()
        self._draw()

    # ------------------------------------------------------------ completion
    def _catalog_items(self) -> list[completion_mod.CompletionItem]:
        try:
            return completion_mod.slash_items(slash_catalog(self.app))
        except Exception:  # noqa: BLE001
            return []

    def _update_completion(self) -> None:
        before = self.composer.display_text()[: self.composer.display_cursor()]
        self._ghost = ""
        if not completion_mod.needs_popup(before):
            self._popup = None
            return
        items = self._catalog_items()
        self._ghost = completion_mod.ghost_suggestion(before, items)
        word_start, _word_end, word = self.composer.current_word()
        popup = self._popup or completion_mod.CompletionPopup()
        popup.open(items)
        popup.filter(word)
        self._popup = popup if popup.items else None

    def _accept_ghost_or_complete(self) -> None:
        if self._ghost:
            self.composer.insert(self._ghost)
            self._ghost = ""
            return
        if self._popup is not None and self._popup.visible:
            insert = self._popup.accept()
            self._popup = None
            if insert is not None:
                self._apply_completion(insert)

    def _apply_completion(self, insert: str) -> None:
        start, end, _word = self.composer.current_word()
        self.composer.text = self.composer.text[:start] + insert + self.composer.text[end:]
        self.composer.cursor = start + len(insert)
        self._ghost = ""
        self._popup = None

    # ---------------------------------------------------------------- submit
    async def _submit(self) -> None:
        # A bare number right after /resume picks that conversation.
        if self._resume.armed:
            row = self._resume.feed(self.composer.text.strip())
            if row is not None:
                self.composer.clear()
                self._switch_conversation(row.id)
                self._commit(Text(
                    t("resume.resumed", id=clean(row.id)), style=self.theme.style("ok")
                ))
                self._draw()
                return
        text = self.composer.submitted_text()
        if not text.strip():
            return
        self.history.append(text)
        self.composer.clear()
        self._ghost = ""
        self._popup = None

        if text.startswith("!"):
            await self._run_shell(text[1:])
            return
        # Interpolation output is untrusted data. Only a line the operator
        # actually started with a slash may become a command; a command's
        # output that happens to begin with "/" is sent as text.
        raw = text
        if "{!" in text:
            text = await shell_mod.expand_interpolations(text)
        command = parse_command(text) if raw.lstrip().startswith("/") else None
        if command is not None:
            name, args = command
            if self._turning and name in steer_mod_names():
                await self._midturn(name, args, text)
            else:
                await self._slash(name, args, text)
            self._draw()
            return
        self._commit_user_echo(text)
        if self._turning:
            self._queued.append(text)
            self._draw()
            return
        self._start_turn(text)

    def _commit_user_echo(self, text: str) -> None:
        lines = render_mod.user_echo(
            text, self.theme,
            when=self._now_stamp() if self._timestamps() else None,
        )
        self._commit(*lines)

    def _start_turn(self, text: str) -> None:
        if self.conversation_id:
            # Snapshot the boundary this turn starts from. Fire-and-forget: a
            # checkpoint failure must never stop the message being sent.
            conversation = self.conversation_id

            async def _auto() -> None:
                with contextlib.suppress(Exception):
                    await checkpoints_mod.save_checkpoint(
                        conversation, label=text.strip()[:60]
                    )

            with contextlib.suppress(RuntimeError):
                asyncio.create_task(_auto())
        self._turning = True
        self._busy_started = time.monotonic()
        self._live_tools = []
        self._thinking = None
        self._box = None
        self._live_committed = 0
        self._final: dict[str, Any] = {}
        self._turn_started = time.monotonic()
        self._turn_task = asyncio.create_task(self._run_turn(text))
        loop = asyncio.get_running_loop()

        def _schedule(task: asyncio.Task[Any]) -> None:
            with contextlib.suppress(RuntimeError):
                loop.create_task(self._after_turn(task))

        self._turn_task.add_done_callback(_schedule)

    async def _refresh_counters(self) -> None:
        """Read the durable counters the status bar can show (R7).

        Best effort and post-turn only: these are informational segments, and
        a missing table on a fresh install must not break a draw.
        """
        if self.conversation_id:
            with contextlib.suppress(Exception):
                row = await db.fetchone(
                    "SELECT COUNT(*) AS n FROM compactions WHERE conversation_id=?",
                    (self.conversation_id,),
                )
                self._compressions = int(row["n"]) if row is not None else 0
        with contextlib.suppress(Exception):
            row = await db.fetchone(
                "SELECT COUNT(*) AS n FROM tasks "
                "WHERE status IN ('queued','running','waiting')"
            )
            self._tasks = int(row["n"]) if row is not None else 0
        with contextlib.suppress(Exception):
            from ..agents.activity import activity_summary

            summary = await activity_summary()
            self._subagents = int(summary.get("recent") or 0)
        self._draw()

    async def _run_turn(self, text: str) -> None:
        try:
            async for event in self._ask_events(text):
                self._handle_turn_event(event)
                self._draw()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a TUI must not crash
            self._commit(Text(
                errors_mod.plain_error(exc), style=self.theme.style("error")
            ))
            self._commit(Text(
                errors_mod.loggable_detail(exc), style=self.theme.style("muted")
            ))

    async def _after_turn(self, task: asyncio.Task[Any]) -> None:
        if self._closing:
            return
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()
        self._cancel_secret()
        self._commit_turn_tail()
        self._turning = False
        self._busy_started = None
        if self._closing:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.create_task(self._refresh_counters())
        self._draw()
        if self._queued and not self._eof:
            next_text = self._queued.pop(0)
            self._commit_user_echo(next_text)
            self._start_turn(next_text)

    def _commit_turn_tail(self) -> None:
        width = self._width()
        rows: list[Text] = []
        if self._thinking is not None:
            # Respect the operator's collapsed state: a collapsed section
            # commits as its one-line header (the full text stays in the
            # durable transcript), an expanded one commits in full. Forcing
            # it open here made "collapsible" true for the API only (R14).
            rows.extend(self._thinking.render(seconds=self._last_turn_elapsed or None))
        for tool in self._live_tools:
            rows.append(tool.render(self.theme, time.monotonic()))
        if self._box is not None and self._box.text.strip():
            # The finished answer keeps its bordered box and LEO + HH:MM
            # header in scrollback, markdown or not. Emitting bare Markdown
            # here dropped both (R3).
            self._last_answer_text = self._box.text
            self._last_answer_stamp = self._box.timestamp
            self._last_answer_conversation = self.conversation_id
            rows.extend(self._box.render(width, streaming=False))
        for row in rows:
            self.screen.emit(row)
        final = self._final
        status = str(final.get("status") or "")
        usage = final.get("usage") or {}
        stats = render_mod.TurnStats(
            status=status,
            provider=str(final.get("provider") or ""),
            model=str(final.get("model") or ""),
            elapsed_s=time.monotonic() - getattr(self, "_turn_started", time.monotonic()),
            tokens=_usage_tokens(usage) or None,
            context_pct=self._context_pct,
        )
        self.screen.emit(render_mod.footer(stats, self.theme))
        self._live_tools = []
        self._thinking = None
        self._box = None
        self._live_committed = 0

    def _handle_turn_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "run.started":
            self.conversation_id = event.get("conversation_id") or self.conversation_id
        elif kind == "thinking.delta":
            delta = str(event.get("delta") or "")
            if delta:
                if self._thinking is None:
                    self._thinking = render_mod.ThinkingSection(self.theme)
                self._thinking.add(delta)
        elif kind == "message.delta":
            delta = str(event.get("delta") or "")
            if delta:
                if self._box is None:
                    self._box = render_mod.ResponseBox(
                        self.theme,
                        markdown=self._markdown_on(),
                        timestamp=self._now_stamp() if self._timestamps() else None,
                    )
                self._box.add(delta)
        elif kind == "tool.started":
            self._live_tools.append(_ToolRow(
                name=str(event.get("name") or "tool"),
                arguments=event.get("arguments"),
                call_id=str(event.get("tool_call_id") or ""),
            ))
        elif kind == "tool.finished":
            call_id = str(event.get("tool_call_id") or "")
            for tool in reversed(self._live_tools):
                if tool.finished is None and (not call_id or tool.call_id == call_id):
                    tool.finished = time.monotonic()
                    tool.ok = bool(
                        not event.get("is_error") and event.get("success", True) is not False
                    )
                    tool.detail = first_line(event.get("result"))
                    break
        elif kind in {"compaction.notice", "compaction.progress", "command.progress"}:
            text = str(event.get("message") or event.get("content") or "")
            if text:
                self._commit(Text(text, style=self.theme.style("muted")))
        elif kind == "approval.required":
            asyncio.create_task(self._open_tool_approval(event))
        elif kind == "message.finished":
            self._final = event
            usage = event.get("usage") or {}
            tokens = _usage_tokens(usage)
            if tokens:
                self._session_tokens += tokens
            self._context_pct = self._context_pct_from(usage)
            self._latency = time.monotonic() - getattr(self, "_turn_started", time.monotonic())
            self._last_turn_elapsed = self._latency
            if event.get("model"):
                self._model = str(event.get("model"))
            if self._box is not None:
                self._box.set_text(str(event.get("content") or self._box.text))
            self._speak_in_background(str(event.get("content") or ""))
        elif kind == "error":
            self._commit(Text(
                errors_mod.plain_error(event, has_tools=bool(self._live_tools)),
                style=self.theme.style("error"),
            ))

    def _context_pct_from(self, usage: dict[str, Any]) -> float | None:
        # Context fullness is the peak input of the turn, not the summed
        # input across rounds: each round's input already carries the
        # growing context, so the sum would overstate it. Older events (and
        # the non-stream path) carry no peak, so they fall back to the
        # last call's input, which is the peak there.
        tokens = (
            usage.get("peak_input_tokens")
            or usage.get("input_tokens")
            or usage.get("prompt_tokens")
        )
        if not tokens:
            return None
        provider = None
        settings = getattr(self.app, "settings", None)
        models = getattr(settings, "models", None)
        if models is not None:
            provider = getattr(models, "providers", {}).get(getattr(models, "default", ""))
        window = getattr(provider, "context_window", None)
        try:
            if window:
                return min(100.0, float(tokens) / float(window) * 100.0)
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return None

    # ------------------------------------------------------------- approvals
    async def _prompt_secret(
        self, *, prompt: str, purpose: str = "secret"
    ) -> Any:
        """Protected prompt drawn by the TUI: the buffer is never echoed."""
        from ..security.protected_input import (
            REQUEST_TIMEOUT_SECONDS,
            ProtectedInputCancelled,
            ProtectedInputUnavailable,
        )

        if not self._interactive:
            return await super()._prompt_secret(prompt=prompt, purpose=purpose)
        if self._secret is not None:
            raise ProtectedInputUnavailable(
                "another protected prompt is already open"
            )
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._secret = _SecretPrompt(question=prompt, future=future)
        self._draw()
        try:
            return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ProtectedInputCancelled("the protected prompt timed out") from exc
        finally:
            self._secret = None
            self._draw()

    async def _secret_key(self, key: Key) -> None:
        from ..security.protected_input import (
            MAX_SECRET_CHARS,
            ProtectedInputCancelled,
            SecretValue,
        )

        prompt = self._secret
        if prompt is None:
            return
        if key.kind in {"text", "paste"} and not key.ctrl and not key.alt:
            # Bounded like the transport: a paste cannot grow the buffer past
            # what the channel accepts (or raise inside the key handler).
            room = MAX_SECRET_CHARS - len(prompt.buffer)
            if room > 0:
                prompt.buffer += key.text[:room]
            return
        if key.name in {"backspace", "delete"}:
            prompt.buffer = prompt.buffer[:-1]
            return
        if key.name == "enter":
            value, prompt.buffer = prompt.buffer, ""
            if not prompt.future.done():
                if value:
                    prompt.future.set_result(SecretValue(value))
                else:
                    # An empty answer is a decline, never a doomed sudo.
                    prompt.future.set_exception(
                        ProtectedInputCancelled(t("secret.cancelled"))
                    )
            return
        if key.name == "esc" or (key.ctrl and key.name == "c"):
            prompt.buffer = ""
            if not prompt.future.done():
                prompt.future.set_exception(
                    ProtectedInputCancelled(t("secret.cancelled"))
                )

    def _print_approval_card(self, card: Any) -> None:
        """In the interactive surface, a card opens the selectable panel."""
        payload = card.model_dump(mode="json") if hasattr(card, "model_dump") else dict(card or {})
        try:
            panel = approval_mod.ApprovalPanel.from_payload(payload, now=time.time())
        except Exception:  # noqa: BLE001 - a malformed card still shows something
            self._commit_text(str(payload), style=self.theme.style("warn"))
            return
        self._approvals.append(panel)
        self._draw()

    def _print_terminal(self, card: Any, status: str) -> None:
        from ..security.approval_cards import schedule_terminal_text

        self._commit_text(
            schedule_terminal_text(card, status=status or str(card.status or ""))
        )

    async def _open_tool_approval(self, event: dict[str, Any]) -> None:
        approval_id = str(event.get("approval_id") or "")
        if not approval_id:
            return
        try:
            row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
        except Exception:  # noqa: BLE001 - a missing table is no row
            row = None
        payload: dict[str, Any] | None = None
        if row is not None:
            # The row is the shared projection the web/desktop cards use: it
            # adds the exact command, the classifier reason, the preview note
            # and the deadline. Falling back to a hand-built body is only for
            # a row whose card cannot be projected.
            try:
                payload = card_from_row(row).event_payload()
            except Exception:  # noqa: BLE001 - old/partial row
                payload = None
        if payload is None:
            body = clean(event.get("reason") or "")
            deadline = None
            if row is None:
                info = describe_approval(
                    action=event.get("action"),
                    name=event.get("name"),
                    risk=event.get("risk"),
                    reason=event.get("reason"),
                    resource=event.get("resource"),
                    metadata=event.get("metadata"),
                    command=event.get("command"),
                )
                body = clean(info.sentence)
                if info.command:
                    body += "\n\n" + t("approval.command", command=clean(info.command))
            if row is not None:
                metadata = _json_dict(
                    row["metadata"] if "metadata" in row.keys() else ""
                )
                # Prefer the full command: command_preview is truncated by
                # definition, and a panel built on it regresses to deciding
                # blind (R23). New rows store only command_preview (the full
                # command is unredacted and is deliberately never persisted);
                # older rows used command, so it stays as the first lookup
                # and the preview as the fallback. For a new approval the
                # panel therefore still shows the preview — that is the
                # stored limit, not a lookup bug.
                body = (
                    clean(metadata.get("command") or "")
                    or clean(metadata.get("command_preview") or "")
                    or clean(row["reason"] or "")
                    or clean(row["action"] or "")
                )
                deadline = row["expires_at"] if "expires_at" in row.keys() else None
            payload = {
                "approval_id": approval_id,
                "title": t("approval.title"),
                "body": body,
                "choices": ["approve", "deny"],
                "jobs": [],
                "deadline": deadline,
            }
        payload.setdefault("approval_id", approval_id)
        try:
            panel = approval_mod.ApprovalPanel.from_payload(payload, now=time.time())
        except Exception:  # noqa: BLE001
            return
        self._approvals.append(panel)
        self._draw()

    async def _approval_key(self, key: Key) -> None:
        panel = self._approvals[0]
        if key.kind == "text" and not key.ctrl:
            if panel.mode in {"tell", "deny_reason"}:
                panel.append(key.text)
            elif key.text.isdigit():
                decision = panel.select_number(int(key.text))
                if decision is not None:
                    await self._apply_approval(panel, decision)
            return
        if key.kind == "paste" and panel.mode in {"tell", "deny_reason"}:
            panel.append(key.text)
            return
        name = key.name
        if name == "up":
            panel.move(-1)
        elif name == "down":
            panel.move(1)
        elif name == "pgup":
            panel.previous_page()
        elif name == "pgdn":
            panel.next_page()
        elif name == "backspace" and panel.mode in {"tell", "deny_reason"}:
            panel.backspace()
        elif name == "tab":
            # Tab cycles: deny -> tell -> deny.
            if panel.mode == "choice":
                panel.start_tell()
            else:
                panel.mode = "choice"
        elif name == "enter":
            await self._apply_approval(panel, panel.submit())
        elif name in {"esc", "q"}:
            if panel.mode != "choice":
                panel.mode = "choice"
            else:
                await self._apply_approval(panel, panel.cancel())

    async def _apply_approval(
        self, panel: approval_mod.ApprovalPanel, decision: approval_mod.Decision
    ) -> None:
        if self._approvals and self._approvals[0] is panel:
            self._approvals.pop(0)
        # Esc/Ctrl+C on an untouched panel is still a decision: deny it. A
        # cancel that left the approval pending would block the held turn
        # until its deadline while the user believes they dismissed it.
        if decision.cancelled:
            decision = approval_mod.Decision(approved=False, choice="deny")
        if decision.tell and self.conversation_id:
            result = await steer_mod_steer(
                self.app, self.conversation_id, decision.tell, source="tui:tell"
            )
            # Same honesty rule as /steer: "sent to the running turn" is
            # only true while a turn runs; idle, the instruction is queued.
            if result.get("ok"):
                key = "approval.tell_sent" if self._turning else "approval.tell_queued"
                self._commit(Text(t(key), style=self.theme.style("ok")))
            else:
                self._commit(Text(
                    t("approval.tell_unavailable"), style=self.theme.style("warn"),
                ))
        try:
            row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (panel.approval_id,))
        except Exception:  # noqa: BLE001 - a missing table is no row
            row = None
        try:
            if row is not None and is_schedule_kind(row["kind"]):
                result = await self._resolve_schedule_card_tui(
                    panel.approval_id,
                    approved=decision.approved,
                    choice=decision.choice or "once",
                    deny_reason=decision.deny_reason,
                    include=decision.include,
                )
            else:
                result = await self.app.operator_resolve_approval(
                    panel.approval_id, bool(decision.approved), actor="operator:cli"
                )
        except Exception as exc:  # noqa: BLE001
            self._commit(Text(
                t("approval.failed", approval_id=clean(panel.approval_id), error=clean(exc)),
                style=self.theme.style("error"),
            ))
            self._draw()
            return
        if result.get("success", True) is False:
            self._commit(Text(
                t("approval.failed", approval_id=clean(panel.approval_id), error=clean(result.get("error"))),
                style=self.theme.style("error"),
            ))
        else:
            self._commit(Text(
                t("approval.decided", choice="approved" if decision.approved else "denied",
                  approval_id=clean(panel.approval_id)),
                style=self.theme.style("ok"),
            ))
        self._draw()

    # ------------------------------------------------------------- slash cmd
    async def _slash(self, name: str, args: list[str], text: str) -> None:
        if name in {"quit", "exit", "q"}:
            self._exit_requested = True
            return
        if name == "model" and not args:
            await self._open_model_picker()
            return
        if name == "skin":
            self._set_skin(args)
            return
        if name == "palette":
            self._open_palette()
            return
        if name in {"goal", "goals"}:
            await self._goal_command()
            return
        if name == "resume":
            await self._resume_command(args)
            return
        if name == "checkpoint":
            await self._save_checkpoint()
            return
        if name in {"checkpoints", "rewind", "rollback"}:
            await self._checkpoint_command(name, args)
            return
        if name in {"queue", "drafts"}:
            await self._queue_command(name, args)
            return
        if name == "steer":
            await self._steer_command(args)
            return
        if name == "thinking":
            self._toggle_thinking()
            return
        if name == "last":
            self._last_command()
            return
        if name in {"bg", "btw"}:
            await steer_mod_dispatch(self.app, text, conversation_id=self.conversation_id)
            return
        if name in {"help", "h"}:
            self._commit(Text.from_markup(t("help.body")))
            return
        if name == "update" and self._update_needs_confirmation(args):
            # A bare /update applies, so the interactive surface asks first.
            # Read-only verbs (check/status/history/channel) run immediately.
            self._panel = _UpdatePanel(update_panel_mod.UpdatePanel(), args)
            return
        await self._run_command_captured(name, args)

    @staticmethod
    def _update_needs_confirmation(args: list[str]) -> bool:
        """True when this /update would install rather than only report.

        The backend parser scans every token (``/update check yes`` becomes an
        apply), so the gate asks that same parser instead of looking at
        ``args[0]`` - otherwise a read-only verb followed by an apply token
        would install without the card.
        """
        from ..commands.builtins import parse_update_args

        parsed = parse_update_args(args)
        return parsed.action not in {
            "check", "status", "history", "channel", "rollback",
        }

    def _toggle_thinking(self) -> None:
        """Collapse or expand the live thinking section (R14).

        The commit keeps whatever state the operator left: a collapsed
        section commits as its one-line header, an expanded one in full.
        """
        if self._thinking is None:
            self._commit(Text(t("thinking.none"), style=self.theme.style("muted")))
            self._draw()
            return
        self._thinking.toggle()
        self._draw()

    def _last_command(self) -> None:
        """Re-show the last finished answer as its box (R3 follow-up).

        A long, tool-heavy turn can scroll its answer off a small screen;
        /last is the way back to it without scrolling the terminal. It only
        answers for the conversation the answer came from: after /resume,
        /new or a rewind fork there is no last answer here yet.
        """
        if (
            not self._last_answer_text.strip()
            or self._last_answer_conversation != self.conversation_id
        ):
            self._commit(Text(t("last.empty"), style=self.theme.style("muted")))
            return
        box = render_mod.ResponseBox(
            self.theme,
            markdown=self._markdown_on(),
            timestamp=self._last_answer_stamp,
        )
        box.set_text(self._last_answer_text)
        self._commit(*box.render(self._width(), streaming=False))

    async def _command_progress(self, stage: str, elapsed: int) -> None:
        if not self._interactive:
            return await super()._command_progress(stage, elapsed)
        from ..update.progress import label

        # The command console is captured until the final result.
        self._commit_text(label(stage, elapsed))
        self._draw()

    async def _run_command_captured(self, name: str, args: list[str]) -> None:
        buffer = io.StringIO()
        saved = self.console
        self.console = Console(file=buffer, highlight=False, width=self._width())
        try:
            handled = await super().run_command(name, args)
        finally:
            self.console = saved
        output = buffer.getvalue()
        if output.strip():
            self._commit_text(output)
        if not handled:
            self._commit(Text(
                t("command.unknown", name=name), style=self.theme.style("warn")
            ))

    def _set_skin(self, args: list[str]) -> None:
        if not args:
            self._commit(Text(t("command.skin.current", name=self.theme.name), style=self.theme.style("muted")))
            return
        name = args[0].strip().lower()
        if name not in theme_mod.SKINS:
            self._commit(Text(
                t("command.skin.unknown", name=name, names=", ".join(theme_mod.skin_names())),
                style=self.theme.style("warn"),
            ))
            return
        with contextlib.suppress(Exception):
            self.app.settings.display.skin = name
        self.theme = theme_mod.Theme(theme_mod.resolve_skin(name))
        self._commit(Text(t("command.skin.set", name=name), style=self.theme.style("ok")))
        self.screen.redraw()
        self._draw()

    async def _resume_command(self, args: list[str]) -> None:
        rows = await sessions_mod.recent_conversations(10)
        if not rows:
            self._commit(Text(t("resume.empty"), style=self.theme.style("muted")))
            return
        self._commit(Text(t("resume.title"), style=self.theme.style("panelTitle")))
        for index, row in enumerate(rows, start=1):
            when = sessions_mod.format_when(row.updated_at)
            self._commit(Text(
                t("resume.row", index=index, when=when,
                  preview=(row.preview or row.subject or row.id)[:80]),
                style=self.theme.style("text"),
            ))
        if args:
            try:
                index = int(args[0])
            except ValueError:
                self._commit(Text(t("resume.invalid"), style=self.theme.style("warn")))
                return
            if 1 <= index <= len(rows):
                self._switch_conversation(rows[index - 1].id)
                self._commit(Text(
                    t("resume.resumed", id=rows[index - 1].id), style=self.theme.style("ok")
                ))
            else:
                self._commit(Text(t("resume.invalid"), style=self.theme.style("warn")))
            return
        self._resume.arm(rows)
        self._commit(Text(
            t("resume.armed", count=len(rows)), style=self.theme.style("muted")
        ))

    def _switch_conversation(self, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        self._resume.cancel()
        self._draw()

    async def _save_checkpoint(self, label: str = "") -> None:
        """Remember the current boundary (R29).

        Rewinding is only useful if something creates a checkpoint, so the
        REPL also saves one before each new turn and `/checkpoint` saves one
        on demand. The operation is a fork later, so an extra row costs disk,
        never history.
        """
        if not self.conversation_id:
            self._commit(Text(t("checkpoint.empty"), style=self.theme.style("muted")))
            return
        try:
            saved = await checkpoints_mod.save_checkpoint(
                self.conversation_id, label=label
            )
        except Exception as exc:  # noqa: BLE001 - best effort
            self._commit(Text(clean(exc)[:200], style=self.theme.style("warn")))
            return
        if saved is not None:
            # Show the same 1..N number `/checkpoints` and `/rewind` use, not
            # the durable row id (which is not what the operator types).
            index = 1
            with contextlib.suppress(Exception):
                rows = await checkpoints_mod.list_checkpoints(
                    self.conversation_id, limit=checkpoints_mod.MAX_LIST_LIMIT
                )
                index = next(
                    (position for position, row in enumerate(rows, start=1)
                     if row.id == saved.id),
                    1,
                )
            self._commit(Text(
                t("checkpoint.created", index=index), style=self.theme.style("ok")
            ))
        else:
            self._commit(Text(t("checkpoint.empty"), style=self.theme.style("muted")))

    async def _checkpoint_command(self, name: str, args: list[str]) -> None:
        if name == "checkpoints":
            if not self.conversation_id:
                self._commit(Text(t("checkpoint.empty"), style=self.theme.style("muted")))
                return
            rows = await checkpoints_mod.list_checkpoints(
                self.conversation_id, limit=checkpoints_mod.MAX_LIST_LIMIT
            )
            if not rows:
                self._commit(Text(t("checkpoint.empty"), style=self.theme.style("muted")))
                return
            self._commit(Text(t("checkpoint.list_title"), style=self.theme.style("panelTitle")))
            for index, row in enumerate(rows, start=1):
                when = sessions_mod.format_when(row.created_at)
                self._commit(Text(
                    t("checkpoint.row", index=index, when=when, label=row.label or ""),
                    style=self.theme.style("text"),
                ))
            return
        # Save a checkpoint first when the user just asks to rewind now.
        if not self.conversation_id:
            self._commit(Text(t("checkpoint.empty"), style=self.theme.style("muted")))
            return
        try:
            index = int(args[0]) if args else 1
        except ValueError:
            self._commit(Text(t("checkpoint.unknown"), style=self.theme.style("warn")))
            return
        rows = await checkpoints_mod.list_checkpoints(
                self.conversation_id, limit=checkpoints_mod.MAX_LIST_LIMIT
            )
        if not 1 <= index <= len(rows):
            self._commit(Text(t("checkpoint.unknown"), style=self.theme.style("warn")))
            return
        new_id = await checkpoints_mod.fork_from_checkpoint(
            self.conversation_id, rows[index - 1].upto_message_id
        )
        if new_id:
            self._switch_conversation(new_id)
            self._commit(Text(
                t("checkpoint.rewound", index=index), style=self.theme.style("ok")
            ))
        else:
            self._commit(Text(t("checkpoint.unknown"), style=self.theme.style("warn")))

    async def _goal_command(self) -> None:
        goals = getattr(self.app, "goals", None)
        goal = None
        if goals is not None and self.conversation_id:
            try:
                goal = await goals.status(self.conversation_id)
            except Exception:  # noqa: BLE001 - a read-only status panel
                goal = None
        if goal is None:
            self._commit(Text(t("panel.goals.empty"), style=self.theme.style("muted")))
            return
        self._commit(Text(t("panel.goals.title"), style=self.theme.style("panelTitle")))
        self._commit(*pickers_mod.goal_lines(goal))

    async def _queue_command(self, name: str, args: list[str]) -> None:
        if name == "drafts":
            self._open_drafts_panel()
            return
        if not self._queued:
            self._commit(Text(t("panel.queue.title") + ": " + t("panel.queue.delete_hint"),
                              style=self.theme.style("muted")))
            return
        panel = pickers_mod.QueueEditor()
        for item in self._queued:
            panel.add(item)
        self._panel = _QueuePanel(panel, self)
        self._draw()

    async def _steer_command(self, args: list[str]) -> None:
        correction = " ".join(args).strip()
        if not correction:
            self._commit(Text(t("steer.empty"), style=self.theme.style("warn")))
            return
        if not self.conversation_id:
            self._commit(Text(t("steer.no_turn"), style=self.theme.style("muted")))
            return
        result = await steer_mod_steer(
            self.app, self.conversation_id, correction, source="tui"
        )
        # The correction is durable either way, but the copy must say what
        # actually happened: while a turn runs it steers live; idle, it is
        # queued for the next model step.
        if result.get("ok"):
            key = "steer.sent" if self._turning else "steer.queued"
            self._commit(Text(t(key), style=self.theme.style("ok")))
        else:
            self._commit(Text(
                str(result.get("error") or ""), style=self.theme.style("error"),
            ))

    async def _midturn(self, name: str, args: list[str], text: str) -> None:
        """Interrupt-class commands act on the live turn; they never queue."""
        if name in {"stop", "cancel"}:
            await self._request_stop()
            return
        if name in {"approve", "deny"}:
            await self._run_command_captured(name, args)
            return
        if name == "steer":
            await self._steer_command(args)
            return
        if name in {"bg", "btw"}:
            await steer_mod_dispatch(self.app, text, conversation_id=self.conversation_id)
            return

    # ----------------------------------------------------------------- shell
    async def _run_shell(self, command: str) -> None:
        command = command.strip()
        if not command:
            self._commit(Text(t("shell.empty"), style=self.theme.style("warn")))
            return
        self._commit(Text(
            t("shell.running", command=clean(command)[:120]),
            style=self.theme.style("muted"),
        ))
        result = await shell_mod.run_shell(command)
        self._commit(*shell_mod.shell_row(command, result, self.theme))
        self._draw()

    # --------------------------------------------------------------- panels
    async def _open_model_picker(self) -> None:
        try:
            picker = pickers_mod.ModelPicker(getattr(self.app, "settings", None))
        except Exception as exc:  # noqa: BLE001
            self._commit(Text(str(exc), style=self.theme.style("error")))
            return
        self._panel = _ModelPanel(picker, self)
        self._draw()

    def _open_palette(self) -> None:
        items = self._catalog_items()
        panel = pickers_mod.SelectPanel(t("panel.palette.title"), [
            pickers_mod.PanelItem(
                key=item.name, label="/" + item.name, description=item.description
            )
            for item in items
        ])
        self._panel = _PalettePanel(panel)
        self._draw()

    async def _open_session_switcher(self) -> None:
        rows = await sessions_mod.recent_conversations(20)
        panel = pickers_mod.SelectPanel(
            t("panel.sessions.title"), pickers_mod.session_items(rows)
        )
        self._panel = _SessionPanel(panel, self, rows)
        self._draw()

    async def _open_agents_panel(self) -> None:
        rows: list[dict[str, Any]] = []
        try:
            from ..agents import activity

            payload = await activity.list_activity(limit=30)
            rows = [dict(item) for item in (payload.get("agents") or [])]
        except Exception:  # noqa: BLE001 - the panel is best effort
            rows = []
        panel = pickers_mod.SelectPanel(
            t("panel.agents.title"), pickers_mod.agent_items(rows)
        )
        self._panel = _SelectCloser(panel)
        self._draw()

    def _open_drafts_panel(self) -> None:
        self._panel = _DraftPanel(self._drafts, self)
        self._draw()

    async def _panel_key(self, key: Key) -> None:
        panel = self._panel
        if panel is None:
            return
        action = await panel.handle(key)
        if action == "close":
            self._panel = None
        elif action == "new_session":
            self._panel = None
            self.conversation_id = None
            self._commit(Text(t("command.new"), style=self.theme.style("muted")))
        elif isinstance(action, tuple) and action[0] == "resume":
            self._switch_conversation(action[1])
            self._panel = None
        elif isinstance(action, tuple) and action[0] == "insert":
            self.composer.set_text(action[1])
            self._panel = None
        elif isinstance(action, tuple) and action[0] == "model":
            await self._apply_model_choice(action[1])
            self._panel = None
        elif isinstance(action, tuple) and action[0] == "draft":
            self.composer.set_text(action[1])
            self._panel = None
        elif isinstance(action, tuple) and action[0] == "dequeue":
            with contextlib.suppress(ValueError):
                self._queued.remove(action[1])
            if isinstance(self._panel, _QueuePanel):
                # Re-seed after the removal, not before: otherwise the next
                # Enter writes the removed message back into the queue.
                self._panel.panel.messages = list(self._queued)
            self._commit(Text(t("panel.queue.delete_hint"), style=self.theme.style("muted")))
        elif isinstance(action, tuple) and action[0] == "update":
            pending = self._panel
            self._panel = None
            if (
                isinstance(pending, _UpdatePanel)
                and action[1] == update_panel_mod.APPLY
            ):
                await self._run_command_captured("update", pending.args)
            else:
                self._commit(Text(
                    t("update.cancelled"), style=self.theme.style("muted")
                ))
        elif isinstance(action, tuple) and action[0] == "stay":
            self._panel = None

    async def _apply_model_choice(self, choice: Any) -> None:
        settings = getattr(self.app, "settings", None)
        try:
            provider_cfg = settings.models.providers[choice.provider]
            provider_cfg.model = choice.model
            settings.models.default = choice.provider
            self._model = choice.model
        except Exception as exc:  # noqa: BLE001
            self._commit(Text(str(exc), style=self.theme.style("error")))
            return
        # The router built its provider set at initialize() and each provider
        # cached its model. Update the live objects too, or the status bar
        # would claim a switch the next turn does not use (for a provider
        # activated with a pasted key, it would not be routable at all).
        routable = True
        router = getattr(self.app, "router", None)
        if router is not None:
            try:
                if choice.provider not in router.providers:
                    router.providers.update(router._build_providers())
                provider = router.providers.get(choice.provider)
                if provider is None:
                    routable = False
                else:
                    provider.model = choice.model
                router._cooldowns.pop(choice.provider, None)
            except Exception:  # noqa: BLE001 - the settings change still stands
                routable = True
        if choice.effort:
            flag = "--global" if choice.scope == "global" else "--session"
            dispatch = getattr(getattr(self.app, "commands", None), "dispatch", None)
            if callable(dispatch):
                with contextlib.suppress(Exception):
                    await dispatch(
                        f"/reasoning {choice.effort} {flag}", app=self.app,
                        principal="local", surface="cli", channel="cli",
                        conversation_id=self.conversation_id,
                    )
        scope = t("panel.model.scope_global") if choice.scope == "global" else t("panel.model.scope_session")
        note = "" if routable else " · restart required to route this provider"
        self._commit(Text(
            f"{clean(choice.provider)}/{clean(choice.model)} · {scope}{note}",
            style=self.theme.style("ok" if routable else "warn"),
        ))
        self._draw()

    def _stash_draft(self) -> None:
        text = self.composer.submitted_text()
        if not text.strip():
            self._commit(Text(t("composer.nothing_to_stash"), style=self.theme.style("muted")))
            return
        self._drafts.add(text)
        self.composer.clear()
        self._commit(Text(t("composer.stash.saved"), style=self.theme.style("ok")))
        self._draw()

    def _discard_draft(self) -> None:
        text = self.composer.submitted_text()
        if text.strip():
            self.history.append(text)
            with contextlib.suppress(Exception):
                self.history.save()
            self.composer.set_history(self.history.entries)
        self.composer.clear()
        self._commit(Text(t("composer.draft.discarded"), style=self.theme.style("muted")))

    async def _dequeue_next(self) -> None:
        if not self._queued:
            return
        text = self._queued.pop(0)
        self._commit(Text(
            t("panel.queue.dequeued", text=clean(text)[:80]),
            style=self.theme.style("muted"),
        ))
        if not self._turning:
            self._commit_user_echo(text)
            self._start_turn(text)
        self._draw()

    # ---------------------------------------------------------------- editor
    async def _open_editor(self) -> None:
        editor = os.getenv("VISUAL") or os.getenv("EDITOR") or ""
        if not editor:
            self._commit(Text(t("editor.not_set"), style=self.theme.style("warn")))
            return
        directory = tempfile.mkdtemp(prefix="leo-compose-")
        path = os.path.join(directory, "message.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self.composer.submitted_text())
        self.screen.clear_bottom()
        self.terminal.restore()
        try:
            subprocess.call([*editor.split(), path])
        finally:
            self.terminal.enter()
            # restore() stopped the key thread; without this the composer is
            # dead after returning from the editor.
            if self._keys is not None:
                self.terminal.start_reader(self._keys, asyncio.get_running_loop())
        try:
            with open(path, "r", encoding="utf-8") as handle:
                self.composer.set_text(handle.read())
        except OSError:
            pass
        self._draw()

    # ----------------------------------------------------------------- voice
    async def _toggle_voice(self) -> None:
        settings = getattr(self.app, "settings", None)
        config = voice_mod.voice_config(settings)
        if self._recorder is None:
            self._recorder = voice_mod.Recorder(config)
        recorder = self._recorder
        if not recorder.available:
            self._commit(Text(t("voice.off"), style=self.theme.style("warn")))
            self._draw()
            return
        if recorder.recording:
            await self._finish_voice(settings)
            return
        if recorder.start():
            self._commit(Text(t("voice.recording"), style=self.theme.style("warn")))
            # The recorder is a child process; enforce the configured cap here
            # so a forgotten toggle cannot run (and later transcribe) forever.
            with contextlib.suppress(RuntimeError):
                self._voice_timer = asyncio.get_running_loop().call_later(
                    max(1, int(config.seconds)), self._voice_cap
                )
        else:
            self._commit(Text(t("voice.off"), style=self.theme.style("warn")))
        self._draw()

    def _voice_cap(self) -> None:
        self._voice_timer = None
        if self._recorder is not None and self._recorder.recording:
            self._commit(Text(
                t("voice.cap_stopped", seconds=self._voice_seconds_cap()),
                style=self.theme.style("warn"),
            ))
            with contextlib.suppress(RuntimeError):
                asyncio.create_task(self._finish_voice(getattr(self.app, "settings", None)))

    def _voice_seconds_cap(self) -> int:
        with contextlib.suppress(Exception):
            return int(voice_mod.voice_config(getattr(self.app, "settings", None)).seconds)
        return 30

    async def _finish_voice(self, settings: Any) -> None:
        if self._voice_timer is not None:
            self._voice_timer.cancel()
            self._voice_timer = None
        recorder = self._recorder
        if recorder is None:
            return
        path = recorder.stop()
        if path is None:
            self._commit(Text(t("voice.empty"), style=self.theme.style("warn")))
            self._draw()
            return
        self._commit(Text(t("voice.transcribing"), style=self.theme.style("muted")))
        self._draw()
        try:
            text = await voice_mod.transcribe_recording(path, settings=settings)
        except Exception as exc:  # noqa: BLE001
            self._commit(Text(
                t("voice.failed", error=clean(exc)[:200]), style=self.theme.style("error")
            ))
            self._draw()
            return
        if text.strip():
            self.composer.insert(text.strip() + " ")
            self._commit(Text(
                t("voice.inserted", chars=len(text.strip())), style=self.theme.style("ok")
            ))
        else:
            self._commit(Text(t("voice.empty"), style=self.theme.style("warn")))
        self._draw()


# --------------------------------------------------------------------------- #
# Panel adapters: translate a picker's actions into TUI actions
# --------------------------------------------------------------------------- #
class _PanelBase:
    def __init__(self, panel: Any) -> None:
        self.panel = panel

    async def handle(self, key: Key) -> Any:
        name = key.name
        if name == "esc":
            return "close"
        if name == "up":
            self.panel.move(-1)
            return None
        if name == "down":
            self.panel.move(1)
            return None
        if key.kind == "text" and not key.ctrl:
            if hasattr(self.panel, "append_filter"):
                self.panel.append_filter(key.text)
            return None
        if name == "backspace" and hasattr(self.panel, "backspace_filter"):
            self.panel.backspace_filter()
            return None
        if name == "enter":
            item = self.panel.current()
            if item is None:
                return "close"
            return self.on_enter(item)
        return None

    def on_enter(self, item: Any) -> Any:
        return "close"

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        return self.panel.render(width, height, theme)


class _SelectCloser(_PanelBase):
    def on_enter(self, item: Any) -> Any:
        return "close"


class _PalettePanel(_PanelBase):
    def on_enter(self, item: Any) -> Any:
        return ("insert", "/" + item.key + " ")


class _SessionPanel(_PanelBase):
    def __init__(self, panel: Any, tui: InteractiveTUI, rows: list[Any]) -> None:
        super().__init__(panel)
        self.tui = tui
        self.rows = rows

    async def handle(self, key: Key) -> Any:
        if key.kind == "text" and not key.ctrl and key.text.lower() == "n":
            return "new_session"
        if key.kind == "text" and not key.ctrl and key.text.lower() == "d":
            # No durable close primitive exists; keep the row visible and say so.
            self.tui._commit(Text(
                t("session.close_unsupported"),
                style=self.tui.theme.style("muted"),
            ))
            return None
        return await super().handle(key)

    def on_enter(self, item: Any) -> Any:
        return ("resume", item.key)


class _ModelPanel(_PanelBase):
    def __init__(self, picker: Any, tui: InteractiveTUI) -> None:
        super().__init__(picker)
        self.tui = tui

    async def handle(self, key: Key) -> Any:
        picker = self.panel
        if key.ctrl and key.name == "g":
            scope = picker.toggle_scope()
            self.tui._commit(Text(t("model.scope", scope=scope), style=self.tui.theme.style("muted")))
            return None
        if key.name == "esc":
            if getattr(picker, "stage", "provider") != "provider":
                picker.back()
                return None
            return "close"
        if key.kind == "text" and not key.ctrl:
            if getattr(picker, "stage", "") == "model":
                picker.type_filter(key.text)
            return None
        if key.name == "backspace":
            picker.backspace_filter()
            return None
        if key.name in {"up", "down"}:
            picker.move(-1 if key.name == "up" else 1)
            return None
        if key.name == "enter":
            result = picker.enter()
            if result == "need_key":
                provider = getattr(picker, "pending_provider", None) or ""
                self.tui._panel = _KeyEntryPanel(provider, picker, self.tui)
                return None
            if isinstance(result, pickers_mod.ModelChoice):
                return ("model", result)
            return None
        return None

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        return self.panel.render(width, height, theme)


class _QueuePanel(_PanelBase):
    def __init__(self, editor: Any, tui: InteractiveTUI) -> None:
        super().__init__(editor)
        self.tui = tui

    async def handle(self, key: Key) -> Any:
        if key.name == "esc":
            if self.panel.editing is not None:
                self.panel.cancel_edit()
                return None
            return "close"
        if key.ctrl and key.name == "k":
            text = self.panel.dequeue()
            if text is not None:
                # _panel_key removes the same entry from the live queue and
                # re-seeds the panel from it.
                return ("dequeue", text)
            return None
        if key.name == "enter":
            if self.panel.editing is None:
                self.panel.begin_edit()
            else:
                self.panel.submit_edit()
                self.tui._queued[:] = list(self.panel.messages)
            return None
        if self.panel.editing is not None:
            # While editing a queued row, text keys belong to that row; the
            # generic filter path would silently drop them.
            if key.name == "backspace":
                current = self.panel.editing or ""
                self.panel.update_edit(current[:-1])
                return None
            if key.kind in {"text", "paste"} and not key.ctrl:
                self.panel.update_edit((self.panel.editing or "") + key.text)
                return None
        return await super().handle(key)

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        return self.panel.render(width, theme)


class _KeyEntryPanel(_PanelBase):
    """Collect an API key for an unconfigured provider (R27).

    The key is never rendered, logged or stored in the panel text: the display
    shows bullets, and the value is handed to the environment of the running
    process exactly as the provider config names it.
    """

    def __init__(self, provider: str, picker: Any, tui: InteractiveTUI) -> None:
        super().__init__(picker)
        self.provider = provider
        self.tui = tui
        self.text = ""

    async def handle(self, key: Key) -> Any:
        if key.name == "esc":
            return "close"
        if key.name == "backspace":
            self.text = self.text[:-1]
            return None
        if key.name == "enter":
            provider_cfg = None
            with contextlib.suppress(Exception):
                provider_cfg = self.tui.app.settings.models.providers[self.provider]
            env_name = str(getattr(provider_cfg, "api_key_env", "") or "")
            if env_name and self.text.strip():
                os.environ[env_name] = self.text.strip()
            with contextlib.suppress(Exception):
                provider_cfg.enabled = True
            choice = None
            with contextlib.suppress(Exception):
                choice = self.panel.activate_provider(self.provider, self.text)
            self.text = ""
            if choice is not None:
                return ("model", choice)
            return "close"
        if key.kind == "paste":
            self.text += key.text
            return None
        if key.kind == "text" and not key.ctrl:
            self.text += key.text
        return None

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        prompt = t("panel.model.paste_key", provider=self.provider)
        return [
            Text(prompt, style=theme.style("panelTitle")),
            Text("•" * min(48, len(self.text)), style=theme.style("cursor")),
        ]


class _DraftPanel(_PanelBase):
    def __init__(self, stash: Any, tui: InteractiveTUI) -> None:
        super().__init__(stash)
        self.tui = tui

    async def handle(self, key: Key) -> Any:
        if key.name == "esc":
            return "close"
        if key.name in {"up", "down"}:
            self.panel.move(-1 if key.name == "up" else 1)
            return None
        if key.kind == "text" and not key.ctrl and key.text.lower() == "d":
            self.panel.delete()
            return None
        if key.name == "enter":
            text = self.panel.take()
            if text is not None:
                return ("draft", text)
            return "close"
        return None

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        return self.panel.render(width, theme)


class _UpdatePanel(_PanelBase):
    """Modal confirmation for /update; the REPL runs the command on apply."""

    def __init__(self, panel: Any, args: list[str]) -> None:
        super().__init__(panel)
        self.args = list(args)

    async def handle(self, key: Key) -> Any:
        if key.kind == "text" and not key.ctrl:
            action = self.panel.select_number(key.text)
            return ("update", action) if action else None
        if key.name == "up":
            self.panel.move(-1)
            return None
        if key.name == "down":
            self.panel.move(1)
            return None
        if key.name == "enter":
            return ("update", self.panel.submit())
        if key.name in {"esc", "q"}:
            return ("update", update_panel_mod.CANCEL)
        return None

    def render(self, width: int, height: int, theme: theme_mod.Theme) -> list[Text]:
        return self.panel.render(width, theme, height=height)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _usage_tokens(usage: dict[str, Any]) -> int:
    for key in ("total_tokens", "output_tokens", "completion_tokens"):
        value = usage.get(key)
        try:
            if value:
                return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "{}"))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def steer_mod_names() -> frozenset[str]:
    from ..tui.steer import MIDTURN_COMMANDS

    return MIDTURN_COMMANDS


async def steer_mod_steer(app: Any, conversation_id: str, correction: str, *, source: str = "tui") -> dict[str, Any]:
    from ..tui.steer import steer_turn

    return await steer_turn(app, conversation_id, correction, source=source)


async def steer_mod_dispatch(app: Any, text: str, *, conversation_id: str | None) -> bool:
    from ..tui.steer import dispatch_inline

    return await dispatch_inline(app, text, conversation_id=conversation_id)
