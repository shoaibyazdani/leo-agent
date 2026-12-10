"""Durable standing goals with a bounded, auditable judge loop.

A goal is an objective that outlives one turn. After each qualifying chat turn
the :class:`~leo.goals.service.GoalService` asks a judge model whether the goal
is achieved; if not, and while its persisted continuation/token budget lasts, it
enqueues one more ordinary turn. Nothing here bypasses the normal chat, tool or
permission machinery.

Goals are either conversation-scoped (the loop above) or operator-scoped: one
global list with an optional conversation link. Operator goals are never
auto-continued; an explicit judge pass records progress in place and never
enqueues a turn.
"""

from .judge import GoalJudge
from .service import GoalService
from .store import GoalStore

__all__ = ["GoalJudge", "GoalService", "GoalStore"]
