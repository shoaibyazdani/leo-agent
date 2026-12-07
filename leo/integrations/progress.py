"""Live progress for a working turn, on the channel that asked for it.

A long turn is silent: the operator sends a request, the agent runs twenty tool
calls, and the only thing on the screen is a typing indicator. This mirrors the
turn into ONE message that is edited in place, so the work is visible without a
flood of notifications:

    🛠 **12s** · 3 steps
    📍 Found the quoted-operator bug; patching the splitter now.
    ✓ `shell` `pytest -q`
    ✓ `patch` `leo/tools/shell_policy.py`

Deliberate properties:

* One message, edited. Telegram rate-limits edits, so flushes are throttled and a
  burst of tool calls collapses into the latest state instead of many sends.
* Narrated, not just logged. The model's own sentence for the working round
  ("found X; patching Y now") sits above the tool rows, so the operator reads
  intent and finding, not only the tail of a command log.
* Redacted, truncated arguments. A command can contain a token; the preview is
  squeezed through the same redaction patterns the executor uses and capped.
* Cosmetic only. A failed send or edit is counted and never raised, because a
  progress line must never break the turn it is describing.
"""

from __future__ import annotations

import asyncio
import fnmatch
import re
import time
from collections import deque
from typing import Any

from ..logging import get_logger

_LOG = get_logger("integrations.progress")

DEFAULT_INTERVAL_SECONDS = 4.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 30.0
DEFAULT_IDLE_SECONDS = 20.0
# A stalled turn is closed only after a long silence while nothing is running.
# The old 45-second idle timer marked a live 30-minute test run as "done" and
# then dropped every later step, which is the frozen-card bug this guards.
DEFAULT_STALLED_SECONDS = 600.0
DEFAULT_MAX_STEPS = 3
DEFAULT_MIN_STEPS = 6
DEFAULT_SIGNIFICANT_TOOLS = (
    "shell", "terminal", "patch", "write_file", "file_move", "file_copy",
    "git_*", "browser_navigate",
)
ARGUMENT_PREVIEW_CHARS = 52
NARRATION_MAX_CHARS = 240

# Tools whose effect is a file write read better with a marker than a bare name.
_WRITE_TOOLS = frozenset({"write_file", "patch", "file_move", "file_copy"})
_REDACTIONS = (
    re.compile(r"(?i)(token|secret|password|api[_-]?key|bearer)\s*[=:]\s*\S+"),
    re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"),          # telegram bot tokens
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
)


def _preview(value: Any) -> str:
    text = " ".join(str(value).split())
    for pattern in _REDACTIONS:
        text = pattern.sub("[redacted]", text)
    if len(text) > ARGUMENT_PREVIEW_CHARS:
        text = text[: ARGUMENT_PREVIEW_CHARS - 1] + "…"
    return text


_NARRATION_MARKUP = re.compile(r"[*`]+")


def _narration_text(value: Any) -> str:
    """The model's own status line: what it is doing, in its words.

    A working round's assistant text is prose: sometimes one sentence, sometimes
    a heading and a list. The card has one line for it, so take the first
    substantive line, strip the markup Telegram's legacy Markdown would choke
    on, redact anything secret-shaped, and cap it.
    """
    for raw in str(value or "").splitlines():
        line = " ".join(raw.split())
        if not line or line.startswith("```"):
            continue
        line = re.sub(r"^(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)", "", line)
        for pattern in _REDACTIONS:
            line = pattern.sub("[redacted]", line)
        line = _NARRATION_MARKUP.sub("", line).strip()
        if len(line) < 3:
            continue
        if len(line) > NARRATION_MAX_CHARS:
            line = line[: NARRATION_MAX_CHARS - 1].rstrip() + "…"
        return line
    return ""


def _short_path(value: Any) -> str:
    """Drop the leading workspace so a path reads as `leo/app.py`, not `/root/...`."""
    text = str(value or "")
    for marker in ("/leo-agent-import/", "/hermes-workspace/"):
        if marker in text:
            return text.split(marker, 1)[1]
    return text


def _step_line(tool: str, arguments: dict[str, Any] | None, ok: bool | None) -> str:
    """One log row: `✓ `shell` `pytest -q``.

    The marker is the outcome (✓ done, ⚠️ failed), the tool name is monospace so
    the rows read as a set, and the detail is monospace because a command or a
    path is a literal string. The tool label already names the family, so a
    per-tool icon would only add noise.
    """
    args = arguments or {}
    marker = "⚠️" if ok is False else "✓"
    label = tool if tool not in {"terminal"} else "shell"
    if tool in _WRITE_TOOLS:
        detail = _short_path(
            args.get("path") or args.get("destination") or args.get("source") or ""
        )
    elif tool in {"shell", "terminal"}:
        # A command is the interesting part, but the interpreter preamble around
        # it (`cd x &&`, `set -a; . env`) crowds a one-line report. Show the verb.
        detail = _command_summary(args.get("command") or "")
    else:
        detail = _short_path(args.get("command") or args.get("path") or args.get("query") or "")
    if not detail:
        return f"{marker} `{label}`"
    return f"{marker} `{label}` {_mono(_preview(detail))}"


