"""Service that owns a standing goal's lifecycle and post-turn judge loop.

The service is the only writer of goal state. It decides *whether* to continue
after a turn; it never runs a turn itself. The host supplies an
``enqueue_continuation`` callable that routes the follow-up prompt through the
ordinary chat machinery, so the loop is a chain of durable, individually
cancellable turns - not a ``while True`` inside one call.

Continuation policy by scope:

* ``conversation`` goals keep the original loop: after each qualifying turn the
  judge may enqueue one more ordinary turn in that same conversation, bounded
  by the continuation cap and token budget.
* ``operator`` goals are never auto-continued. They may link a conversation for
  transcript context, but they are excluded from that chat's loop. Their only
  judge path is an explicit :meth:`GoalService.judge_goal` pass, which records
  the verdict (reason, confidence, token charge) and can complete the goal, but
  never increments the continuation counter and never enqueues a turn.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from .. import db
from ..config import GoalsConfig
from ..contracts import GoalDecision, GoalRecord, GoalScope, GoalStatus, utcnow
from ..events import EventBus
from ..logging import get_logger
from .judge import GoalJudge
from .store import GoalStore

_LOG = get_logger("goals")

ContinuationEnqueuer = Callable[[GoalRecord, str], Awaitable[Any]]

MAX_GOAL_CHARS = 4_000
MAX_CRITERIA = 20
MAX_CRITERION_CHARS = 500


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


class GoalService:
    """Create, inspect, pause, resume, clear and judge conversation goals."""

    # The operator list a chat handle (#n) addresses. One bound shared by the
    # resolver and the /goals list so the printed number always means the same
    # goal, whatever a display filter hides.
    OPERATOR_HANDLE_LIMIT = 200

    def __init__(
        self,
        settings: Any,
        events: EventBus,
        *,
        provider: Any = None,
        enqueue_continuation: ContinuationEnqueuer | None = None,
        store: GoalStore | None = None,
        judge: GoalJudge | None = None,
    ) -> None:
        self.settings = settings
        self.events = events
        self.store = store or GoalStore()
        config = self._config()
        self.judge = judge or GoalJudge(
            provider,
            model=config.judge_model,
            timeout=config.judge_timeout_seconds,
            min_confidence=config.min_confidence,
            transcript_chars=config.transcript_chars,
        )
        self._enqueue = enqueue_continuation
        # One judge pass at a time: the read-modify-write of continuation and
        # token counters must not interleave inside this process.
        self._judge_lock = asyncio.Lock()

    # ------------------------------------------------------------------ config
    def _config(self) -> GoalsConfig:
        config = getattr(self.settings, "goals", None)
        return config if isinstance(config, GoalsConfig) else GoalsConfig()

    # ------------------------------------------------------------------ events
    async def _emit(self, topic: str, **payload: Any) -> None:
        """Publish a goal event; observability never fails a state change."""
        emit = getattr(self.events, "emit", None)
        if not callable(emit):
            return
        try:
            await emit(topic, **payload)
        except Exception:  # noqa: BLE001 - the durable row is the authority
            _LOG.exception("goal event could not be published", extra={"event": topic})

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _clean_criteria(criteria: Sequence[Any] | None) -> list[str]:
        cleaned: list[str] = []
        for item in list(criteria or []):
            text = str(item or "").strip()
            if not text or text in cleaned:
                continue
            cleaned.append(text[:MAX_CRITERION_CHARS])
            if len(cleaned) >= MAX_CRITERIA:
                break
        return cleaned

    @staticmethod
    def _clean_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
        """Keep metadata small and flat: it rides on every goal row and event."""
        if not isinstance(metadata, Mapping):
            return {}
        cleaned: dict[str, Any] = {}
        for key, value in list(metadata.items())[:20]:
            name = str(key)[:100]
            if isinstance(value, str):
                cleaned[name] = value[:500]
            elif isinstance(value, (int, float, bool)) or value is None:
                cleaned[name] = value
            else:
                cleaned[name] = str(value)[:500]
        return cleaned

    async def _live(self, conversation_id: str) -> GoalRecord:
        goal = await self.store.current(str(conversation_id))
        if goal is None:
            raise ValueError("this conversation has no active standing goal")
        return goal

    async def _transition(
        self,
        conversation_id: str,
        status: GoalStatus,
        *,
        allowed: frozenset[GoalStatus],
        reason: str = "",
        confidence: float | None = None,
    ) -> GoalRecord:
        goal = await self._live(conversation_id)
        if goal.status not in allowed:
            expected = ", ".join(sorted(item.value for item in allowed))
            raise ValueError(f"goal is {goal.status.value}; expected {expected}")
        changes: dict[str, Any] = {
            "status": status,
            "last_reason": str(reason)[:500],
        }
        if confidence is not None:
            changes["last_confidence"] = max(0.0, min(1.0, float(confidence)))
        if status is GoalStatus.COMPLETED:
            changes["completed_at"] = utcnow()
        updated = await self.store.update(goal.id, **changes)
        if updated is None:  # pragma: no cover - row cannot vanish mid-call
            raise RuntimeError(f"goal {goal.id} disappeared during transition")
        return updated

    async def _goal(self, goal_id: str) -> GoalRecord:
        """One goal by id; ``KeyError`` lets an API map a missing row to 404."""
        goal = await self.store.get(str(goal_id))
        if goal is None:
            raise KeyError(str(goal_id))
        return goal

    async def _transition_goal(
        self,
        goal_id: str,
        status: GoalStatus,
        *,
        allowed: frozenset[GoalStatus],
        reason: str = "",
        confidence: float | None = None,
    ) -> GoalRecord:
        """Id-addressed transition used by the operator surfaces."""
        goal = await self._goal(goal_id)
        if goal.status not in allowed:
            expected = ", ".join(sorted(item.value for item in allowed))
            raise ValueError(f"goal is {goal.status.value}; expected {expected}")
        changes: dict[str, Any] = {
            "status": status,
            "last_reason": str(reason)[:500],
        }
        if confidence is not None:
            changes["last_confidence"] = max(0.0, min(1.0, float(confidence)))
        if status is GoalStatus.COMPLETED:
            changes["completed_at"] = utcnow()
        updated = await self.store.update(goal.id, **changes)
        if updated is None:  # pragma: no cover - row cannot vanish mid-call
            raise RuntimeError(f"goal {goal.id} disappeared during transition")
        return updated

    # ------------------------------------------------------------------ create
    async def create(
        self,
        conversation_id: str,
        text: str,
        *,
        criteria: Sequence[Any] | None = None,
        max_continuations: int | None = None,
        token_budget: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GoalRecord:
        """Create the conversation's goal, superseding any live one.

        One live goal per conversation keeps the judge unambiguous ("which goal
        is this turn for?") and the partial unique index enforces it durably.
        """
        conversation = str(conversation_id or "").strip()
        if not conversation:
            raise ValueError("conversation_id is required")
        objective = str(text or "").strip()
        if not objective:
            raise ValueError("goal text is required")
        config = self._config()
        record = GoalRecord(
            conversation_id=conversation,
            text=objective[:MAX_GOAL_CHARS],
            criteria=self._clean_criteria(criteria),
            max_continuations=_clamp(
                max_continuations if max_continuations is not None else config.max_continuations,
                1, 20, 3,
            ),
            token_budget=_clamp(
                token_budget if token_budget is not None else config.token_budget,
                1, 1_000_000, 40_000,
            ),
            metadata=self._clean_metadata(metadata),
        )
        superseded: GoalRecord | None = None
        async with db.transaction():
            superseded = await self.store.current(conversation)
            if superseded is not None:
                await self.store.update(
                    superseded.id,
                    status=GoalStatus.CLEARED,
                    last_reason="superseded by a new goal",
                )
            stored = await self.store.insert(record)
        if superseded is not None:
            await self._emit(
                "goal.updated", goal_id=superseded.id, conversation_id=conversation,
                status=GoalStatus.CLEARED.value, reason="superseded by a new goal",
            )
        await self._emit(
            "goal.created", goal_id=stored.id, conversation_id=conversation,
            text=stored.text, criteria=list(stored.criteria),
            max_continuations=stored.max_continuations,
            token_budget=stored.token_budget,
        )
        return stored

    async def create_operator(
        self,
        text: str,
        *,
        criteria: Sequence[Any] | None = None,
        conversation_id: str | None = None,
        max_continuations: int | None = None,
        token_budget: int | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GoalRecord:
        """Create one goal in the operator's global list (never superseding).

        The optional ``conversation_id`` is context only: it lets an explicit
        judge pass read that chat's transcript. It does not enroll the goal in
        the chat's post-turn loop (see the module docstring).
        """
        objective = str(text or "").strip()
        if not objective:
            raise ValueError("goal text is required")
        linked = str(conversation_id or "").strip() or None
        config = self._config()
        record = GoalRecord(
            scope=GoalScope.OPERATOR,
            conversation_id=linked,
            text=objective[:MAX_GOAL_CHARS],
            criteria=self._clean_criteria(criteria),
            max_continuations=_clamp(
                max_continuations if max_continuations is not None else config.max_continuations,
                1, 20, 3,
            ),
            token_budget=_clamp(
                token_budget if token_budget is not None else config.token_budget,
                1, 1_000_000, 40_000,
            ),
            metadata=self._clean_metadata(metadata),
        )
        stored = await self.store.insert(record)
        await self._emit(
            "goal.created", goal_id=stored.id, conversation_id=linked,
            scope=GoalScope.OPERATOR.value, text=stored.text,
            criteria=list(stored.criteria),
            max_continuations=stored.max_continuations,
            token_budget=stored.token_budget,
        )
        return stored

    # ------------------------------------------------------------------- reads
    async def status(self, conversation_id: str) -> GoalRecord | None:
        return await self.store.current(str(conversation_id))

    async def latest(self, conversation_id: str) -> GoalRecord | None:
        return await self.store.latest(str(conversation_id))

    async def list(
        self, *, conversation_id: str | None = None, scope: str | None = None,
        status: str | None = None, limit: int = 100,
    ) -> list[GoalRecord]:
        return await self.store.list(
            conversation_id=conversation_id, scope=scope, status=status, limit=limit
        )

    async def get(self, goal_id: str) -> GoalRecord | None:
        return await self.store.get(str(goal_id))

    # --------------------------------------------------------------- lifecycle
    async def pause(self, conversation_id: str, reason: str = "paused by operator") -> GoalRecord:
        updated = await self._transition(
            conversation_id, GoalStatus.PAUSED,
            allowed=frozenset({GoalStatus.ACTIVE}), reason=reason,
        )
        await self._emit(
            "goal.paused", goal_id=updated.id,
            conversation_id=updated.conversation_id, reason=updated.last_reason,
            cause="operator",
        )
        return updated

    async def resume(self, conversation_id: str) -> GoalRecord:
        updated = await self._transition(
            conversation_id, GoalStatus.ACTIVE,
            allowed=frozenset({GoalStatus.PAUSED}), reason="resumed by operator",
        )
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=GoalStatus.ACTIVE.value, reason=updated.last_reason,
        )
        return updated

    async def clear(self, conversation_id: str, reason: str = "cleared by operator") -> GoalRecord:
        updated = await self._transition(
            conversation_id, GoalStatus.CLEARED,
            allowed=frozenset({GoalStatus.ACTIVE, GoalStatus.PAUSED}), reason=reason,
        )
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=GoalStatus.CLEARED.value, reason=updated.last_reason,
        )
        return updated

    async def complete(
        self, conversation_id: str, reason: str = "completed by operator",
        *, confidence: float | None = None,
    ) -> GoalRecord:
        updated = await self._transition(
            conversation_id, GoalStatus.COMPLETED,
            allowed=frozenset({GoalStatus.ACTIVE, GoalStatus.PAUSED}),
            reason=reason, confidence=confidence,
        )
        await self._emit(
            "goal.completed", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            reason=updated.last_reason, confidence=updated.last_confidence,
            continuations=updated.continuation_count, tokens_used=updated.tokens_used,
        )
        return updated

    # ----------------------------------------------- operator (id-addressed)
    async def resolve_operator(self, token: str) -> GoalRecord:
        """Resolve a human-addressable handle to one operator goal.

        Accepts, in order: a 1-based position in the latest ``/goals`` list
        (``2`` or ``#2``), an exact goal id, a unique id prefix, or a unique
        case-insensitive text match. Ambiguity is an error that lists the
        candidates with their handles, never a silent guess.
        """
        text = str(token or "").strip()
        if not text:
            raise ValueError("missing goal id")
        records = await self.list(scope="operator", limit=self.OPERATOR_HANDLE_LIMIT)
        if not records:
            raise ValueError("no operator goals")
        numbered = text.lstrip("#")
        if numbered.isdigit():
            index = int(numbered)
            if 1 <= index <= len(records):
                return records[index - 1]
            raise ValueError(
                f"goal #{index} is not in the latest list ({len(records)} goals)"
            )
        for record in records:
            if record.id == text:
                return record
        prefix = [record for record in records if record.id.startswith(text)]
        if len(prefix) == 1:
            return prefix[0]
        matches = [
            record for record in records if text.lower() in str(record.text).lower()
        ]
        if len(matches) == 1:
            return matches[0]
        candidates = prefix or matches
        if candidates:
            listing = "; ".join(
                f"#{index} {record.id[:12]} {record.text[:40]}"
                for index, record in enumerate(records, start=1)
                if record in candidates
            )
            raise ValueError(f"ambiguous goal {text!r}: {listing}")
        raise ValueError(f"unknown goal: {text}")

    async def pause_goal(
        self, goal_id: str, reason: str = "paused by operator"
    ) -> GoalRecord:
        updated = await self._transition_goal(
            goal_id, GoalStatus.PAUSED,
            allowed=frozenset({GoalStatus.ACTIVE}), reason=reason,
        )
        await self._emit(
            "goal.paused", goal_id=updated.id,
            conversation_id=updated.conversation_id, reason=updated.last_reason,
            cause="operator",
        )
        return updated

    async def resume_goal(self, goal_id: str) -> GoalRecord:
        updated = await self._transition_goal(
            goal_id, GoalStatus.ACTIVE,
            allowed=frozenset({GoalStatus.PAUSED}), reason="resumed by operator",
        )
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=GoalStatus.ACTIVE.value, reason=updated.last_reason,
        )
        return updated

    async def complete_goal(
        self, goal_id: str, reason: str = "completed by operator",
        *, confidence: float | None = None,
    ) -> GoalRecord:
        updated = await self._transition_goal(
            goal_id, GoalStatus.COMPLETED,
            allowed=frozenset({GoalStatus.ACTIVE, GoalStatus.PAUSED}),
            reason=reason, confidence=confidence,
        )
        await self._emit(
            "goal.completed", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            reason=updated.last_reason, confidence=updated.last_confidence,
            continuations=updated.continuation_count, tokens_used=updated.tokens_used,
        )
        return updated

    async def update_goal(
        self,
        goal_id: str,
        *,
        text: str | None = None,
        criteria: Sequence[Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GoalRecord:
        """Edit objective, plan steps or metadata of one non-terminal goal."""
        goal = await self._goal(goal_id)
        if goal.status.terminal:
            raise ValueError(f"goal is {goal.status.value}")
        changes: dict[str, Any] = {}
        if text is not None:
            objective = str(text or "").strip()
            if not objective:
                raise ValueError("goal text is required")
            changes["text"] = objective[:MAX_GOAL_CHARS]
        if criteria is not None:
            changes["criteria"] = self._clean_criteria(criteria)
        if metadata is not None:
            changes["metadata"] = {
                **dict(goal.metadata), **self._clean_metadata(metadata)
            }
        if not changes:
            return goal
        updated = await self.store.update(goal.id, **changes)
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"goal {goal.id} disappeared during update")
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=updated.status.value, reason="goal edited",
            criteria=list(updated.criteria),
        )
        return updated

    async def set_text(self, conversation_id: str, text: str) -> GoalRecord:
        """Rewrite the objective in place, keeping the goal id and its budgets."""
        goal = await self._live(conversation_id)
        objective = str(text or "").strip()
        if not objective:
            raise ValueError("goal text is required")
        updated = await self.store.update(goal.id, text=objective[:MAX_GOAL_CHARS])
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"goal {goal.id} disappeared during text update")
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=updated.status.value, text=updated.text, reason="goal text updated",
        )
        return updated

    # ----------------------------------------------------------------- criteria
    async def add_criteria(
        self, conversation_id: str, criteria: Sequence[Any]
    ) -> GoalRecord:
        goal = await self._live(conversation_id)
        merged = self._clean_criteria([*goal.criteria, *list(criteria or [])])
        if merged == goal.criteria:
            return goal
        updated = await self.store.update(goal.id, criteria=merged)
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"goal {goal.id} disappeared during criteria update")
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=updated.status.value, criteria=list(updated.criteria),
            reason="criteria added",
        )
        return updated

    async def remove_criteria(self, conversation_id: str, index: int) -> GoalRecord:
        """Remove one 1-based criterion, matching how /subgoal numbers them."""
        goal = await self._live(conversation_id)
        position = int(index)
        if not 1 <= position <= len(goal.criteria):
            raise ValueError(
                f"subgoal {position} does not exist (goal has {len(goal.criteria)})"
            )
        remaining = [item for offset, item in enumerate(goal.criteria, start=1) if offset != position]
        updated = await self.store.update(goal.id, criteria=remaining)
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"goal {goal.id} disappeared during criteria update")
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=updated.status.value, criteria=list(updated.criteria),
            reason="criterion removed",
        )
        return updated

    async def clear_criteria(self, conversation_id: str) -> GoalRecord:
        goal = await self._live(conversation_id)
        if not goal.criteria:
            return goal
        updated = await self.store.update(goal.id, criteria=[])
        if updated is None:  # pragma: no cover
            raise RuntimeError(f"goal {goal.id} disappeared during criteria update")
        await self._emit(
            "goal.updated", goal_id=updated.id,
            conversation_id=updated.conversation_id,
            status=updated.status.value, criteria=[],
            reason="criteria cleared",
        )
        return updated

    # -------------------------------------------------------------------- judge
    def continuation_prompt(self, goal: GoalRecord) -> str:
        """The ordinary user turn that continues a goal after a negative verdict."""
        criteria = "\n".join(f"- {item}" for item in goal.criteria) or "- (none recorded)"
        return (
            f"Continue toward the standing goal: {goal.text}\n\n"
            f"Acceptance criteria:\n{criteria}\n\n"
            f"Previous judge note: {goal.last_reason or 'no reason recorded'}\n\n"
            "Take the next concrete step now. This is an ordinary turn in the "
            "conversation, with the same tools as any other turn (web search, "
            "browser, shell, files): if the next step needs fresh information, "
            "fetch it instead of assuming it is unavailable. Do not restate the "
            "goal: do the work, verify it, and report what changed. A separate "
            "judge decides whether the goal is achieved."
        )

    async def _transcript(self, conversation_id: str) -> str:
        rows = await self.store.recent_messages(conversation_id)
        return "\n".join(
            f"{row['role']}: {row['content'][:2000]}" for row in rows
        )

    async def _record_judgement(
        self, goal: GoalRecord, decision: GoalDecision, charged: int,
        *, outcome: str | None = None,
    ) -> None:
        """Persist one judge decision as an audit row and an event."""
        outcome = outcome or (
            "completed" if decision.done
            else "failed" if decision.judge_failed else "continued"
        )
        metadata = {
            "goal_id": goal.id,
            "conversation_id": goal.conversation_id,
            "done": decision.done,
            "confidence": round(float(decision.confidence), 3),
            "judge_failed": decision.judge_failed,
            "continuation": goal.continuation_count,
            "tokens_used": charged,
        }
        try:
            await db.execute(
                "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,"
                "metadata,correlation_id) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    utcnow(), "goal:judge", "goal.judge", f"goal:{goal.id}", "low",
                    outcome, str(decision.reason)[:500],
                    json.dumps(metadata, default=str),
                    goal.conversation_id,
                ),
            )
        except Exception:  # noqa: BLE001 - the event below is the fallback record
            _LOG.exception("goal judge audit could not be persisted",
                           extra={"goal_id": goal.id})
        await self._emit(
            "goal.judged", goal_id=goal.id,
            conversation_id=goal.conversation_id, done=decision.done,
            confidence=decision.confidence, reason=str(decision.reason)[:500],
            judge_failed=decision.judge_failed,
            continuation=goal.continuation_count, tokens_used=charged,
        )

    async def _exhaust(self, goal: GoalRecord, *, reason: str, limit: str) -> None:
        await self._emit(
            "goal.exhausted", goal_id=goal.id,
            conversation_id=goal.conversation_id, reason=reason, limit=limit,
            continuations=goal.continuation_count,
            max_continuations=goal.max_continuations,
            tokens_used=goal.tokens_used, token_budget=goal.token_budget,
        )

    async def after_turn(
        self,
        conversation_id: str,
        *,
        transcript: str = "",
        tokens_used: int = 0,
    ) -> GoalDecision | None:
        """Judge the conversation's active goal after one qualifying turn.

        Returns ``None`` when nothing ran; otherwise a decision describing
        whether the goal completed, was paused, or continued. Fail-closed by
        construction: only a strictly parsed, sufficiently confident positive
        verdict can complete a goal.
        """
        config = self._config()
        if not config.enabled:
            return None
        conversation = str(conversation_id or "").strip()
        if not conversation:
            return None
        async with self._judge_lock:
            goal = await self.store.current(conversation)
            if goal is None or goal.status is not GoalStatus.ACTIVE:
                return None
            spent = max(0, int(tokens_used or 0))
            charged = goal.tokens_used + spent
            if charged >= goal.token_budget:
                paused = await self.store.update(
                    goal.id, status=GoalStatus.PAUSED, tokens_used=charged,
                    last_reason="token budget exhausted before judging",
                )
                if paused is not None:
                    await self._exhaust(
                        paused, reason="token budget exhausted",
                        limit="token_budget",
                    )
                return GoalDecision(
                    goal_id=goal.id, reason="token budget exhausted",
                    exhausted=True, tokens=spent,
                    continuation=goal.continuation_count,
                )
            text = str(transcript or "").strip() or await self._transcript(conversation)
            decision = await self.judge.judge(goal, text)
            charged += max(0, int(decision.tokens or 0))
            await self._record_judgement(goal, decision, charged)

            if decision.done:
                updated = await self.store.update(
                    goal.id, status=GoalStatus.COMPLETED, tokens_used=charged,
                    last_reason=decision.reason[:500],
                    last_confidence=decision.confidence,
                    completed_at=utcnow(),
                )
                await self._emit(
                    "goal.completed", goal_id=goal.id,
                    conversation_id=conversation, reason=decision.reason[:500],
                    confidence=decision.confidence,
                    continuations=goal.continuation_count, tokens_used=charged,
                )
                decision.continuation = goal.continuation_count
                return decision

            if decision.judge_failed:
                # A broken judge is not a negative verdict: stop spending and
                # let the operator resume once the model is healthy again.
                await self.store.update(
                    goal.id, status=GoalStatus.PAUSED, tokens_used=charged,
                    last_reason=decision.reason[:500], last_confidence=0.0,
                )
                await self._emit(
                    "goal.paused", goal_id=goal.id,
                    conversation_id=conversation, reason=decision.reason[:500],
                    cause="judge_failed",
                )
                decision.continuation = goal.continuation_count
                return decision

            if charged >= goal.token_budget:
                updated = await self.store.update(
                    goal.id, status=GoalStatus.PAUSED, tokens_used=charged,
                    last_reason="token budget exhausted",
                )
                if updated is not None:
                    await self._exhaust(
                        updated, reason="token budget exhausted",
                        limit="token_budget",
                    )
                decision.exhausted = True
                return decision

            if goal.continuation_count >= goal.max_continuations:
                updated = await self.store.update(
                    goal.id, status=GoalStatus.PAUSED, tokens_used=charged,
                    last_reason=decision.reason[:500],
                    last_confidence=decision.confidence,
                )
                if updated is not None:
                    await self._exhaust(
                        updated, reason="continuation cap reached",
                        limit="max_continuations",
                    )
                decision.exhausted = True
                return decision

            count = goal.continuation_count + 1
            updated = await self.store.update(
                goal.id, continuation_count=count, tokens_used=charged,
                last_reason=decision.reason[:500],
                last_confidence=decision.confidence,
            )
            if updated is None:  # pragma: no cover - row cannot vanish mid-call
                raise RuntimeError(f"goal {goal.id} disappeared during continuation")
            await self._emit(
                "goal.updated", goal_id=goal.id,
                conversation_id=conversation, status=GoalStatus.ACTIVE.value,
                continuation=count, max_continuations=updated.max_continuations,
                reason=decision.reason[:500],
            )
            decision.continued = True
            decision.continuation = count
            if self._enqueue is not None:
                try:
                    await self._enqueue(updated, self.continuation_prompt(updated))
                except Exception:  # noqa: BLE001 - never leave a half-enqueued loop
                    _LOG.exception("goal continuation could not be enqueued",
                                   extra={"goal_id": goal.id})
                    await self.store.update(
                        goal.id, status=GoalStatus.PAUSED,
                        last_reason="continuation could not be enqueued",
                    )
                    await self._emit(
                        "goal.paused", goal_id=goal.id,
                        conversation_id=conversation,
                        reason="continuation could not be enqueued",
                        cause="enqueue_failed",
                    )
                    decision.continued = False
                    decision.exhausted = True
            return decision

    async def judge_goal(
        self, goal_id: str, *, transcript: str = ""
    ) -> GoalDecision:
        """One explicit judge pass: record progress, never continue a turn.

        This is the operator-goal continuation story. The verdict is persisted
        (reason, confidence, token charge) and a confident ``done`` completes
        the goal, but ``continuation_count`` is untouched and no continuation
        is enqueued - even for a conversation goal. When the goal links a
        conversation and no transcript is supplied, that chat's recent
        messages are used as context.
        """
        config = self._config()
        if not config.enabled:
            raise ValueError("goal judging is disabled")
        async with self._judge_lock:
            goal = await self._goal(goal_id)
            if goal.status.terminal:
                raise ValueError(f"goal is {goal.status.value}")
            if goal.tokens_used >= goal.token_budget:
                paused = await self.store.update(
                    goal.id, status=GoalStatus.PAUSED,
                    last_reason="token budget exhausted before judging",
                )
                if paused is not None:
                    await self._exhaust(
                        paused, reason="token budget exhausted", limit="token_budget"
                    )
                return GoalDecision(
                    goal_id=goal.id, reason="token budget exhausted",
                    exhausted=True, continuation=goal.continuation_count,
                )
            text = str(transcript or "").strip()
            if not text and goal.conversation_id:
                text = await self._transcript(goal.conversation_id)
            decision = await self.judge.judge(goal, text)
            charged = goal.tokens_used + max(0, int(decision.tokens or 0))
            await self._record_judgement(
                goal, decision, charged,
                outcome=(
                    "completed" if decision.done
                    else "failed" if decision.judge_failed else "progress"
                ),
            )

            if decision.done:
                await self.store.update(
                    goal.id, status=GoalStatus.COMPLETED, tokens_used=charged,
                    last_reason=decision.reason[:500],
                    last_confidence=decision.confidence,
                    completed_at=utcnow(),
                )
                await self._emit(
                    "goal.completed", goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    reason=decision.reason[:500],
                    confidence=decision.confidence,
                    continuations=goal.continuation_count, tokens_used=charged,
                )
            elif decision.judge_failed:
                # Same fail-closed policy as the loop: a broken judge pauses
                # instead of being read as a negative verdict.
                await self.store.update(
                    goal.id, status=GoalStatus.PAUSED, tokens_used=charged,
                    last_reason=decision.reason[:500], last_confidence=0.0,
                )
                await self._emit(
                    "goal.paused", goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    reason=decision.reason[:500], cause="judge_failed",
                )
            else:
                await self.store.update(
                    goal.id, tokens_used=charged,
                    last_reason=decision.reason[:500],
                    last_confidence=decision.confidence,
                )
                await self._emit(
                    "goal.updated", goal_id=goal.id,
                    conversation_id=goal.conversation_id,
                    status=goal.status.value, reason=decision.reason[:500],
                    progress_recorded=True,
                )
            decision.continuation = goal.continuation_count
            return decision


__all__ = ["GoalService", "ContinuationEnqueuer", "MAX_CRITERIA"]
