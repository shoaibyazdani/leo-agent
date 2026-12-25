"""Per-command progress, including callbacks from asyncio.to_thread workers.

Only fixed stage names cross the gateway. Git output, environment values,
arguments and approval IDs never enter the progress stream.
"""
from __future__ import annotations

import asyncio
import time
import threading
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar

STAGES = {
    "received": "🐶 Update command received",
    "working": "⏳ Working on your command",
    "approval": "🔐 Waiting for approval to install and restart. Use the approval card or dashboard",
    "approved": "✅ Approved. Starting update",
    "check": "🔎 Checking for updates",
    "fetch": "📡 Fetching the latest changes",
    "compare": "🔍 Comparing versions",
    "guard": "🛡️ Checking the installation and local changes",
    "snapshot": "💾 Backing up the database",
    "merge": "📦 Applying the new code",
    "deps": "🧩 Installing dependencies",
    "desktop": "🖥️ Rebuilding the desktop app",
    "verify": "🩺 Starting the health monitor",
    "restart": "🔄 Scheduling restart",
    "rollback": "↩️ Restoring the previous version",
    "status": "📋 Reading update records",
    # Compaction progress (#429): exact text on every surface, never the
    # generic "working" line. Kept in step with
    # leo.models.compaction.COMPACTION_PROGRESS_NOTICE by test.
    "compacting": "🗜️ Compacting conversation…",
    "compaction_failed": (
        "🗜️ Compaction did not finish. Continuing with the full conversation."
    ),
}
#: Stages whose label is exact and static: no elapsed suffix, and the
#: heartbeat must not republish them (WhatsApp would get a fresh copy).
EXACT_STAGES = frozenset({"compacting", "compaction_failed"})
HEARTBEAT = 15.0
SLOW_COMMAND = 2.0
_sink: ContextVar[Callable[[str], None] | None] = ContextVar("update_progress", default=None)


def stage(name: str) -> None:
    sink = _sink.get()
    if sink and name in STAGES:
        sink(name)


def has_sink() -> bool:
    """Whether a surface is already listening for stage progress."""
    return _sink.get() is not None


@asynccontextmanager
async def capture_stages(sink: Callable[[str], None]):
    """Route stage() calls to ``sink`` for one block (stream turns).

    A no-op when a sink is already installed: the outer surface owns
    progress and must not be stolen by an inner helper.
    """
    if _sink.get() is not None:
        yield False
        return
    token = _sink.set(sink)
    try:
        yield True
    finally:
        _sink.reset(token)


def is_update(text: str) -> bool:
    return (text.split(maxsplit=1) or [""])[0].partition("@")[0].lower() == "/update"


def is_compact(text: str) -> bool:
    """A manual compaction command (not --clear, which summarizes nothing)."""
    tokens = text.split()
    if not tokens:
        return False
    if tokens[0].partition("@")[0].lower() not in {"/compact", "/compress"}:
        return False
    return not any(token in {"--clear", "--reset"} for token in tokens[1:])


def label(name: str, elapsed: int) -> str:
    if name in EXACT_STAGES:
        return STAGES[name]
    return f"{STAGES[name]} · {elapsed}s"


