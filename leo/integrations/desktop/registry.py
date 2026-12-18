"""Explicit, injectable registry of the platform backends.

Every seam has one interface and at least two implementations: the real one
for this OS and a fake for tests. The registry is passed in, never looked up
through module-level globals, so a test can run the whole operator without
touching the host.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PlatformBackends:
    """The OS seams of one operator session.

    ``display`` is the display the model sees; ``input`` posts OS input events;
    ``front`` reads and activates the frontmost app; ``capture`` grabs frames.
    ``killswitch`` is shared by the executor and the interrupt reader.
    """

    display: Any
    input: Any
    front: Any | None
    capture: Any
    killswitch: Any

    def describe(self) -> dict[str, str]:
        return {
            "input": str(getattr(self.input, "name", type(self.input).__name__)),
            "capture": str(getattr(self.capture, "name", type(self.capture).__name__)),
            "front": str(getattr(self.front, "name", "none"))
            if self.front is not None
            else "none",
        }


def live_backends(
    display: Any, *, exclude_bundle_ids: list[str] | None = None
) -> PlatformBackends:
    """The real backends of this OS (requires the permissions the OS asks for)."""
    from ...computer.killswitch import KillSwitch
    from .capture_backends import make_backend
    from .focus import make_front_app
    from .quartz_backend import QuartzBackend

    if sys.platform == "win32":
        from .windows_backend import WindowsBackend

        input_backend = WindowsBackend()
    else:
        input_backend = QuartzBackend()
    return PlatformBackends(
        display=display,
        input=input_backend,
        front=make_front_app(),
        capture=make_backend(exclude_bundle_ids=exclude_bundle_ids),
        killswitch=KillSwitch(),
    )


def capture_backends(display: Any) -> PlatformBackends:
    """Real screen capture with recording input: read-only, changes nothing."""
    from ...computer.killswitch import KillSwitch
    from .capture_backends import make_backend
    from .quartz_backend import DryRunBackend

    return PlatformBackends(
        display=display,
        input=DryRunBackend(),
        front=None,
        capture=make_backend(),
        killswitch=KillSwitch(),
    )


def dry_run_backends(display: Any) -> PlatformBackends:
    """Recording backends that change nothing on the host."""
    from ...computer.killswitch import KillSwitch
    from .quartz_backend import DryRunBackend

    class NullCapture:
        name = "dry-run"

        def grab(self, display, max_edge):  # pragma: no cover - never called in tests
            raise RuntimeError("no screen capture in a dry run")

    return PlatformBackends(
        display=display,
        input=DryRunBackend(),
        front=None,
        capture=NullCapture(),
        killswitch=KillSwitch(),
    )
