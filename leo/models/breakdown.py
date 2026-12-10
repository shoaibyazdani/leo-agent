"""Per-turn input-token breakdown by prompt part.

Every number here is an ESTIMATE: ``characters / 4`` rounded up, the same
approximation used by :func:`leo.models.provider.estimate_tokens`. It is never
a provider tokenizer count. Provider-reported usage stays authoritative and is
recorded separately in ``model_usage``.

The breakdown is computed once per turn from the parts the turn already
assembled (system prompt, tool specs, memory block, skills index, history and
the user message), so measuring costs one pass over strings that are already in
memory. The parts are disjoint and sum to ``total`` by construction.

Persistence is a sibling table, ``context_breakdowns``, keyed to the
conversation and turn. Rows are estimates, so the table carries the same
retention discipline as the rest of the append-only state: callers bound what
they insert and :meth:`ContextBreakdownStore.prune` trims old rows.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .. import db
from ..contracts import ChatMessage, utcnow
from .provider import CHARS_PER_TOKEN, estimate_tokens

#: The disjoint parts, in display order. A part is always present in an output
#: mapping (zero when empty) so a share is never misread as a missing part.
PARTS: tuple[str, ...] = (
    "system_prompt",
    "tool_specs",
    "memory",
    "skills_index",
    "history",
    "user_message",
)

#: Explicit label attached to every estimate this module produces.
TOKEN_METHOD = "characters/4 estimate (not a provider tokenizer count)"

#: Outcomes that represent a finished, usable turn. Anything else (failed,
#: cancelled, incomplete, error) is stored for auditing but excluded from
#: aggregation so its atypical input shape does not pollute p95.
_COUNTED_OUTCOMES = frozenset({"ok", "completed"})


def _chars(text: str) -> int:
    return len(text or "")


def _tokens(chars: int) -> int:
    return math.ceil(max(0, chars) / CHARS_PER_TOKEN)


def _spec_chars(tools: Sequence[Mapping[str, Any]] | None) -> int:
    """Serialized size of the advertised tool specs, one canonical form.

    Matches :func:`leo.task_scope.estimate_tool_spec_tokens` exactly (same
    separators, sorted keys, no ASCII escaping) so the two never disagree about
    the tool-spec part.
    """
    if not tools:
        return 0
    return len(json.dumps(list(tools), ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _message_chars(messages: Iterable[ChatMessage]) -> int:
    return sum(_chars(message.content) for message in messages)


def _p95(values: Sequence[int]) -> int:
    """Nearest-rank 95th percentile: a real observed value, never interpolated."""
    if not values:
        return 0
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, math.ceil(0.95 * len(ordered)) - 1))
    return ordered[rank]


@dataclass(frozen=True)
class ContextBreakdown:
    """One turn's estimated input tokens, split into disjoint parts."""

    parts_chars: dict[str, int]
    total_chars: int = 0

    def __post_init__(self) -> None:
        # Normalize to every known part, and never trust a caller's total:
        # it is always the sum of the parts.
        normalized = {part: max(0, int(self.parts_chars.get(part, 0))) for part in PARTS}
        for extra, value in self.parts_chars.items():
            if extra not in normalized:
                normalized[str(extra)] = max(0, int(value))
        object.__setattr__(self, "parts_chars", normalized)
        object.__setattr__(self, "total_chars", sum(normalized.values()))

    @property
    def parts(self) -> dict[str, int]:
        """Estimated tokens per part (characters/4, rounded up per part)."""
        return {part: _tokens(chars) for part, chars in self.parts_chars.items()}

    @property
    def total(self) -> int:
        # Sum of the per-part estimates, not ceil(chars/4) of the whole: each
        # part is rounded up on its own, so the summed parts can exceed
        # ceil(total_chars/4) by at most one per part. The parts are what is
        # reported, so their sum is the one honest total.
        return sum(self.parts.values())

    def payload(self) -> dict[str, Any]:
        """JSON-safe view for tool output, events and stored metadata."""
        parts = self.parts
        total = self.total
        return {
            "estimated": True,
            "method": TOKEN_METHOD,
            "chars_per_token": CHARS_PER_TOKEN,
            "parts": parts,
            "parts_chars": dict(self.parts_chars),
            "total": total,
            "total_chars": self.total_chars,
            "shares": {
                part: round(tokens / total, 4) if total else 0.0
                for part, tokens in parts.items()
            },
        }


def breakdown(
    *,
    system_prompt: str = "",
    tools: Sequence[Mapping[str, Any]] | None = None,
    memory: str = "",
    skills_index: str = "",
    history: Sequence[ChatMessage] | Iterable[ChatMessage] = (),
    user_message: str = "",
) -> ContextBreakdown:
    """Estimate the input tokens of one turn, by part.

    ``memory`` and ``skills_index`` are passed as the text actually injected:
    the memory block is the ``name="memory"`` message the optimizer prepends,
    and the skills index is the block the system prompt includes. Callers that
    only have the assembled system prompt can subtract those two texts from it
    first (see :func:`breakdown_from_turn`), so no part is double counted.
    """
    return ContextBreakdown(
        parts_chars={
            "system_prompt": _chars(system_prompt),
            "tool_specs": _spec_chars(tools),
            "memory": _chars(memory),
            "skills_index": _chars(skills_index),
            "history": _message_chars(history),
            "user_message": _chars(user_message),
        }
    )


