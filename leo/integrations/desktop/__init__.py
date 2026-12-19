"""Desktop platform backends for the LEO computer operator.

The OS-specific half of ``leo/computer``: screen capture, input injection,
accessibility front-app handling, the frame ring and the executor. Ported from
Freefall (MIT); see ``THIRD_PARTY_NOTICES.md``.

Every seam is injectable (:class:`PlatformBackends`), so the operator loop can
run end to end with fakes and the real backends are used only in a live run.
"""

from __future__ import annotations

from .registry import PlatformBackends, dry_run_backends, live_backends
from .session import DesktopSession, SessionResult

__all__ = [
    "DesktopSession",
    "PlatformBackends",
    "SessionResult",
    "dry_run_backends",
    "live_backends",
]
