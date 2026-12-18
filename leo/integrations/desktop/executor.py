"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field

from ...computer.clock import SessionClock
from ...computer.commands import ELEMENT_VERBS, Command
from ...computer.killswitch import KillSwitch
from ...computer.types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {
    "move",
    "click",
    "double",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "wait",
}


def type_refusal(n: int, limit: int) -> str | None:
    """Why a type line of `n` characters is refused where one line types at
    most `limit`, else None."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None


class Executor:
    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        live: bool = False,
    ):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self._post = True
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None
        # The kill path runs release_all on the monitor thread while a command
        # may be posting on the execute thread: one at a time.
        self._state_lock = threading.Lock()

    async def execute(
        self, cmd: Command, frame: Frame | None, *, post: bool | None = None
    ) -> ExecResult:
        """Plan one command and post it (or record it).

        ``post=False`` plans the events and keeps them in the result without
        touching the input backend, even on a live executor: that is what the
        operator's dry-run mode promises. The default posts (a recording
        backend only records; a live one is used only when the session says
        so).
        """
        posting = True if post is None else post
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            # Only a client that sent the element table can act on its ids.
            res.error = "element commands need a client with an element table"
            return res
        if cmd.verb == "open" and self.live:
            # Opening apps and folders is done by the LEO desktop app.
            res.error = "open needs the LEO desktop app"
            return res
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the LEO desktop app"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "type" and limit is not None:
            # A backend that types one character at a time (Windows, public
            # #1260) takes at most `limit` per line, as the Windows client.
            # The brain refuses such a line first (Brain.refuses) and goes on;
            # this is the backstop for any other caller.
            res.error = type_refusal(len(cmd.args.get("text", "")), limit)
            if res.error:
                return res
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            with self._state_lock:
                held = deepcopy(self.held)
            res.events = plan_events(cmd, mapping, held)
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res, posting)
        except BaseException:
            # Only a real posting may have left keys down; a dry run holds
            # nothing on the host, so releasing there would be phantom input.
            if posting:
                self.release_all()
            raise
        if res.error and posting:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = posting and self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult, posting: bool) -> None:
        prev: OSEvent | None = None
        count = (
            self.user_event_count
            if posting and self.live and res.command.verb == "type"
            else None
        )
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if (
                self.live
                and prev is not None
                and prev.kind == "mouse_move"
                and ev.kind == "mouse_down"
            ):
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if posting:
                # Post and track under one lock: Esc twice on the monitor
                # thread must never run between a posted key_down and its
                # tracking, or release_all would see nothing held and the
                # key would stay down. The kill-path callers (DesktopSession.stop,
                # Esc twice) trigger the killswitch before release_all takes the
                # lock, so a re-check here is decisive:
                # either this post happens before the release (and is let
                # go), or the trigger is visible and nothing posts.
                with self._state_lock:
                    if self.killswitch.stopped:
                        res.error = "stopped by kill switch"
                        break
                    self.backend.post(ev)
                    self._track_held(ev)
            posted = index
            if posting and self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            prev = ev
        if posting and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def _track_held(self, ev: OSEvent) -> None:
        if ev.kind == "key_down" and ev.key not in self.held.keys:
            self.held.keys.append(ev.key)
        elif ev.kind == "key_up" and ev.key in self.held.keys:
            self.held.keys.remove(ev.key)
        elif ev.kind == "mouse_down":
            self.held.button = ev.button
            # `hold mouse` goes down where the last move left the pointer.
            self.pressed_at = (
                (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            )
        elif ev.kind == "mouse_up":
            self.held.button = None
            self.pressed_at = None
        if ev.x is not None and ev.y is not None:
            self.pointer = (ev.x, ev.y)

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        with self._state_lock:
            back = self.pressed_at if self.held.button else None
            self.pressed_at = None
            evs = release_all(self.held)
            if back is not None:
                x, y = back
                evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                    OSEvent("mouse_up", x, y, button=e.button)
                    if e.kind == "mouse_up"
                    else e
                    for e in evs
                ]
                self.pointer = back
            for ev in evs:
                try:
                    self.backend.post(ev)
                except Exception:
                    pass
            return evs