@asynccontextmanager
async def follow(
    text: str,
    send: Callable[[str, int], Awaitable[None]] | None,
    *,
    channel: str = "",
    watch_compaction: bool = False,
):
    """Publish immediately for updates and only after a delay for slow commands.

    ``watch_compaction`` also installs the sink for a non-command turn so
    an automatic compaction can announce itself (#429) without the
    generic slow-command line ever appearing for ordinary chat.
    """
    slash = text.lstrip().startswith("/")
    if not send or _sink.get() is not None or not (slash or watch_compaction):
        yield
        return
    loop = asyncio.get_running_loop()
    started = loop.time()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    active = True
    owner = threading.get_ident()

    def enqueue(name):
        if active:
            if threading.get_ident() == owner:
                queue.put_nowait(name)
            else:
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, name)

    async def publish(name):
        # Progress is best effort. Never retry an installation because a
        # transport failed, or wait indefinitely for a disconnected client.
        with suppress(Exception):
            await asyncio.wait_for(send(name, int(loop.time() - started)), 3)

    update = is_update(text)
    compact = is_compact(text)
    # The approval card is the acknowledgement for Telegram installs. Start
    # the log only on a real stage, or when no card reached this chat.
    # A bare /update now installs too, so it waits for the card like apply.
    defer = channel == "telegram" and update and text.lower().split()[1:2] in (
        [], ["apply"], ["install"], ["yes"],
    )
    if update and not defer:
        await publish("received")
    if compact:
        # Compaction progress is the notice itself (#429): show it at once
        # so the generic slow-command line never stands in for it, even
        # when reading a huge history takes longer than SLOW_COMMAND.
        await publish("compacting")

    async def pump():
        current = None if defer or not slash else (
            "received" if update else "compacting" if compact else "working"
        )
        delay = HEARTBEAT if update or compact or not slash else SLOW_COMMAND
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), delay)
            except TimeoutError:
                # Exact static stages do not heartbeat: republishing would
                # send WhatsApp a fresh copy of the same line every tick.
                if current is not None and current not in EXACT_STAGES:
                    await publish(current)
            else:
                if item is None:
                    return
                if current != item:
                    current = item
                    await publish(current)
            delay = HEARTBEAT

    token = _sink.set(enqueue)
    task = asyncio.create_task(pump())
    try:
        yield
    finally:
        active = False
        _sink.reset(token)
        queue.put_nowait(None)
        # A detached restart may already be counting down.
        try:
            await asyncio.wait_for(task, 1.0)
        except TimeoutError:
            pass


class ChannelCard:
    """Edit only a message we sent to this admission's original destination."""

    def __init__(self, adapter, target, thread=None):
        self.adapter, self.target, self.thread = adapter, target, thread
        self.message_id = None
        self.history: list[str] = []
        self.last_sent = -100.0

    def final(self, answer: str) -> str:
        # Keep a compact record after the last edit. Long answers retain the
        # transport's normal splitting behavior.
        if not self.message_id or len(self.history) < 2 or self.history[0] not in {"received", "approved"}:
            return answer
        summary = "\n".join(STAGES[n] for n in self.history[1:])
        result = f"🐶 Update log\n{summary}\n\n{answer}"
        return result if len(result) <= 3800 else answer

    async def publish(self, name: str, elapsed: int):
        edit = getattr(self.adapter, "edit_message_text", None)
        repeat = bool(self.history and self.history[-1] == name)
        if not repeat:
            self.history.append(name)
        line = label(name, elapsed)
        if self.message_id:
            body = "\n".join([*(STAGES[n] for n in self.history[-9:-1]), line])
            try:
                if await edit(self.target, self.message_id, body):
                    return
            except Exception:
                pass
            self.message_id = None
        # Channels without edits get milestones, not a new message every tick.
        if repeat and time.monotonic() - self.last_sent < 60:
            return
        extra = {}
        if self.thread and getattr(self.adapter, "supports_threaded_text", False):
            extra["thread_id"] = self.thread
        result = await self.adapter.send(self.target, line, **extra)
        self.last_sent = time.monotonic()
        if callable(edit) and isinstance(result, dict) and result.get("message_id") and result.get("success", True):
            self.message_id = str(result["message_id"])


async def stream_command(text, dispatch):
    """Yield transient UI status while the ordinary dispatch still owns the result."""
    if not (is_update(text) or is_compact(text)) or _sink.get() is not None:
        yield await dispatch()
        return
    queue = asyncio.Queue()

    async def report(name, elapsed):
        queue.put_nowait(label(name, elapsed))

    async def run():
        try:
            async with follow(text, report):
                return await dispatch()
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(run())
    try:
        while (message := await queue.get()) is not None:
            yield message
        yield await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
