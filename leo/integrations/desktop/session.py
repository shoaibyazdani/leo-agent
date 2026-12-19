"""One desktop session: capture thread, newest frame, input executor.

The operator loop asks :meth:`DesktopSession.frame` for the newest screenshot
and gives each running command to :meth:`DesktopSession.execute`; the executor
turns it into OS input events (or records them in a dry run) and posts them in
order, letting go of held keys and buttons on failure or stop.

Safety:

* the executor is the only code here that posts input, and it runs only after
  the operator's gate allowed the line;
* ``live`` is decided once, at construction, from an explicit opt-in;
* ``execute(dry_run=True)`` never posts, even on a live session;
* one session per process owner is the caller's business: :func:`close_sessions`
  in the tools module stops them, and the session stops its capture thread on
  :meth:`stop`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ...computer.clock import SessionClock
from ...computer.commands import Command
from ...computer.types import Frame
from .capturer import Capturer
from .executor import Executor
from .interrupt import UserInputMonitor
from .registry import PlatformBackends
from .ring import FrameRing


@dataclass
class SessionResult:
    ok: bool
    detail: str = ""


class DesktopSession:
    """The platform side of the operator's ``DesktopBackend`` protocol."""

    def __init__(
        self,
        backends: PlatformBackends,
        *,
        live: bool = False,
        capture: bool = True,
        interrupt: bool = True,
        clock: SessionClock | None = None,
        fps: float = 4.0,
        max_edge: int = 1280,
        jpeg_quality: int = 70,
    ) -> None:
        self.backends = backends
        self.live = live
        # A dry session runs no capture thread by default: nothing needs a
        # frame to record events, and a thread that cannot capture would only
        # loop on errors.
        self.capture = capture
        self.clock = clock or SessionClock()
        self.ring = FrameRing()
        self.capturer = Capturer(
            backends.capture,
            backends.display,
            self.clock,
            ring=self.ring,
            fps=fps,
            max_edge=max_edge,
            jpeg_quality=jpeg_quality,
        )
        self.executor = Executor(
            backends.input, self.clock, backends.killswitch, live=live
        )
        # The listen-only input monitor: real user input interrupts typing and
        # Esc twice stops everything. On a dry session it is not started.
        self.monitor: UserInputMonitor | None = None
        if live and interrupt:
            self.monitor = UserInputMonitor(
                backends.killswitch,
                on_kill=self._on_kill,
            )
            self.executor.user_event_count = lambda: self.monitor.user_events
        self._started = False
        self._killed = False

    @property
    def dry_run(self) -> bool:
        return not self.live

    def _on_kill(self) -> None:
        # Esc twice: stop, and let go of anything held, now.
        self._killed = True
        self.executor.release_all()

    def start(self) -> DesktopSession:
        """Start capture and (live only) the interrupt monitor.

        Fails closed: a live session whose monitor cannot start raises rather
        than running input with no user stop.
        """
        if not self._started:
            if self.capture:
                self.capturer.start()
            if self.monitor is not None:
                self.monitor.start()
                if self.monitor.error:
                    # Do not leave the capture thread (or a late tap) running
                    # with no owner: tear both down before raising, and let a
                    # failing stop of one never skip the other.
                    error = self.monitor.error
                    try:
                        self.monitor.stop()
                    finally:
                        self.capturer.stop()
                    raise RuntimeError(f"input monitor unavailable: {error}")
            self._started = True
        return self

    def stop(self) -> None:
        if self._started:
            # Fail closed first: an in-flight execute must halt at its next
            # event boundary instead of posting the rest with no monitor and
            # no capturer behind it. release_all still posts (it only lets go).
            self.backends.killswitch.trigger("session stopped")
            self.executor.release_all()
            if self.monitor is not None:
                self.monitor.stop()
            self.capturer.stop()
            self._started = False

    async def frame(self) -> Frame:
        """The newest captured frame, waiting briefly for the first one.

        A session with capture off has none: it says so instead of waiting.
        """
        if not self.capture:
            raise RuntimeError("this session does not capture the screen")
        newest = self.ring.newest()
        if newest is not None:
            return newest
        for _ in range(50):
            await asyncio.sleep(0.02)
            newest = self.ring.newest()
            if newest is not None:
                return newest
        raise RuntimeError(
            "no screen frame was captured (Screen Recording permission?)"
        )

    async def elements(self):
        """Accessibility table; the AX reader arrives with the tools phase."""
        return None

    def _frame_for_events(self) -> Frame:
        """The newest frame, or a synthetic one from the display geometry.

        A dry session runs no capture thread; event planning still needs the
        display mapping, and nothing is posted, so the geometry is enough.
        """
        frame = self.ring.newest()
        if frame is not None:
            return frame
        display = self.backends.display
        return Frame(
            jpeg=b"",
            width=max(1, int(display.width_pt)),
            height=max(1, int(display.height_pt)),
            t=self.clock.now(),
            display=display,
        )

    async def execute(self, cmd: Command, *, dry_run: bool = False) -> SessionResult:
        """Run one allowed command through the executor.

        ``dry_run`` is the operator's setting: the events are planned and
        recorded, but the input backend is never touched.
        """
        # A recording backend (dry session) records; a live one is never
        # touched while the caller asked for a dry run.
        result = await self.executor.execute(
            cmd, self._frame_for_events(), post=not (self.live and dry_run)
        )
        if result.error:
            return SessionResult(False, result.error)
        posted = "posted" if self.live and not dry_run else "recorded"
        return SessionResult(True, f"{posted} {len(result.events)} event(s)")

    def interrupt(self) -> None:
        """Stop the session (the kill switch, Esc twice)."""
        self.backends.killswitch.trigger("stopped by operator")

    @property
    def stopped(self) -> bool:
        return bool(self.backends.killswitch.stopped)

    @property
    def killed(self) -> bool:
        return self._killed
