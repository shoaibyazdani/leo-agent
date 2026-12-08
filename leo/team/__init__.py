"""LEO's engineering team: durable work items, routing and agent affinity.

The ledger stores one item per PR/issue/CI failure/audit finding, the router
decides who acts next, and the watcher turns external deltas into signals.
Nothing here talks to a model; execution is delegated through the normal task
engine.
"""

from .ledger import TeamLedger
from .models import (
    TERMINAL_STATES,
    ItemKind,
    ItemSource,
    ItemState,
    Priority,
    TeamEvent,
    TeamItem,
    TeamSignal,
)
from .router import Route, RouteAction, decide, next_round
from .watcher import (
    TeamWatcher,
    WatchResult,
    priority_for,
    signals_from_findings,
    signals_from_issues,
)

__all__ = [
    "TERMINAL_STATES",
    "ItemKind",
    "ItemSource",
    "ItemState",
    "Priority",
    "Route",
    "RouteAction",
    "TeamEvent",
    "TeamItem",
    "TeamLedger",
    "TeamSignal",
    "TeamWatcher",
    "WatchResult",
    "decide",
    "next_round",
    "priority_for",
    "signals_from_findings",
    "signals_from_issues",
]