def _mono(text: str) -> str:
    """Wrap in a code span, without letting a backtick in the text break it."""
    return "`" + text.replace("`", "'") + "`" if text else ""


def _elapsed_text(seconds: float) -> str:
    """`12m 04s`, `45s`, `1h 02m`: a running step's own clock.

    Seconds are deliberate: the ticker must be able to prove it is still alive
    during one long command, and a minute-granularity label would leave the
    rendered text identical for up to a minute at a time.
    """
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _command_summary(value: Any) -> str:
    """Reduce a shell command to the one clause a reader recognises.

    `cd /root/x && pytest -q tests/` reads as `pytest -q tests/`; a piped chain
    keeps its first meaningful clause. The preview cap still applies afterwards.
    """
    text = " ".join(str(value or "").split())
    if not text:
        return ""
    for separator in ("&&", ";", "||"):
        head = text.split(separator, 1)[0].strip()
        if head and not head.startswith(("cd ", "set ", "source ", "export ")):
            return head
    # Only a cd/env preamble: fall through to the last clause, which is the work.
    for separator in ("&&", ";"):
        parts = [part.strip() for part in text.split(separator) if part.strip()]
        if parts:
            return parts[-1]
    return text


_COALESCED_TOOLS = frozenset({"shell", "terminal", "read_file", "search_files", "list_files"})

# Plain-English readings of a tool call, for WhatsApp's story line when the
# model has not narrated yet. No tool names, no file paths — the story, not
# the log. A shell detail that names the work (tests, a diff) picks the
# sentence; anything else gets the tool's plain phrase.
_PLAIN_STEP_PHRASES = {
    "shell": "Running a command…",
    "terminal": "Running a command…",
    "read_file": "Reading a file…",
    "search_files": "Searching the code…",
    "list_files": "Looking through the files…",
    "write_file": "Updating a file…",
    "patch": "Updating a file…",
    "file_move": "Moving a file…",
    "file_copy": "Copying a file…",
    "browser_navigate": "Checking a page…",
    "memory_search": "Searching memory…",
    "message": "Sending a message…",
}


def _row_label(row: str) -> str:
    """The tool label of a rendered row (`✓ `shell` `x`` -> `shell`), or ''."""
    match = re.search(r"`([a-z_]+)`", row)
    return match.group(1) if match else ""


