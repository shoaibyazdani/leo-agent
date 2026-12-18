"""``leo computer``: run the desktop operator from the command line.

    leo computer run "open the downloads folder and find report.pdf"
    leo computer run "..." --live          # with settings.computer.live_actions

The planner is the configured LEO model; risk questions go to a fast model
decider (or the offline heuristic with ``--decider local``); the screen's
element table comes from the accessibility tree when the client has one, and
from the vision model reader otherwise. A run is a dry run unless both
``--live`` and ``computer.live_actions`` allow it, exactly like the tools.

In a dry run the gate is not live: a confirmation is reported as "would ask"
and the line does not run, and no approval card is created for an action that
executes nothing.
"""

from __future__ import annotations

from typing import Any

from ..logging import get_logger

log = get_logger("computer.cli")

DECIDERS = ("model", "local")


def resolve_live(settings: Any, requested: bool) -> bool:
    """Live only when the caller asked AND the deployment allows it."""
    return bool(requested) and bool(getattr(settings.computer, "live_actions", False))


async def _run(
    app: Any,
    task: str,
    *,
    live: bool,
    decider_spec: str,
    max_turns: int,
    read_screen: bool,
) -> Any:
    if decider_spec not in DECIDERS:
        raise ValueError(
            f"unknown decider {decider_spec!r}; use one of {', '.join(DECIDERS)}"
        )
    from ..integrations.desktop.displays import pick_display
    from ..integrations.desktop.registry import capture_backends, live_backends
    from ..integrations.desktop.session import DesktopSession
    from .approvals import build_gate
    from .decide.base import Decider
    from .decide.local import LocalDecider
    from .decide.model import ModelDecider
    from .loop import Operator, OperatorConfig, TurnEvent
    from .platforms import local_platform
    from .reader import ModelScreenReader

    settings = app.settings
    live = resolve_live(settings, live)
    display = pick_display(0)
    # A dry operator still wants frames for the reader: real capture is
    # read-only, while its input stays on the recording backend.
    backends = live_backends(display) if live else capture_backends(display)
    session = DesktopSession(backends, live=live, capture=True).start()
    try:
        provider = app.router
        decider: Decider = (
            LocalDecider() if decider_spec == "local" else ModelDecider(provider)
        )
        gate = build_gate(
            decider,
            app.permissions,
            platform=local_platform(),
            live=live,
        )
        reader = ModelScreenReader(provider) if read_screen else None

        def on_event(event: TurnEvent) -> None:
            line = f"[{event.kind}] {event.command}"
            if event.detail:
                line += f"  ({event.detail})"
            print(line, flush=True)

        operator = Operator(
            provider,
            session,
            gate=gate,
            config=OperatorConfig(
                max_turns=max_turns, dry_run=not live, task_context=task
            ),
            on_event=on_event,
            reader=reader,
        )
        return await operator.run(task)
    finally:
        session.stop()
