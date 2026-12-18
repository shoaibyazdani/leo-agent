"""One desktop-operator run, for the CLI and the desktop API.

Owns the session, the gate, the decider and the reader for one run, and
reports the operator's events as they happen (a callback for the CLI, an async
queue for SSE). The safety rules are the same on every surface:

* a run is live only when asked AND ``settings.computer.live_actions`` allows;
* a live run's gate is LEO's approval protocol; a dry run's gate never asks;
* a dry run still captures the screen (read-only) so the planner can see it;
* the session is always stopped, including when construction fails after it
  started.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

from ..logging import get_logger
from .approvals import build_gate
from .cli import DECIDERS, resolve_live  # noqa: F401 - re-exported
from .decide.base import Decider
from .decide.local import LocalDecider
from .decide.model import ModelDecider
from .loop import Operator, OperatorConfig, RunResult, TurnEvent
from .platforms import local_platform
from .reader import ModelScreenReader

log = get_logger("computer.service")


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
        live: bool = False,
        decider_spec: str = "model",
        read_screen: bool = True,
        max_turns: int = 24,
        on_event: Callable[[TurnEvent], Any] | None = None,
    ) -> None:
        self.app = app
        self.actor = actor
        self.live = live
        self.decider_spec = decider_spec
        self.read_screen = read_screen
        self.max_turns = max_turns
        self.on_event = on_event

    async def _build(self) -> tuple[Any, Operator]:
        if self.decider_spec not in DECIDERS:
            raise OperatorServiceError(
                f"unknown decider {self.decider_spec!r}; use one of {', '.join(DECIDERS)}",
                400,
            )
        from ..integrations.desktop.displays import pick_display
        from ..integrations.desktop.registry import capture_backends, live_backends
        from ..integrations.desktop.session import DesktopSession

        display = pick_display(0)
        # Dry runs still capture (read-only) so the reader can see the screen.
        backends = live_backends(display) if self.live else capture_backends(display)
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

    async def run(self, task: str) -> RunResult:
        session, operator = await self._build()
        try:
            operator.config.task_context = task
            return await operator.run(task)
        finally:
            session.stop()

    async def stream(self, task: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """Yield ("event", event) per operator event, then ("finished", result)."""
        queue: asyncio.Queue[TurnEvent | None] = asyncio.Queue()
        self.on_event = queue.put_nowait
        session, operator = await self._build()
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
                    # Drain what was queued before the finish.
                    while not queue.empty():
                        event = queue.get_nowait()
                        if event is not None:
                            yield "operator.event", event.__dict__
                    result = await running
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
            if not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            session.stop()
