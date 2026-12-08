"""Routing rules: what the team should do next with one work item.

Pure decisions, no I/O. The watcher and the worker both call :func:`decide` so
there is exactly one policy for "who acts next", and a test can walk the whole
state machine without a database or a model.

Continuity rule: whenever the next action is fixing, and the item already has a
fixer, the route reuses that fixer. A fresh agent gets the work only when no
fixer was assigned yet or the caller reports it is gone.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .models import ItemState, Priority, TeamItem


class RouteAction(str, Enum):
    TRIAGE = "triage"
    REVIEW = "review"
    FIX = "fix"
    VERIFY = "verify"
    MERGE = "merge"
    ESCALATE = "escalate"
    IGNORE = "ignore"


@dataclass(frozen=True)
class Route:
    action: RouteAction
    role: str
    item_id: str
    reason: str
    reuse_fixer: bool = False
    round: int = 0

    @property
    def actionable(self) -> bool:
        return self.action not in (RouteAction.IGNORE,)


_ROLE = {
    RouteAction.TRIAGE: "triage",
    RouteAction.REVIEW: "reviewer",
    RouteAction.FIX: "fixer",
    RouteAction.VERIFY: "qa",
    RouteAction.MERGE: "merge_master",
    RouteAction.ESCALATE: "operator",
    RouteAction.IGNORE: "none",
}


def _route(
    item: TeamItem,
    action: RouteAction,
    reason: str,
    *,
    reuse_fixer: bool = False,
) -> Route:
    return Route(
        action=action,
        role=_ROLE[action],
        item_id=item.id,
        reason=reason,
        reuse_fixer=reuse_fixer,
        round=item.round,
    )


def decide(
    item: TeamItem,
    *,
    review_verdict: str | None = None,
    new_signal: bool = False,
    max_rounds: int = 3,
    fixer_available: bool = True,
) -> Route:
    """The next action for ``item``.

    ``review_verdict`` is the latest reviewer result (``approved`` or
    ``changes_requested``); ``new_signal`` says whether something new arrived
    since the last decision; ``fixer_available`` lets the caller report that the
    assigned agent no longer exists.
    """
    if item.terminal:
        return _route(item, RouteAction.IGNORE, "item is already closed")

    approved = item.state in (ItemState.APPROVED, ItemState.MERGE_READY)
    if item.round >= max_rounds and not approved:
        return _route(
            item,
            RouteAction.ESCALATE,
            f"round {item.round} reached the {max_rounds}-round cap",
        )

    def fix(reason: str) -> Route:
        reuse = bool(item.fixer_agent_id) and fixer_available
        return _route(item, RouteAction.FIX, reason, reuse_fixer=reuse)

    if item.state is ItemState.NEW:
        if item.kind.is_pull_request:
            return _route(item, RouteAction.REVIEW, "new pull request")
        return _route(item, RouteAction.TRIAGE, "new non-PR work needs triage")

    if item.state is ItemState.TRIAGED:
        if item.kind.is_pull_request:
            return _route(item, RouteAction.REVIEW, "triaged pull request")
        return fix("triaged issue is ready for a fixer")

    if item.state is ItemState.REVIEWING:
        if review_verdict == "changes_requested":
            return fix("review requested changes")
        if review_verdict == "approved":
            return _route(item, RouteAction.VERIFY, "review approved; verify first")
        if new_signal and item.fixer_agent_id:
            return fix("new review comment on an already-reviewed PR")
        return _route(item, RouteAction.IGNORE, "waiting for the reviewer")

    if item.state is ItemState.CHANGES_REQUESTED:
        return fix("changes were requested")

    if item.state is ItemState.FIXING:
        if item.needs_review:
            return _route(item, RouteAction.REVIEW, "fixer pushed a new head")
        if new_signal:
            return fix("new signal while fixing")
        return _route(item, RouteAction.IGNORE, "fixer is working")

    if item.state is ItemState.VERIFYING:
        return _route(item, RouteAction.VERIFY, "waiting for verification")

    if item.state is ItemState.APPROVED:
        return _route(item, RouteAction.MERGE, "approved and ready to merge")

    if item.state is ItemState.MERGE_READY:
        return _route(item, RouteAction.MERGE, "merge was already prepared")

    if item.state is ItemState.BLOCKED:
        if item.priority in (Priority.P0, Priority.P1):
            return _route(item, RouteAction.ESCALATE, "blocked high-priority item")
        return _route(item, RouteAction.IGNORE, "blocked low-priority item")

    if item.state is ItemState.ESCALATED:
        return _route(item, RouteAction.IGNORE, "already escalated to the operator")

    return _route(item, RouteAction.IGNORE, f"no rule for state {item.state.value}")


def next_round(item: TeamItem) -> int:
    """The round a fixer starts: a re-fix is a new round, a first fix is 1."""
    return max(1, int(item.round) + (1 if item.state is not ItemState.NEW else 0))


__all__ = ["Route", "RouteAction", "decide", "next_round"]