class ProgressReporter:
    """Edits one chat message per working turn."""

    def __init__(self, gateway: Any, settings: Any) -> None:
        self.gateway = gateway
        self.settings = settings
        cfg = getattr(settings, "progress", None)
        self.enabled = bool(getattr(cfg, "enabled", False))
        self.interval = float(
            getattr(cfg, "min_interval_seconds", DEFAULT_INTERVAL_SECONDS) or DEFAULT_INTERVAL_SECONDS
        )
        # A channel that cannot edit a message in place (WhatsApp) gets a
        # heartbeat instead of a stream: a short status every so often, so the
        # operator sees work happening without a message per interval.
        self.heartbeat_interval = float(
            getattr(cfg, "heartbeat_interval_seconds", DEFAULT_HEARTBEAT_INTERVAL_SECONDS)
            or DEFAULT_HEARTBEAT_INTERVAL_SECONDS
        )
        self.max_steps = int(getattr(cfg, "max_steps", DEFAULT_MAX_STEPS) or DEFAULT_MAX_STEPS)
        # Kept for config compatibility, but no longer closes a live turn. The
        # only automatic close is the long stall backstop below.
        self.idle_seconds = float(
            getattr(cfg, "idle_seconds", DEFAULT_IDLE_SECONDS) or DEFAULT_IDLE_SECONDS
        )
        self.stalled_seconds = float(
            getattr(cfg, "stalled_seconds", None)
            or max(DEFAULT_STALLED_SECONDS, self.idle_seconds)
        )
        self.min_steps = int(getattr(cfg, "min_steps", DEFAULT_MIN_STEPS) or DEFAULT_MIN_STEPS)
        raw_significant = getattr(cfg, "significant_tools", None)
        self.significant_tools = tuple(
            str(pattern) for pattern in (raw_significant or DEFAULT_SIGNIFICANT_TOOLS)
        )
        self._steps: deque[str] = deque(maxlen=max(self.max_steps, 12))
        self._narration = ""
        self._significant_seen = False
        self._channel = ""
        self._target = ""
        self._thread_id: str | None = None
        self._budget = 0
        self._iteration = 0
        self._started = 0.0
        self._message_id = ""
        self._last_flush = 0.0
        self._last_step = 0.0
        self._last_text = ""
        # The call currently executing, if any. A long command reports its own
        # clock instead of looking like silence, and suppresses the stall close.
        self._running_tool = ""
        self._running_args: dict[str, Any] = {}
        self._running_since = 0.0
        self._active = False
        self._flushing = False
        self._can_edit = True
        self._verdict = "done"
        self._ticker: asyncio.Task[Any] | None = None
        self.sent = 0
        self.failed = 0
        # Streaming state. The answer is its own message; the tool card stays a
        # log. During a tool round the model's text is narration, so it is
        # pinned on the log card (📍) and the provisional answer message is
        # removed, never left to masquerade as the reply.
        self._wants_live = False
        self._live = False
        self._answer = ""
        self._answer_final = False
        self._owns_reply = False
        self._answer_message_id = ""
        self._answer_last_text = ""
        self._answer_edit_logged = False
        self._answer_flushing = False
        self._last_answer_flush = 0.0
        self._answer_discard_task: asyncio.Task[Any] | None = None
        streaming = getattr(settings, "streaming", None)
        self._stream_min_chars = int(
            getattr(streaming, "min_chars", 80) or 80
        )
        self._stream_interval = float(
            getattr(streaming, "interval_seconds", 1.2) or 1.2
        )
        self._stream_max_chars = int(
            getattr(streaming, "max_live_chars", 3_800) or 3_800
        )
        self._stream_channels = tuple(
            str(item) for item in (getattr(streaming, "channels", None) or ("telegram",))
        )

    def enable_live(self, enabled: bool = True) -> None:
        """Ask this reporter to own the answer text as well as the work rows.

        A per-turn reporter enables this when the channel is configured for
        streaming. The app-wide reporter never does, so blocking transports keep
        the existing one-card-plus-final-message behavior.
        """
        self._wants_live = bool(enabled)
        if enabled:
            # Streaming is its own switch. A deployment may want the answer to
            # stream while keeping the step-card progress lines off.
            self.enabled = True

    # -- lifecycle ---------------------------------------------------------
    async def begin(self, channel: str, target: str, budget: int = 0,
                    *, thread_id: str | None = None) -> bool:
        """Start reporting for one turn. Returns False when nothing will be sent.

        A previous report is closed first: two open "🛠 working" messages in one
        chat is how a log looks broken — the older one freezes at its last step
        while the new turn starts another.
        """
        if self._active:
            await self.end("done")
        if not self.enabled or not channel or not target:
            return False
        # Built-in surfaces have no outbound adapter: a CLI turn has no chat to
        # report into, and inventing one would be noise.
        try:
            adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
        except Exception:  # noqa: BLE001 - unknown channel is simply not reportable
            return False
        if not hasattr(adapter, "send"):
            return False
        # A channel that cannot edit a message in place (WhatsApp) cannot
        # stream: every intermediate flush would open a fresh message, one per
        # interval, instead of the one edited message this reporter promises.
        # Remember it here; _flush sends a short heartbeat on a long interval
        # on such a channel, and the full summary when the turn ends.
        self._can_edit = callable(getattr(adapter, "edit_message_text", None))
        self._live = bool(
            self._wants_live
            and self._can_edit
            and str(channel) in self._stream_channels
        )
        self._channel, self._target = str(channel), str(target)
        # A forum topic is part of the destination: the progress card and the
        # streamed answer must open inside the same topic the user wrote in, or
        # the work appears in the group root and the topic looks unanswered.
        self._thread_id = str(thread_id) if thread_id not in (None, "") else None
        self._budget = int(budget or 0)
        self._iteration = 0
        self._started = time.monotonic()
        self._message_id = ""
        self._last_text = ""
        self._steps.clear()
        self._narration = ""
        self._answer = ""
        self._answer_final = False
        self._owns_reply = False
        self._answer_message_id = ""
        self._answer_last_text = ""
        self._answer_edit_logged = False
        self._answer_flushing = False
        self._last_answer_flush = 0.0
        self._answer_discard_task = None
        self._significant_seen = False
        self._running_tool = ""
        self._running_args = {}
        self._running_since = 0.0
        self._active = True
        self._verdict = "done"
        self._last_flush = 0.0
        self._loop_iteration = None
        self._loop_max = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop: report on the next explicit flush
            self._ticker = None
        else:
            self._ticker = loop.create_task(self._tick())
        return True

    async def end(self, verdict: str = "done") -> None:
        """Close the report. The finished message is the final state, not a new one.

        A completion line was appended here *and* the header states the same
        completion, so every finished turn showed the outcome twice. The header
        now owns that fact; nothing is appended.
        """
        if not self._active:
            return
        self._active = False
        self._verdict = verdict
        # A terminated turn is not "still running" anything.
        self._running_tool = ""
        self._running_args = {}
        self._running_since = 0.0
        if self._ticker is not None:
            # end() can be reached from inside the ticker (idle finish); cancelling
            # the running task there would raise before the final line is written.
            if asyncio.current_task() is not self._ticker:
                self._ticker.cancel()
            self._ticker = None
        await self._flush(force=True)
        await self._finish_answer(verdict)

    def _resume_after_stall(self) -> None:
        """Reopen a card closed by the stall backstop when work arrives again.

        The backstop exists for an abandoned turn, not for a live one. If the
        process was merely quiet (a slow provider, a paused tool) and work
        resumes, dropping the new steps is the same silent failure as the old
        idle timer. Only a ``stalled`` close is resumable: a real terminal
        ``done``/``stopped`` means the turn is over.
        """
        if self._active or self._verdict != "stalled" or not self._channel or not self._target:
            return
        self._active = True
        self._verdict = "done"
        self._last_flush = 0.0
        self._last_step = time.monotonic()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no loop: the next explicit flush can report
            self._ticker = None
        else:
            self._ticker = loop.create_task(self._tick())
        _LOG.info("progress report resumed", extra={
            "channel": self._channel, "message_id": self._message_id})

    def tool_started(
        self, tool: str, arguments: dict[str, Any] | None = None,
    ) -> None:
        """Record that a tool call is executing right now.

        Completion is the only signal the old reporter had, so a thirty-minute
        test run looked exactly like a dead turn. The start of the call is a
        truthful progress fact; it opens the card immediately and lets the
        ticker show the command's own elapsed time until it returns.
        """
        if not self._active:
            self._resume_after_stall()
        if not self._active:
            return
        name = str(tool or "").strip()
        if not name:
            return
        self._running_tool = name
        self._running_args = dict(arguments) if isinstance(arguments, dict) else {}
        self._running_since = time.monotonic()
        self._last_step = self._running_since
        if self._live:
            # Text that preceded a tool call was the round's narration, not the
            # answer. It is pinned on the log card (📍) by narrate(); the
            # provisional answer message is removed so it cannot be mistaken
            # for the final reply.
            self._answer = ""
            self._answer_final = False
            self._discard_answer_soon()
        if self._is_significant(name):
            self._significant_seen = True
        if not self._message_id and self._worth_opening():
            # The first real work opens the card at once, exactly like the
            # first completed step used to.
            self._last_flush = 0.0

    def tool_finished(self) -> None:
        """Record that the in-flight call returned (successfully or not)."""
        self._running_tool = ""
        self._running_args = {}
        self._running_since = 0.0
        self._last_step = time.monotonic()

    def _is_significant(self, tool: str) -> bool:
        """True when this tool call is real work rather than a lookup.

        `memory_search` or `read_file` on its own is an answer, not a task: the
        operator does not want a "done" footer under a one-line reply. A shell
        command, a patch or a git call is work, and earns a live report.
        """
        name = str(tool or "").strip().lower()
        if not name:
            return False
        for pattern in self.significant_tools:
            if fnmatch.fnmatchcase(name, str(pattern).lower()):
                return True
        return False

    def _worth_opening(self) -> bool:
        """Whether this turn has done enough to deserve a work card at all."""
        return self._significant_seen or self._iteration >= self.min_steps

    # -- content -----------------------------------------------------------
    def note(self, tool: str, arguments: dict[str, Any] | None = None,
             ok: bool | None = None) -> None:
        """Record one executed tool call."""
        if not self._active:
            self._resume_after_stall()
        if not self._active:
            return
        self._iteration += 1
        self._last_step = time.monotonic()
        self._steps.append(_step_line(tool, arguments, ok))
        if self._is_significant(tool):
            self._significant_seen = True
        if not self._message_id and self._worth_opening():
            # The FIRST report opens immediately once the turn is worth
            # reporting, so the operator sees work start instead of waiting a
            # whole interval. Later steps must respect the throttle: forcing a
            # flush per step is what produced a progress message per tool call.
            self._last_flush = 0.0

    def narrate(self, text: Any) -> None:
        """Record the model's running commentary for this round.

        The card already says which tool ran. Narration adds the part a reader
        actually wants — what the agent believes it found and what it is doing
        about it — so a long turn reads as a story instead of a log tail. The
        latest round wins: one message, so older sentences would displace work.
        """
        if not self._active:
            self._resume_after_stall()
        if not self._active:
            return
        line = _narration_text(text)
        if line:
            self._narration = line
            self._last_step = time.monotonic()

    async def stream(self, delta: Any) -> None:
        """Append model text to the separate live answer message.

        Called once per text delta. The answer is its own message, never the
        tool log: the log stays a log, and the reply stays a reply. The first
        ``min_chars`` are buffered so a one-line answer never opens a message;
        after that edits are throttled to the configured interval.
        """
        if not self._live or not self._active:
            return
        text = str(delta or "")
        if not text:
            return
        self._answer += text
        self._last_step = time.monotonic()
        if not self._answer_message_id:
            if len(self._answer) < self._stream_min_chars:
                return
            await self._flush_answer(force=True)
            return
        if time.monotonic() - self._last_answer_flush < self._stream_interval:
            return
        await self._flush_answer(force=True)

    def final_answer(self, content: Any) -> None:
        """Hand the authoritative final answer to its own message.

        Streamed deltas are a view; the turn's persisted ``content`` is the
        truth (DSML removed, carried replies merged, redaction applied). The
        final edit uses this text, never the raw delta buffer.
        """
        if not self._live:
            return
        self._answer = str(content or "")
        self._answer_final = True

    @property
    def owns_reply(self) -> bool:
        """True when the final answer was finalized in its own message."""
        return bool(self._owns_reply)

    @property
    def message_id(self) -> str:
        return str(self._answer_message_id or "")

    async def discard(self) -> None:
        """Remove the provisional answer message; the tool log stays."""
        self._owns_reply = False
        await self._delete_answer_message()

    def _answer_text(self) -> str:
        text = str(self._answer or "").strip()
        if not text:
            return ""
        if self._answer_final:
            return text
        # While the model is writing, keep the newest text. A live message that
        # grows past Telegram's cap would be rejected and freeze at its last
        # good state; the tail is what the operator is watching anyway.
        room = max(200, self._stream_max_chars - 200)
        if len(text) > room:
            return "…" + text[-room:]
        return text

    async def _flush_answer(self, *, force: bool = False) -> None:
        """Open or edit the answer message, never the work card."""
        if not self._live or not self._answer or not self._target:
            return
        if self._answer_flushing:
            return
        now = time.monotonic()
        if not force and now - self._last_answer_flush < self._stream_interval:
            return
        self._answer_flushing = True
        self._last_answer_flush = now
        try:
            text = self._answer_text()
            if not text:
                return
            if text == self._answer_last_text and self._answer_message_id:
                return
            adapter = self.gateway._adapter(self._channel)  # noqa: SLF001
            if not self._answer_message_id:
                thread_kwargs = {"thread_id": self._thread_id} if self._thread_id else {}
                result = await adapter.send(
                    self._target, text, silent=True, **thread_kwargs
                )
                if isinstance(result, dict):
                    self._answer_message_id = str(result.get("message_id") or "")
                self._answer_last_text = text
                self._answer_edit_logged = False
                self.sent += 1
                _LOG.info("live answer opened", extra={
                    "channel": self._channel,
                    "message_id": self._answer_message_id,
                })
            else:
                edited = await adapter.edit_message_text(  # type: ignore[attr-defined]
                    self._target, self._answer_message_id, text,
                    {"inline_keyboard": []},
                )
                if edited:
                    self._answer_last_text = text
                    if not self._answer_edit_logged:
                        self._answer_edit_logged = True
                        _LOG.info("live answer editing", extra={
                            "channel": self._channel,
                            "message_id": self._answer_message_id,
                        })
                # A refused edit keeps the last good text; the next interval
                # retries. It must never open a second answer message.
        except Exception as exc:  # noqa: BLE001 - cosmetic only
            self.failed += 1
            _LOG.warning("live answer update failed", extra={
                "channel": self._channel, "error": type(exc).__name__})
        finally:
            self._answer_flushing = False

    async def _finish_answer(self, verdict: str) -> None:
        """Finalize the separate answer message, or defer to normal delivery."""
        if not self._live:
            return
        if self._answer_discard_task is not None and not self._answer_discard_task.done():
            try:
                await self._answer_discard_task
            except Exception:  # noqa: BLE001 - cleanup already logged
                pass
            self._answer_discard_task = None
        if verdict != "done" or not self._answer_final:
            await self._delete_answer_message()
            self._owns_reply = False
            return
        if not self._answer_message_id:
            self._owns_reply = False
            return
        text = self._answer_text()
        if not text or len(text) > self._stream_max_chars:
            await self._delete_answer_message()
            self._owns_reply = False
            return
        try:
            adapter = self.gateway._adapter(self._channel)  # noqa: SLF001
            edited = await adapter.edit_message_text(  # type: ignore[attr-defined]
                self._target, self._answer_message_id, text,
                {"inline_keyboard": []},
            )
        except Exception as exc:  # noqa: BLE001 - fall back to normal send
            edited = False
            self.failed += 1
            _LOG.warning("live answer final edit failed", extra={
                "channel": self._channel, "error": type(exc).__name__})
        if edited:
            self._answer_last_text = text
            self._owns_reply = True
            _LOG.info("live answer finalized", extra={
                "channel": self._channel, "message_id": self._answer_message_id,
            })
        else:
            # The card could not become the answer. Normal delivery below will
            # send the text once; never leave a truncated copy beside it.
            await self._delete_answer_message()
            self._owns_reply = False

    def _discard_answer_soon(self) -> None:
        """Delete the provisional answer when a tool round begins."""
        if not self._answer_message_id:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._answer_message_id = ""
            self._answer_last_text = ""
            return
        self._answer_discard_task = loop.create_task(self._delete_answer_message())

    async def _delete_answer_message(self) -> None:
        """Remove the provisional answer message, leaving the tool log."""
        message_id, self._answer_message_id = self._answer_message_id, ""
        self._answer_last_text = ""
        self._answer_edit_logged = False
        if not message_id:
            return
        try:
            adapter = self.gateway._adapter(self._channel)  # noqa: SLF001
            delete = getattr(adapter, "delete_message", None)
            if callable(delete):
                await delete(self._target, message_id)
        except Exception as exc:  # noqa: BLE001 - cosmetic cleanup only
            self.failed += 1
            _LOG.warning("live answer cleanup failed", extra={
                "channel": self._channel, "error": type(exc).__name__})

    def set_iteration(self, iteration: int, *, max_iterations: int | None = None) -> None:
        """Declare an iterative execution context, e.g. `iter 3/10`.

        Iteration numbers are facts the caller already has; a percentage would
        be invented, because most objectives have no measurable completion
        metric. ``iteration`` without a maximum still renders (`iter 3`), which
        stays truthful.
        """
        self._loop_iteration = max(0, int(iteration))
        if max_iterations is not None:
            self._loop_max = max(0, int(max_iterations))

    def _iteration_line(self) -> str:
        """`iter 3/10 · ` appended to the status line, or ''."""
        current = getattr(self, "_loop_iteration", None)
        if current is None:
            return ""
        limit = getattr(self, "_loop_max", None)
        if limit:
            return f"iter {current}/{limit} · "
        return f"iter {current} · "

    # -- rendering --------------------------------------------------------
    def _duration(self) -> str:
        seconds = max(0, int(time.monotonic() - self._started))
        if seconds < 60:
            return f"{seconds}s"
        return f"{seconds // 60} min"

    def _coalesced(self) -> list[str]:
        """Collapse a run of the same tool into one line: `shell ×12 · last …`.

        Twenty shell calls in a row are one fact, not twenty lines, and a reader
        wants the shape of the work plus the current step.
        """
        lines: list[str] = []
        for line in self._steps:
            # The row is `✓ `shell` `cmd``: the coalescing key is the tool label
            # inside its code span, not the first word (which is the outcome marker).
            label = _row_label(line)
            for index in range(len(lines) - 1, -1, -1):
                prior = lines[index]
                if _row_label(prior) == label and label in _COALESCED_TOOLS:
                    count = 2
                    if "×" in prior:
                        try:
                            # The row is `✓ `shell` ×2 · `git status``, so the
                            # count sits between `×` and the middot.
                            count = int(prior.split("×", 1)[1].split("·", 1)[0].strip()) + 1
                        except (IndexError, ValueError):
                            count = 2
                    # Rebuild the row in the same shape as a single step: the
                    # marker and label of the newest call, then the count and the
                    # detail. Reusing the raw line tail would print the label
                    # twice (`shell ×2 · `shell` `git status``).
                    marker = line.split(" ", 1)[0]
                    detail = re.sub(r"^\S+\s+`[a-z_]+`\s*", "", line)
                    lines[index] = f"{marker} `{label}` ×{count} · {detail}".rstrip()
                    break
            else:
                lines.append(line)
        return lines[-self.max_steps:]

    def _running_line(self) -> str:
        """`⏳ `shell` `pytest -q` · 12m 04s` while that call is still running."""
        if not self._running_tool:
            return ""
        row = _step_line(self._running_tool, self._running_args, None)
        if row.startswith("✓"):
            row = "⏳" + row[1:]
        return f"{row} · {_elapsed_text(time.monotonic() - self._running_since)}"

    def render(self) -> str:
        """One compact block: a status line, then the work itself.

        The header must never repeat a step. It used to append the latest step's
        text so a single-line report still said something; the effect was
        "done in 12s — 0 step(s)" appearing twice in the same message, which
        reads like a bug because it is one.
        """
        steps = self._coalesced()
        head = self._status_line(steps)
        # A one-step report already lives entirely in the header when that step
        # is the completion line; printing it again would duplicate it.
        body = [line for line in steps if line not in head]
        lines = [head]
        # The narration sits between the status and the raw rows: the reader
        # gets the story first, then the evidence for it.
        if self._narration:
            lines.append(f"📍 {self._narration}")
        running = self._running_line()
        if running:
            lines.append(running)
        lines.extend(body)
        return "\n".join(lines)

    def _status_line(self, steps: list[str]) -> str:
        """One bold status line: `🛠 **12s** · 3 steps`.

        Bold on the elapsed time, not on the whole line: the eye lands on how
        long the work has been running, and the step count reads as secondary.
        """
        elapsed = self._duration()
        count = self._iteration
        done = not self._active
        verdict = str(getattr(self, "_verdict", "done"))
        failed = verdict not in {"done", ""}
        counted = f"{count} step{'s' if count != 1 else ''}" if count else ""
        loop = self._iteration_line()
        if done:
            # A turn that merely went quiet is not finished. Calling it "done"
            # was the frozen-card bug: the work continued and every later step
            # was discarded.
            stalled = verdict == "stalled"
            icon = "⚠️" if failed else "✅"
            verb = "no update" if stalled else ("stopped" if failed else "done")
            # Iteration stays visible on completion: "iter 7/10" in a done
            # line tells the operator exactly how far the loop got.
            tail = (f" · {loop}{counted}" if counted else f" · {loop.rstrip(' ·')}") if loop else (
                f" · {counted}" if counted else ""
            )
            return f"{icon} **{verb} in {elapsed}**{tail}"
        tail = (f" · {loop}{counted}" if counted else f" · {loop.rstrip(' ·')}") if loop else (
            f" · {counted}" if counted else ""
        )
        return f"🛠 **{elapsed}**{tail}"

    async def _flush(self, *, force: bool = False) -> None:
        if not (self._active or force) or not self._target:
            return
        # One flush at a time. Two concurrent flushes both saw an empty
        # `_message_id` and each opened its own message, which is the duplicate
        # a reader sees as the same turn posted twice.
        if self._flushing:
            return
        now = time.monotonic()
        if not self._can_edit and self._active:
            # No edit support on this channel: a fresh message per flush would
            # flood the chat. Mid-turn, only a short heartbeat on a long
            # interval; the turn's end (end() clears _active) always flushes.
            if now - self._last_flush < self.heartbeat_interval:
                return
        elif not force and now - self._last_flush < self.interval:
            return
        self._flushing = True
        try:
            await self._flush_once(force=force)
        finally:
            self._flushing = False

    def _heartbeat_text(self) -> str:
        """One short line for a channel that cannot edit: elapsed time and the
        latest step, so the operator sees work happening without a log."""
        steps = self._coalesced()
        head = self._status_line(steps)
        running = self._running_line()
        latest = steps[-1] if steps else ""
        tail = running or latest
        if tail and tail not in head:
            return f"{head}\n{tail}"
        return head

    @staticmethod
    def _plain_phrase(label: str, detail: str) -> str:
        """A plain-English reading of one tool call, with no names or paths."""
        label = str(label or "")
        detail = str(detail or "").strip("`").lower()
        if label in {"shell", "terminal"}:
            if "pytest" in detail or "test" in detail:
                return "Running the tests…"
            if "git diff" in detail:
                return "Checking what changed…"
            if detail.startswith("git"):
                return "Checking the code…"
        return _PLAIN_STEP_PHRASES.get(label, "")

    def _plain_step(self) -> str:
        """A plain-English reading of the latest step, for the story line when
        the model has not narrated yet. A shell detail that names the work
        (tests, a diff) picks the sentence; anything else gets the tool's
        plain phrase."""
        steps = self._coalesced()
        if not steps:
            return ""
        row = steps[-1]
        label = _row_label(row)
        detail = re.sub(r"^.\s+`[a-z_]+`\s*(?:×\d+\s*·\s*)?", "", row)
        return self._plain_phrase(label, detail)

    def _running_story(self) -> str:
        """The in-flight call as a plain sentence, for channels without edits.

        It includes the call's own clock so an update is visibly new even when
        the step has not changed — WhatsApp needs a message per heartbeat, and
        an unchanged string would be deduplicated away.
        """
        phrase = self._plain_phrase(
            self._running_tool,
            _command_summary(self._running_args.get("command") or "")
            or str(self._running_args.get("path") or self._running_args.get("query") or ""),
        )
        phrase = (phrase or "Working on it").rstrip("…")
        return f"Still working ({_elapsed_text(time.monotonic() - self._running_since)}) — {phrase}…"

    def _story_text(self) -> str:
        """One friendly line for WhatsApp: the model's own story sentence, or a
        plain-English reading of the latest step when it has not narrated yet.
        No tool names, no file paths, no step counts — the story, not the log."""
        if self._active and self._running_tool:
            return self._running_story()
        if self._narration:
            line = self._narration
        else:
            line = self._plain_step()
        if not line:
            line = "Working on it…"
        if self._active:
            return line if line.endswith("…") else f"{line}…"
        verdict = str(getattr(self, "_verdict", "done"))
        failed = verdict not in {"done", ""}
        line = line.rstrip("…").strip()
        if re.match(r"(?i)^(done|finished|stopped|failed|stalled)\b", line):
            return line
        if verdict == "stalled":
            return f"No update for a while — {line}"
        if failed:
            return f"Stopped — {line}"
        return f"Done — {line}"

    async def _flush_once(self, *, force: bool) -> None:
        now = time.monotonic()
        # A turn that never did enough to deserve a report must stay silent even
        # at the final forced flush: closing a message that was never opened is
        # what put a "done" footer under every one-line answer.
        if not self._message_id and not self._worth_opening():
            return
        self._last_flush = now
        # WhatsApp cannot edit, so its message is the story — the model's own
        # sentence, or a plain-English reading of the latest step — not the
        # log. Telegram keeps the full render and edits it in place.
        if not self._can_edit:
            text = self._story_text()
        else:
            text = self.render()
        if text == self._last_text and self._message_id:
            # Nothing new to say, and the message already shows this text.
            # Re-editing identical text is what Telegram answers with
            # "message is not modified", and the retry storm that followed
            # opened a fresh message every few seconds.
            return
        try:
            adapter = self.gateway._adapter(self._channel)  # noqa: SLF001 - same package
            if not self._message_id or not self._can_edit:
                # No message yet, or this channel cannot edit one in place:
                # a fresh message is the only way to show the new state.
                thread_kwargs = {"thread_id": self._thread_id} if self._thread_id else {}
                result = await adapter.send(
                    self._target, text, silent=True, **thread_kwargs
                )
                if isinstance(result, dict):
                    self._message_id = str(result.get("message_id") or "")
                self._last_text = text
                self.sent += 1
                _LOG.info("progress message opened", extra={
                    "channel": self._channel, "message_id": self._message_id})
            else:
                edited = await adapter.edit_message_text(  # type: ignore[attr-defined]
                    self._target, self._message_id, text, {"inline_keyboard": []}
                )
                if edited:
                    self._last_text = text
                elif self._live:
                    # Never open a second work card because one edit was
                    # refused: the older card would freeze beside the new one.
                    return
                else:
                    # The edit did not land. Only then is a fresh message the
                    # right answer; setting `_last_text` first made a failed edit
                    # look delivered and a retry open a duplicate.
                    result = await adapter.send(self._target, text, silent=True)
                    if isinstance(result, dict):
                        new_id = str(result.get("message_id") or "")
                        if new_id:
                            self._message_id = new_id
                    self._last_text = text
                    self.sent += 1
        except Exception as exc:  # noqa: BLE001 - cosmetic only
            self.failed += 1
            _LOG.warning("progress update failed", extra={
                "channel": self._channel, "error": type(exc).__name__})

    async def _tick(self) -> None:
        """Refresh the elapsed time, and close only a genuinely stalled turn.

        The turn's own end is not observable from here — the caller may be a chat
        loop, a task, or a worker finishing over HTTP. The reporter used to end
        itself after ``idle_seconds`` of no completed step, which marked a live
        long-running command as "done" and dropped every later step. Completion
        now belongs to the caller; this only closes a report that has been silent
        for ``stalled_seconds`` while nothing is running, and labels it stalled
        rather than done.
        """
        try:
            while self._active:
                await asyncio.sleep(self.interval)
                if not self._active:
                    return
                idle = time.monotonic() - max(self._last_step, self._started)
                if self._iteration and not self._running_tool and idle >= self.stalled_seconds:
                    await self.end("stalled")
                    return
                if self._can_edit:
                    # The heartbeat is always worth a flush on a channel that
                    # edits in place: the elapsed time moves every tick. On a
                    # channel that cannot edit, resetting here would defeat
                    # the heartbeat interval and send a fresh message per
                    # tick instead of one per interval.
                    self._last_flush = 0.0
                await self._flush(force=True)
        except asyncio.CancelledError:  # normal shutdown of the ticker
            raise

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled, "active": self._active,
            "steps": self._iteration, "sent": self.sent, "failed": self.failed,
            "running": bool(self._running_tool),
            "verdict": self._verdict,
        }
