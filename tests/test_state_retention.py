"""Durable-state retention: prune delivered records, keep pending/recent rows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from leo import db
from leo.config import Settings
from leo.core import LeoApp
from leo.events import EventBus


def _iso(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    from leo.events_outbox import EventOutbox

    await EventOutbox().ensure_schema()
    settings = Settings()
    settings.storage.event_days = 30
    settings.storage.delivery_days = 14
    settings.storage.task_days = 30
    settings.storage.task_payload_chars = 1000
    settings.storage.tool_content_days = 7
    settings.storage.tool_content_chars = 1000
    app = LeoApp.__new__(LeoApp)
    app.settings = settings
    app.events = EventBus(persist=False)
    return app


async def _seed() -> None:
    await db.execute(
        "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,?,?,?)",
        ("conv-1", "test", _iso(1), _iso(1)),
    )
    # Events: old delivered, old still-pending, new.
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-old-done", "test", "t", "{}", _iso(40)),
    )
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-old-pending", "test", "t", "{}", _iso(40)),
    )
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-new", "test", "t", "{}", _iso(1)),
    )
    for event_id, status, created in (
        ("ev-old-done", "delivered", _iso(40)),
        ("ev-old-pending", "pending", _iso(40)),
        ("ev-new", "delivered", _iso(1)),
    ):
        await db.execute(
            "INSERT INTO event_deliveries(subscription,event_id,topic,payload,status,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("sub", event_id, "test", "{}", status, created, created),
        )
    await db.execute(
        "INSERT INTO event_outbox(id,topic,source,payload,created_at,status,attempts,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("ob-old", "test", "t", "{}", _iso(40), "processed", 1, _iso(40)),
    )
    await db.execute(
        "INSERT INTO event_outbox(id,topic,source,payload,created_at,status,attempts,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("ob-pending", "test", "t", "{}", _iso(40), "pending", 0, _iso(40)),
    )
    # Tasks: old terminal (compact), new terminal (keep), old running (keep).
    for task_id, status, updated in (
        ("task-old", "completed", _iso(60)),
        ("task-new", "completed", _iso(1)),
        ("task-running", "running", _iso(60)),
    ):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,plan,history,checkpoints,result,evidence,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, "objective", status, '["plan"]', "[" + "x" * 3000 + "]",
                "[]", "y" * 3000, "[]", updated, updated,
            ),
        )
    # Messages: old tool output capped; old user and new tool untouched.
    for role, content, created in (
        ("tool", "z" * 3000, _iso(20)),
        ("user", "u" * 3000, _iso(20)),
        ("tool", "n" * 3000, _iso(1)),
    ):
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,created_at) VALUES(?,?,?,?)",
            ("conv-1", role, content, created),
        )


async def test_retention_prunes_delivered_and_compacts_old_payloads(env):
    await _seed()
    counts = await env.state_retention()

    assert counts["deliveries"] == 1
    assert counts["outbox"] == 1
    assert counts["events"] == 1
    assert counts["tasks"] == 1
    assert counts["messages"] == 1

    event_ids = {row["id"] for row in await db.fetchall("SELECT id FROM events")}
    assert event_ids == {"ev-old-pending", "ev-new"}
    delivery_ids = {
        row["event_id"] for row in await db.fetchall("SELECT event_id FROM event_deliveries")
    }
    assert delivery_ids == {"ev-old-pending", "ev-new"}
    outbox_ids = {row["id"] for row in await db.fetchall("SELECT id FROM event_outbox")}
    assert outbox_ids == {"ob-pending"}

    old = await db.fetchone("SELECT history, result FROM tasks WHERE id='task-old'")
    assert old["history"] == "[]"
    assert len(old["result"]) <= 1000
    new = await db.fetchone("SELECT history FROM tasks WHERE id='task-new'")
    assert new["history"] != "[]"
    running = await db.fetchone("SELECT history FROM tasks WHERE id='task-running'")
    assert running["history"] != "[]"

    tool_old = await db.fetchone(
        "SELECT length(content) n FROM messages WHERE role='tool' ORDER BY id LIMIT 1"
    )
    user_old = await db.fetchone(
        "SELECT length(content) n FROM messages WHERE role='user'"
    )
    tool_new = await db.fetchone(
        "SELECT length(content) n FROM messages WHERE role='tool' ORDER BY id DESC LIMIT 1"
    )
    assert tool_old["n"] <= 1000
    assert user_old["n"] == 3000
    assert tool_new["n"] == 3000


async def test_retention_bounds_context_breakdowns(env):
    from leo.models.breakdown import ContextBreakdown, ContextBreakdownStore

    env.settings.storage.context_breakdown_rows = 100
    store = ContextBreakdownStore()
    for index in range(120):
        await store.record(
            ContextBreakdown(parts_chars={"history": 4}), conversation_id="conv-1"
        )
    counts = await env.state_retention()
    assert counts["context_breakdowns"] == 20
    remaining = await db.fetchall("SELECT id FROM context_breakdowns ORDER BY id")
    assert len(remaining) == 100
    # The newest rows survive, so recent turns stay queryable.
    assert remaining[-1]["id"] == 120
    # Idempotent: a second pass has nothing left to delete.
    assert (await env.state_retention())["context_breakdowns"] == 0


async def test_retention_is_idempotent(env):
    # Re-running on already-pruned state is a no-op, not an error.
    await _seed()
    first = await env.state_retention()
    second = await env.state_retention()
    assert all(second[key] == 0 for key in ("deliveries", "outbox", "events", "tasks", "messages"))
    assert first["events"] >= second["events"]
