"""Durable engineering-team work items and the vocabulary shared by the team.

A work item is the durable identity of one piece of engineering work: a PR to
review, an issue to fix, a CI failure, or an audit finding from the VPS. It
carries the agent affinity - which fixer owns it, which reviewer last looked -
so a follow-up goes back to the agent that already has the context, and it
survives restarts because it lives in SQLite, not in an agent's memory.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ItemSource(str, Enum):
    GITHUB = "github"
    AUDIT = "audit"
    CI = "ci"
    MANUAL = "manual"


class ItemKind(str, Enum):
    PR_REVIEW = "pr_review"
    REVIEW_FOLLOWUP = "review_followup"
    ISSUE_FIX = "issue_fix"
    CI_FAILURE = "ci_failure"
    AUDIT_FINDING = "audit_finding"

    @property
    def is_pull_request(self) -> bool:
        return self in (ItemKind.PR_REVIEW, ItemKind.REVIEW_FOLLOWUP)


class ItemState(str, Enum):
    NEW = "new"
    TRIAGED = "triaged"
    REVIEWING = "reviewing"
    CHANGES_REQUESTED = "changes_requested"
    FIXING = "fixing"
    VERIFYING = "verifying"
    APPROVED = "approved"
    MERGE_READY = "merge_ready"
    MERGED = "merged"
    BLOCKED = "blocked"
    ESCALATED = "escalated"
    CLOSED = "closed"


TERMINAL_STATES = frozenset({ItemState.MERGED, ItemState.CLOSED})


class Priority(str, Enum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


@dataclass(frozen=True)
class TeamSignal:
    """One external observation that may create or advance a work item.

    ``signal_id`` identifies the observation itself (for example a PR head SHA
    plus comment count). Recording the same signal twice is a no-op, so a
    watcher restart can never replay work.
    """

    source: ItemSource
    external_key: str
    kind: ItemKind
    signal_id: str
    title: str = ""
    url: str = ""
    priority: Priority = Priority.P2
    head_sha: str | None = None
    comments: int = 0
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        return f"{self.kind.value}:{self.signal_id}"


@dataclass(frozen=True)
class TeamItem:
    id: str
    source: ItemSource
    external_key: str
    kind: ItemKind
    state: ItemState
    title: str = ""
    url: str = ""
    priority: Priority = Priority.P2
    fixer_agent_id: str | None = None
    reviewer_agent_id: str | None = None
    head_sha: str | None = None
    reviewed_sha: str | None = None
    round: int = 0
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    @property
    def needs_review(self) -> bool:
        """A PR item whose latest head has not been reviewed yet."""
        return bool(
            self.kind.is_pull_request
            and self.head_sha
            and self.head_sha != self.reviewed_sha
        )

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES


@dataclass(frozen=True)
class TeamEvent:
    id: int
    item_id: str
    at: str
    kind: str
    actor: str = ""
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)
