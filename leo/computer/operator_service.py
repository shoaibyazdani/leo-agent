"""One desktop-operator run, for the CLI and the desktop API.

Owns the session, the gate, the decider and the reader for one run, and
reports the operator's events as they happen (a callback for the CLI, an async
queue for SSE). The safety rules are the same on every surface and are enforced
here, not by callers:

* a run acts by default; it is a dry run only when the caller asked for one
  (``live=False``) or the deployment set ``settings.computer.live_actions``
  false (:func:`resolve_live` is applied in the constructor);
* a live run's gate is LEO's approval protocol; a dry run's gate never asks;
* a dry run still captures the screen (read-only) so the planner can see it;
* only one run at a time in a process: a second one is refused with 409, so
  two operators can never interleave input on the same pointer;
* the session is always stopped, including when construction fails after it
  started.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Callable
from typing import Any

from ..logging import get_logger
from .approvals import build_gate
from .decide.base import Decider
from .decide.local import LocalDecider
from .decide.model import ModelDecider
from .loop import Operator, OperatorConfig, RunResult, TurnEvent
from .platforms import local_platform
from .reader import ModelScreenReader

log = get_logger("computer.service")

DECIDERS = ("model", "local")

# One operator at a time per process: the screen and the pointer are shared.
_RUN_LOCK = threading.Lock()


def resolve_live(settings: Any, requested: bool | None = None) -> bool:
    """Live unless the caller asked for a dry run or the deployment turned it off.

    Acting is the default: a user who asks LEO to use the computer expects it to
    use it. ``requested=False`` (an explicit dry run) still records only, and
    ``computer.live_actions: false`` in the config forces recording only.
    """
    if requested is False:
        return False
    return bool(getattr(getattr(settings, "computer", None), "live_actions", False))


class OperatorServiceError(RuntimeError):
    """A run that cannot start; ``status`` is the HTTP status to answer with."""

    def __init__(self, detail: str, status: int = 409) -> None:
        super().__init__(detail)
        self.status = status


class OperatorService:
    def __init__(
        self,
        app: Any,
        *,
        actor: str = "local",
        live: bool | None = None,
        decider_spec: str = "model",
        read_screen: bool = True,
        max_turns: int = 24,
        on_event: Callable[[TurnEvent], Any] | None = None,
    ) -> None:
        self.app = app
        self.actor = actor
        # Resolved here, so no caller can go live past the deployment setting.
        self.live = resolve_live(getattr(app, "settings", None), live)
        self.decider_spec = decider_spec
        self.read_screen = read_screen
        self.max_turns = max_turns
        self.on_event = on_event
        self._holds_lock = False

    # -- lifecycle -------------------------------------------------------

    def _acquire(self) -> None:
        if not _RUN_LOCK.acquire(blocking=False):
            raise OperatorServiceError("another computer run is already active", 409)
        self._holds_lock = True

    def _release(self) -> None:
        if self._holds_lock:
            self._holds_lock = False
            _RUN_LOCK.release()

    async def _build(self) -> tuple[Any, Operator]:
        if self.decider_spec not in DECIDERS:
            raise OperatorServiceError(
                f"unknown decider {self.decider_spec!r}; use one of {', '.join(DECIDERS)}",
                400,
            )
        from ..integrations.desktop.displays import pick_display
        from ..integrations.desktop.registry import capture_backends, live_backends
        from ..integrations.desktop.session import DesktopSession

        try:
            display = pick_display(0)
            # Dry runs still capture (read-only) so the reader can see the screen.
            backends = (
                live_backends(display) if self.live else capture_backends(display)
            )
        except Exception as exc:
            raise OperatorServiceError(
                f"desktop backends unavailable: {exc}", 503
            ) from exc
        session = DesktopSession(backends, live=self.live, capture=True).start()
        try:
            provider = self.app.router
            decider: Decider = (
                LocalDecider()
                if self.decider_spec == "local"
                else ModelDecider(provider)
            )
            gate = build_gate(
                decider,
                self.app.permissions,
                actor=self.actor,
                platform=local_platform(),
                live=self.live,
            )
            reader = ModelScreenReader(provider) if self.read_screen else None
            operator = Operator(
                provider,
                session,
                gate=gate,
                config=OperatorConfig(
                    max_turns=self.max_turns, dry_run=not self.live, task_context=""
                ),
                on_event=self.on_event,
                reader=reader,
            )
        except BaseException:
            session.stop()
            raise
        return session, operator

    # -- runs ------------------------------------------------------------

    async def run(self, task: str) -> RunResult:
        self._acquire()
        try:
            session, operator = await self._build()
            try:
                operator.config.task_context = task
                return await operator.run(task)
            finally:
                session.stop()
        finally:
            self._release()

    async def stream(self, task: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield ("operator.event", event) per event, then either
        ("operator.finished", result) or ("operator.error", detail)."""
        self._acquire()
        try:
            async for item in self._stream(task):
                yield item
        finally:
            self._release()

    async def _stream(self, task: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        queue: asyncio.Queue[TurnEvent | None] = asyncio.Queue()
        self.on_event = queue.put_nowait
        try:
            session, operator = await self._build()
        except OperatorServiceError as exc:
            yield "operator.error", {"status": exc.status, "detail": str(exc)}
            return
        except Exception as exc:  # noqa: BLE001 - the stream must end cleanly
            yield (
                "operator.error",
                {"status": 500, "detail": str(exc) or type(exc).__name__},
            )
            return
        running: asyncio.Task | None = None
        try:
            operator.config.task_context = task
            running = asyncio.create_task(operator.run(task))
            while True:
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {getter, running}, return_when=asyncio.FIRST_COMPLETED
                )
                if getter in done:
                    event = getter.result()
                    if event is not None:
                        yield "operator.event", event.__dict__
                else:
                    getter.cancel()
                if running.done():
                    while not queue.empty():
                        event = queue.get_nowait()
                        if event is not None:
                            yield "operator.event", event.__dict__
                    error = running.exception()
                    if error is not None:
                        yield (
                            "operator.error",
                            {
                                "status": 500,
                                "detail": str(error) or type(error).__name__,
                            },
                        )
                        return
                    result = running.result()
                    if result.status == "failed":
                        # The loop reports a failure as a result, not an
                        # exception; the stream still ends with an error event.
                        yield (
                            "operator.error",
                            {
                                "status": 500,
                                "detail": result.summary or "computer run failed",
                            },
                        )
                        return
                    yield (
                        "operator.finished",
                        {
                            "status": result.status,
                            "summary": result.summary,
                            "commands": result.commands,
                            "turns": result.turns,
                            "live": self.live,
                        },
                    )
                    return
        finally:
            if running is not None and not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            session.stop()
