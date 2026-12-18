"""One desktop session: capture thread, newest frame, input executor.

The operator loop asks :meth:`DesktopSession.frame` for the newest screenshot
and gives each running command to :meth:`DesktopSession.execute`; the executor
turns it into OS input events (or records them in a dry run) and posts them in
order, letting go of held keys and buttons on failure or stop.

Safety: the executor is the only code here that posts input, and it runs only
after the operator's gate allowed the line. ``live`` is decided once, at
construction, from an explicit opt-in.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ...computer.clock import SessionClock
from ...computer.commands import Command
from ...computer.types import Frame
from .capturer import Capturer
from .executor import Executor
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
        clock: SessionClock | None = None,
        fps: float = 4.0,
        max_edge: int = 1280,
        jpeg_quality: int = 70,
    ) -> None:
        self.backends = backends
        self.live = live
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
        self._started = False

    @property
    def dry_run(self) -> bool:
        return not self.live

    def start(self) -> DesktopSession:
        if not self._started:
            self.capturer.start()
            self._started = True
        return self

    def stop(self) -> None:
        if self._started:
            self.executor.release_all()
            self.capturer.stop()
            self._started = False

    async def frame(self) -> Frame:
        """The newest captured frame, waiting briefly for the first one."""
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
        return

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

        ``dry_run`` is the operator's setting; a session that is live still
        records instead of posting when the caller says dry run.
        """
        executor = self.executor
        frame = self._frame_for_events()
        if dry_run and executor.live:
            previous, executor.live = executor.live, False
            try:
                result = await executor.execute(cmd, frame)
            finally:
                executor.live = previous
        else:
            result = await executor.execute(cmd, frame)
        if result.error:
            return SessionResult(False, result.error)
        return SessionResult(True, f"posted {len(result.events)} event(s)")

    def interrupt(self) -> None:
        """Stop the session (the kill switch, Esc twice)."""
        self.backends.killswitch.trigger("stopped by operator")

    @property
    def stopped(self) -> bool:
        return bool(self.backends.killswitch.stopped)
