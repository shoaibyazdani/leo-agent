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
    """Run one task from the command line, printing each dispatched line.

    The run itself (session, gate, decider, reader, safety locks) is
    :class:`leo.computer.operator_service.OperatorService`, shared with the
    desktop API so both surfaces behave identically.
    """
    from .loop import TurnEvent
    from .operator_service import OperatorService, OperatorServiceError

    def on_event(event: TurnEvent) -> None:
        line = f"[{event.kind}] {event.command}"
        if event.detail:
            line += f"  ({event.detail})"
        print(line, flush=True)

    service = OperatorService(
        app,
        live=resolve_live(app.settings, live),
        decider_spec=decider_spec,
        read_screen=read_screen,
        max_turns=max_turns,
        on_event=on_event,
    )
    try:
        return await service.run(task)
    except OperatorServiceError as exc:
        raise ValueError(str(exc)) from None