def breakdown_from_turn(
    *,
    system_prompt: str,
    tools: Sequence[Mapping[str, Any]] | None,
    messages: Sequence[ChatMessage],
    user_message: ChatMessage | None = None,
) -> ContextBreakdown:
    """Break down an assembled request without re-reading any source.

    ``messages`` is the final list sent to the provider (after compaction and
    optimization). The skills index and memory block are identified inside it
    by their shape: memory is the optimizer's ``name="memory"`` system message,
    and the skills index is the registry's ``SKILLS (learned procedures)`` block
    inside the system prompt. Each is attributed once and subtracted from the
    part that carried it, so the parts stay disjoint.
    """
    memory_text = ""
    history: list[ChatMessage] = []
    user_text = ""
    seen_user = False
    # The optimizer and compaction deep-copy messages, so identity is not a
    # reliable match. Content equality is the fallback: the turn's ask keeps
    # its exact text, while compaction summaries and tool results do not.
    ask_content = user_message.content if user_message is not None else None
    # The app inserts the same system text as a message; match it by content
    # because the optimizer may have deep-copied it.
    system_message = next(
        (
            message
            for message in messages
            if message.role == "system" and message.content == system_prompt
        ),
        None,
    )
    for message in messages:
        if message.role == "system" and message.name == "memory":
            memory_text += message.content + "\n"
        elif message.role == "system":
            # The turn's system prompt is already passed as ``system_prompt``
            # (and the app repeats it in ``messages``); counting it again in
            # history would double it. Compaction summaries are also
            # role="system"; they are not the prompt, so they stay in history.
            if message is not system_message:
                history.append(message)
        elif not seen_user and message.role == "user" and (
            user_message is None
            or message is user_message
            or (ask_content is not None and message.content == ask_content)
        ):
            # The turn's own ask is the first matching user message; tool
            # results and later rounds append more user-role rows (history).
            user_text = message.content
            seen_user = True
        else:
            history.append(message)

    skills_index = ""
    marker = "SKILLS (learned procedures):"
    start = system_prompt.find(marker)
    if start >= 0:
        end = system_prompt.find("\n\n", start)
        skills_index = system_prompt[start:] if end < 0 else system_prompt[start:end]
    system_only = system_prompt.replace(skills_index, "", 1) if skills_index else system_prompt
    return breakdown(
        system_prompt=system_only,
        tools=tools,
        memory=memory_text,
        skills_index=skills_index,
        history=history,
        user_message=user_text,
    )


@dataclass(frozen=True)
class ContextBreakdownTurn:
    """A recorded turn breakdown: the value plus the row id to finalize."""

    value: ContextBreakdown
    row_id: int = 0

    def payload(self) -> dict[str, Any]:
        return self.value.payload()


# --------------------------------------------------------------------------- persistence


@dataclass(frozen=True)
class BreakdownRow:
    id: int
    ts: str
    conversation_id: str | None
    turn_id: str | None
    outcome: str
    total_tokens: int
    parts: dict[str, int]
    chars: dict[str, int]
    metadata: dict[str, Any]

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "BreakdownRow":
        def _json(value: Any) -> dict[str, Any]:
            try:
                parsed = json.loads(value or "{}")
            except (TypeError, ValueError):
                return {}
            return parsed if isinstance(parsed, dict) else {}

        return cls(
            id=int(row["id"]),
            ts=str(row["ts"] or ""),
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            outcome=str(row["outcome"] or "ok"),
            total_tokens=int(row["total_tokens"] or 0),
            parts=_json(row["parts"]),
            chars=_json(row["parts_chars"]),
            metadata=_json(row["metadata"]),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "timestamp": self.ts,
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "outcome": self.outcome,
            "total_tokens": self.total_tokens,
            "parts": dict(self.parts),
            "chars": dict(self.chars),
            "metadata": dict(self.metadata),
            "estimated": True,
            "method": TOKEN_METHOD,
        }


