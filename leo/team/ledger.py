"""SQLite persistence for engineering-team work items and their history.

The ledger is the team's source of truth. Agents are disposable; the item row
(and the agent ids attached to it) survives restarts, which is what makes a
follow-up review reach the fixer that already has the context. Every mutation
also appends an event, so the whole loop is auditable after the fact.
"""

from __future__ import annotations

import json
from typing import Any, Sequence

from .. import db
from ..contracts import new_id, utcnow
from .models import (
    ItemKind,
    ItemSource,
    ItemState,
    Priority,
    TeamEvent,
    TeamItem,
    TeamSignal,
)

_SELECT = (
    "SELECT id,source,external_key,kind,state,title,url,priority,fixer_agent_id,"
    "reviewer_agent_id,head_sha,reviewed_sha,round,payload,created_at,updated_at "
    "FROM team_items"
)

_UNSET: Any = object()

# Columns a transition may change; identity and creation time never move.
_UPDATABLE = frozenset(
    {
        "state",
        "title",
        "url",
        "priority",
        "fixer_agent_id",
        "reviewer_agent_id",
        "head_sha",
        "reviewed_sha",
        "round",
        "payload",
    }
)


def _loads(value: Any, fallback: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value or "")
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _item(row: Any) -> TeamItem:
    data = dict(row)
    return TeamItem(
        id=str(data["id"]),
        source=ItemSource(data["source"]),
        external_key=str(data["external_key"]),
        kind=ItemKind(data["kind"]),
        state=ItemState(data["state"]),
        title=str(data.get("title") or ""),
        url=str(data.get("url") or ""),
        priority=Priority(data.get("priority") or Priority.P2.value),
        fixer_agent_id=data.get("fixer_agent_id"),
        reviewer_agent_id=data.get("reviewer_agent_id"),
        head_sha=data.get("head_sha"),
        reviewed_sha=data.get("reviewed_sha"),
        round=int(data.get("round") or 0),
        payload=_loads(data.get("payload"), {}),
        created_at=str(data.get("created_at") or ""),
        updated_at=str(data.get("updated_at") or ""),
    )


def _event(row: Any) -> TeamEvent:
    data = dict(row)
    return TeamEvent(
        id=int(data["id"]),
        item_id=str(data["item_id"]),
        at=str(data["at"]),
        kind=str(data["kind"]),
        actor=str(data.get("actor") or ""),
        detail=str(data.get("detail") or ""),
        data=_loads(data.get("data"), {}),
    )