class ContextBreakdownStore:
    """Insert, read, aggregate and prune per-turn breakdown rows."""

    def __init__(self, path: Any = None) -> None:
        self._path = path

    async def record(
        self,
        value: ContextBreakdown,
        *,
        conversation_id: str | None = None,
        turn_id: str | None = None,
        outcome: str = "ok",
        metadata: Mapping[str, Any] | None = None,
    ) -> int:
        """Persist one breakdown; returns the new row id.

        ``outcome`` is ``ok`` for a completed turn, or the terminal status
        (``failed``/``cancelled``/``incomplete``) otherwise. Unsuccessful
        turns are stored for auditing but excluded from p95 aggregation.
        """
        payload = value.payload()
        cursor = await db.execute(
            "INSERT INTO context_breakdowns(ts,conversation_id,turn_id,outcome,"
            "total_tokens,parts,parts_chars,metadata) VALUES(?,?,?,?,?,?,?,?)",
            (
                utcnow(),
                conversation_id,
                turn_id,
                str(outcome or "ok"),
                payload["total"],
                json.dumps(payload["parts"], sort_keys=True),
                json.dumps(payload["parts_chars"], sort_keys=True),
                json.dumps({"method": TOKEN_METHOD, "estimated": True, **dict(metadata or {})}),
            ),
        )
        return int(getattr(cursor, "lastrowid", 0) or 0)

    async def update_outcome(self, row_id: int, outcome: str) -> None:
        """Set the terminal outcome of a row recorded at turn start.

        The row is written before the model runs so a crash still leaves a
        trace; the outcome is corrected to the real terminal status afterwards
        so failed turns can be excluded from aggregation.
        """
        if not row_id:
            return
        await db.execute(
            "UPDATE context_breakdowns SET outcome=? WHERE id=?",
            (str(outcome or "ok"), int(row_id)),
        )

    @staticmethod
    def _where(
        conversation_id: str | None, since: str | None
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append("conversation_id=?")
            params.append(conversation_id)
        if since:
            clauses.append("ts>=?")
            params.append(since)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), tuple(params)

    async def rows(
        self,
        *,
        conversation_id: str | None = None,
        since: str | None = None,
        limit: int = 100,
    ) -> list[BreakdownRow]:
        where, params = self._where(conversation_id, since)
        found = await db.fetchall(
            f"SELECT * FROM context_breakdowns{where} ORDER BY id DESC LIMIT ?",
            params + (max(1, int(limit)),),
        )
        return [BreakdownRow.from_row(row) for row in found]

    async def aggregate(
        self,
        *,
        conversation_id: str | None = None,
        since: str | None = None,
        include_failed: bool = False,
    ) -> dict[str, Any]:
        """Mean and p95 per part over the selected rows.

        Failed, cancelled and incomplete turns are excluded by default: their
        input shape is not representative of a normal turn and would pollute
        p95. Pass ``include_failed=True`` to aggregate every stored row.
        ``p95`` uses nearest-rank on the ascending values, so a small sample
        reports a real observed value rather than an interpolated one.
        """
        where, params = self._where(conversation_id, since)
        found = await db.fetchall(
            f"SELECT outcome, parts FROM context_breakdowns{where} ORDER BY id", params
        )
        parsed: list[dict[str, int]] = []
        skipped = 0
        for row in found:
            outcome = str(row["outcome"] or "ok").strip().lower()
            # A turn counts when it finished with a usable answer; failed,
            # cancelled, incomplete and errored turns are excluded.
            if not include_failed and outcome not in _COUNTED_OUTCOMES:
                skipped += 1
                continue
            try:
                value = json.loads(row["parts"] or "{}")
            except (TypeError, ValueError):
                value = {}
            if isinstance(value, dict):
                parsed.append({str(k): int(v or 0) for k, v in value.items()})
        keys = list(PARTS) + sorted(
            {key for item in parsed for key in item if key not in PARTS}
        )
        summary: dict[str, Any] = {
            "calls": len(parsed),
            "excluded_failed": skipped,
            "method": TOKEN_METHOD,
            "estimated": True,
            "parts": {},
        }
        for key in keys:
            values = [item.get(key, 0) for item in parsed]
            if not values:
                summary["parts"][key] = {"mean": 0.0, "p95": 0, "max": 0}
                continue
            summary["parts"][key] = {
                "mean": round(sum(values) / len(values), 2),
                "p95": _p95(values),
                "max": max(values),
            }
        totals = [sum(item.values()) for item in parsed]
        summary["total"] = {
            "mean": round(sum(totals) / len(totals), 2) if totals else 0.0,
            "p95": _p95(totals),
            "max": max(totals) if totals else 0,
        }
        return summary

    async def prune(self, *, keep: int = 5000) -> int:
        """Keep the newest ``keep`` rows; returns how many were deleted.

        Called by ``LeoApp.state_retention`` (bounded by
        ``storage.context_breakdown_rows``) so this table cannot grow without
        limit.
        """
        cursor = await db.execute(
            "DELETE FROM context_breakdowns WHERE id NOT IN "
            "(SELECT id FROM context_breakdowns ORDER BY id DESC LIMIT ?)",
            (max(0, int(keep)),),
        )
        return int(getattr(cursor, "rowcount", 0) or 0)


__all__ = [
    "PARTS",
    "TOKEN_METHOD",
    "ContextBreakdown",
    "ContextBreakdownTurn",
    "BreakdownRow",
    "ContextBreakdownStore",
    "breakdown",
    "breakdown_from_turn",
]