class TeamLedger:
    """Create, read and advance team work items; one row per external thing."""

    async def record_signal(self, signal: TeamSignal) -> tuple[TeamItem, bool]:
        """Upsert the item for a signal and append its history event.

        Returns ``(item, created)``. The signal event is deduplicated by
        ``signal.dedupe_key``: replaying the same observation inserts nothing.
        """
        now = utcnow()
        async with db.transaction() as conn:
            cursor = await conn.execute(
                f"{_SELECT} WHERE source=? AND external_key=?",
                (signal.source.value, signal.external_key),
            )
            row = await cursor.fetchone()
            created = row is None
            if created:
                item_id = new_id("team")
                await conn.execute(
                    "INSERT INTO team_items(id,source,external_key,kind,state,title,url,"
                    "priority,head_sha,payload,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item_id,
                        signal.source.value,
                        signal.external_key,
                        signal.kind.value,
                        ItemState.NEW.value,
                        signal.title,
                        signal.url,
                        signal.priority.value,
                        signal.head_sha,
                        _dumps(signal.payload),
                        now,
                        now,
                    ),
                )
            else:
                item = _item(row)
                item_id = item.id
                await conn.execute(
                    "UPDATE team_items SET title=?, url=?, priority=?, "
                    "head_sha=COALESCE(?, head_sha), payload=?, updated_at=? WHERE id=?",
                    (
                        signal.title or item.title,
                        signal.url or item.url,
                        signal.priority.value,
                        signal.head_sha,
                        _dumps({**item.payload, **signal.payload}),
                        now,
                        item_id,
                    ),
                )
            await conn.execute(
                "INSERT OR IGNORE INTO team_events(item_id,at,kind,actor,detail,data,dedupe_key) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    item_id,
                    now,
                    "signal",
                    signal.source.value,
                    f"{signal.kind.value} {signal.signal_id}",
                    _dumps({"signal_id": signal.signal_id, **signal.payload}),
                    signal.dedupe_key,
                ),
            )
            cursor = await conn.execute(f"{_SELECT} WHERE id=?", (item_id,))
            row = await cursor.fetchone()
        return _item(row), created

    async def get(self, item_id: str) -> TeamItem | None:
        row = await db.fetchone(f"{_SELECT} WHERE id=?", (item_id,))
        return _item(row) if row is not None else None

    async def find(self, source: ItemSource | str, external_key: str) -> TeamItem | None:
        value = source.value if isinstance(source, ItemSource) else str(source)
        row = await db.fetchone(
            f"{_SELECT} WHERE source=? AND external_key=?", (value, external_key)
        )
        return _item(row) if row is not None else None

    async def list_items(
        self,
        *,
        states: Sequence[ItemState] | None = None,
        limit: int = 50,
    ) -> list[TeamItem]:
        limit = max(1, min(int(limit), 500))
        if states:
            marks = ",".join("?" for _ in states)
            rows = await db.fetchall(
                f"{_SELECT} WHERE state IN ({marks}) ORDER BY updated_at DESC, id DESC LIMIT ?",
                (*[state.value for state in states], limit),
            )
        else:
            rows = await db.fetchall(
                f"{_SELECT} ORDER BY updated_at DESC, id DESC LIMIT ?", (limit,)
            )
        return [_item(row) for row in rows]

    async def transition(
        self,
        item_id: str,
        state: ItemState,
        *,
        actor: str = "",
        detail: str = "",
        event_kind: str = "state",
        dedupe_key: str | None = None,
        **fields: Any,
    ) -> TeamItem:
        """Move one item to ``state`` and optionally set columns atomically."""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"not updatable: {', '.join(sorted(unknown))}")
        now = utcnow()
        async with db.transaction() as conn:
            cursor = await conn.execute(f"{_SELECT} WHERE id=?", (item_id,))
            row = await cursor.fetchone()
            if row is None:
                raise KeyError(f"no team item {item_id}")
            updates: dict[str, Any] = {"state": state.value, "updated_at": now}
            for key, value in fields.items():
                if value is _UNSET:
                    continue
                updates[key] = _dumps(value) if key == "payload" else value
            assignments = ",".join(f"{key}=?" for key in updates)
            await conn.execute(
                f"UPDATE team_items SET {assignments} WHERE id=?",
                (*updates.values(), item_id),
            )
            await conn.execute(
                "INSERT OR IGNORE INTO team_events(item_id,at,kind,actor,detail,data,dedupe_key) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    item_id,
                    now,
                    event_kind,
                    actor,
                    detail,
                    _dumps({"state": state.value, **{k: v for k, v in fields.items() if v is not _UNSET}}),
                    dedupe_key,
                ),
            )
            cursor = await conn.execute(f"{_SELECT} WHERE id=?", (item_id,))
            row = await cursor.fetchone()
        return _item(row)

    async def assign_fixer(self, item_id: str, agent_id: str, *, actor: str = "router") -> TeamItem:
        """Attach a fixer and start a new round (the continuity record)."""
        item = await self.get(item_id)
        if item is None:
            raise KeyError(f"no team item {item_id}")
        return await self.transition(
            item_id,
            ItemState.FIXING,
            actor=actor,
            detail=f"fixer {agent_id} owns round {item.round + 1}",
            fixer_agent_id=agent_id,
            round=item.round + 1,
        )

    async def record_review(
        self,
        item_id: str,
        *,
        head_sha: str,
        verdict: str,
        reviewer_agent_id: str | None = None,
        notes: str = "",
    ) -> TeamItem:
        """Record a review of one exact head; a later head needs a new review."""
        state = (
            ItemState.CHANGES_REQUESTED
            if verdict == "changes_requested"
            else ItemState.VERIFYING
            if verdict == "approved"
            else ItemState.REVIEWING
        )
        return await self.transition(
            item_id,
            state,
            actor=reviewer_agent_id or "reviewer",
            detail=f"review {verdict} at {head_sha[:12]}: {notes[:300]}",
            event_kind="review",
            dedupe_key=f"review:{head_sha}:{verdict}",
            reviewed_sha=head_sha,
            reviewer_agent_id=reviewer_agent_id,
        )

    async def history(self, item_id: str, limit: int = 100) -> list[TeamEvent]:
        rows = await db.fetchall(
            "SELECT id,item_id,at,kind,actor,detail,data FROM team_events "
            "WHERE item_id=? ORDER BY id DESC LIMIT ?",
            (item_id, max(1, min(int(limit), 500))),
        )
        return [_event(row) for row in rows]


__all__ = ["TeamLedger"]
