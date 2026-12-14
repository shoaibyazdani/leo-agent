"""Per-table retention, safe space reclamation, storage health and event noise.

Every test uses a temporary SQLite database; nothing here touches the network
or the operator's real database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from leo import db, maintenance
from leo.config import Settings
from leo.events import EventBus
from leo.events_outbox import EventOutbox


def _iso(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


@pytest.fixture
async def settings(tmp_path: Any) -> Settings:
    db.set_db_path(tmp_path / "retention.db")
    await db.initialize()
    await EventOutbox().ensure_schema()
    cfg = Settings()
    cfg.storage.event_days = 30
    cfg.storage.delivery_days = 14
    cfg.storage.task_days = 30
    cfg.storage.task_retention_days = 365
    cfg.storage.agent_run_days = 90
    cfg.storage.message_days = 365
    cfg.storage.message_keep_recent = 2
    cfg.storage.tool_content_days = 7
    cfg.storage.usage_days = 30
    cfg.storage.vacuum_enabled = False
    return cfg


async def _event(event_id: str, created: str, topic: str = "test") -> None:
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        (event_id, topic, "t", "{}", created),
    )


async def _delivery(event_id: str, status: str, created: str) -> None:
    await db.execute(
        "INSERT INTO event_deliveries(subscription,event_id,topic,payload,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        ("sub", event_id, "test", "{}", status, created, created),
    )


async def _agent_run(run_id: str, status: str, started: str) -> None:
    await db.execute(
        "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at,finished_at) "
        "VALUES(?,?,?,?,?,?)",
        (run_id, "agent", None, status, started, None if status == "running" else started),
    )


async def _task(task_id: str, status: str, updated: str) -> None:
    await db.execute(
        "INSERT INTO tasks(id,objective,status,plan,history,checkpoints,result,evidence,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            task_id, "objective", status, '["plan"]', '["' + "x" * 3000 + '"]',
            "[]", "y" * 3000, "[]", updated, updated,
        ),
    )


async def _message(conversation: str, role: str, created: str, content: str = "x") -> None:
    await db.execute(
        "INSERT OR IGNORE INTO conversations(id,channel,created_at,updated_at) "
        "VALUES(?,?,?,?)",
        (conversation, "test", created, created),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        (conversation, role, content, "{}", created),
    )


async def test_retention_prunes_each_table_and_keeps_recent_rows(settings: Settings) -> None:
    # Events: old unreferenced goes; old pending stays; recent stays.
    await _event("ev-old", _iso(40))
    await _event("ev-pending", _iso(40))
    await _delivery("ev-pending", "pending", _iso(40))
    await _event("ev-recent", _iso(1))
    # Deliveries: terminal old goes; pending old and terminal recent stay.
    await _event("d-old-done", _iso(40))
    await _delivery("d-old-done", "delivered", _iso(40))
    await _event("d-new-done", _iso(1))
    await _delivery("d-new-done", "delivered", _iso(1))
    # Agent runs: finished old goes; running old and finished recent stay.
    await _agent_run("run-old", "completed", _iso(120))
    await _agent_run("run-live", "running", _iso(120))
    await _agent_run("run-new", "completed", _iso(1))
    # Tasks: old terminal row goes; a task still referenced by a run stays;
    # a live task stays; a recent terminal task stays.
    await _task("task-old", "completed", _iso(400))
    await _task("task-referenced", "completed", _iso(400))
    await db.execute(
        "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at,finished_at) "
        "VALUES(?,?,?,?,?,?)",
        ("run-recent", "agent", "task-referenced", "completed", _iso(1), _iso(1)),
    )
    await _task("task-live", "running", _iso(400))
    await _task("task-new", "completed", _iso(1))
    # Messages: the two newest rows of a conversation survive, older rows go.
    for role, created in (
        ("user", _iso(400)), ("tool", _iso(400)),
        ("user", _iso(1)), ("assistant", _iso(1)),
    ):
        await _message("conv-busy", role, created)
    # A short conversation keeps everything: fewer rows than the floor.
    await _message("conv-quiet", "user", _iso(400))
    # Usage: old counter rows go, recent stay.
    await db.execute(
        "INSERT INTO model_usage(ts,provider,model) VALUES(?,?,?)",
        (_iso(40), "p", "m"),
    )
    await db.execute(
        "INSERT INTO model_usage(ts,provider,model) VALUES(?,?,?)",
        (_iso(1), "p", "m"),
    )

    report = await maintenance.run_retention(settings)

    assert report.counts["events"] == 2  # ev-old and d-old-done
    assert report.counts["deliveries"] == 1
    assert report.counts["agent_runs"] == 1
    assert report.counts["tasks"] == 2  # task-old and task-referenced compacted
    assert report.counts["tasks_deleted"] == 1
    assert report.counts["messages_deleted"] == 2
    assert report.counts["usage"] == 1

    event_ids = {row["id"] for row in await db.fetchall("SELECT id FROM events")}
    assert event_ids == {"ev-pending", "ev-recent", "d-new-done"}
    delivery_ids = {
        row["event_id"] for row in await db.fetchall("SELECT event_id FROM event_deliveries")
    }
    assert delivery_ids == {"ev-pending", "d-new-done"}
    run_ids = {row["id"] for row in await db.fetchall("SELECT id FROM agent_runs")}
    assert run_ids == {"run-live", "run-new", "run-recent"}
    task_ids = {row["id"] for row in await db.fetchall("SELECT id FROM tasks")}
    assert task_ids == {"task-referenced", "task-live", "task-new"}
    busy = await db.fetchall(
        "SELECT role FROM messages WHERE conversation_id='conv-busy' ORDER BY id"
    )
    assert [row["role"] for row in busy] == ["user", "assistant"]
    quiet = await db.fetchall("SELECT id FROM messages WHERE conversation_id='conv-quiet'")
    assert len(quiet) == 1


async def test_prune_is_idempotent(settings: Settings) -> None:
    await _event("ev-old", _iso(40))
    await _agent_run("run-old", "completed", _iso(120))
    await _task("task-old", "completed", _iso(400))
    await _message("conv", "user", _iso(400))
    for _ in range(3):
        await _message("conv", "user", _iso(400))

    first = await maintenance.run_retention(settings)
    second = await maintenance.run_retention(settings)

    assert first.counts["events"] == 1
    assert first.counts["agent_runs"] == 1
    assert first.counts["tasks_deleted"] == 1
    assert first.counts["messages_deleted"] == 2  # newest two kept
    assert all(value == 0 for value in second.counts.values())


async def test_disk_guard_refuses_vacuum_safely(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Deleted rows create free pages that a VACUUM would normally return.
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-space", "test", "t", "x" * 200_000, _iso(1)),
    )
    await db.execute("DELETE FROM events")
    before = await db.fetchone("PRAGMA freelist_count")
    assert int(before[0]) > 0

    monkeypatch.setattr(
        maintenance.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1024)
    )
    report = await maintenance.reclaim_space(force=True)

    assert report.status == "refused"
    assert "refusing VACUUM" in report.message
    # Nothing was rewritten: the free pages are still there.
    after = await db.fetchone("PRAGMA freelist_count")
    assert int(after[0]) == int(before[0])


async def test_reclaim_checkpoints_the_wal(settings: Settings) -> None:
    # A few larger writes leave a non-empty WAL before the checkpoint.
    for index in range(40):
        await _event(f"ev-{index}", _iso(1), topic="test")
        await db.execute(
            "UPDATE events SET payload=? WHERE id=?",
            ("y" * 20_000, f"ev-{index}"),
        )
    wal = db.get_db_path().with_name(db.get_db_path().name + "-wal")
    assert wal.exists() and wal.stat().st_size > 0

    report = await maintenance.reclaim_space(force=True)

    assert report.checkpointed is True
    assert (not wal.exists()) or wal.stat().st_size == 0


async def test_reclaim_uses_incremental_vacuum_when_enabled(tmp_path: Any) -> None:
    import sqlite3

    path = tmp_path / "incremental.db"
    # auto_vacuum can only be chosen before the first table exists.
    conn = sqlite3.connect(path)
    conn.execute(f"PRAGMA auto_vacuum={maintenance.AUTO_VACUUM_INCREMENTAL}")
    conn.close()

    db.set_db_path(path)
    await db.initialize()
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-1", "test", "t", "x" * 100_000, _iso(1)),
    )
    await db.execute("DELETE FROM events")

    report = await maintenance.reclaim_space(force=True)

    assert report.auto_vacuum == maintenance.AUTO_VACUUM_INCREMENTAL
    assert report.status == "incremental"
    assert report.checkpointed is True


async def test_storage_stats_reports_size_and_largest_tables(settings: Settings) -> None:
    # A large row makes ``events`` the biggest table, independent of schema size.
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-size", "test", "t", "x" * 500_000, _iso(1)),
    )
    stats = await maintenance.storage_stats()

    assert stats["available"] is True
    assert stats["total_bytes"] > 0
    assert stats["page_size"] > 0
    assert stats["largest_tables"]
    assert any(item["name"] == "events" for item in stats["largest_tables"])


async def test_delivery_failure_events_are_aggregated(settings: Settings) -> None:
    bus = EventBus(persist=True)
    seen: list[str] = []

    async def handler(event: Any) -> None:
        seen.append(event.topic)

    async def durable_handler(event: Any) -> None:
        pass

    bus.subscribe("task.delivery_failed", handler)
    await bus.subscribe_durable("task-lifecycle", "task.*", durable_handler)
    for _ in range(5):
        await bus.emit(
            "task.delivery_failed",
            task_id="task-1",
            channel="telegram",
            target="chat-1",
            error="timeout",
        )
    # A different task is a different aggregation key.
    await bus.emit(
        "task.delivery_failed",
        task_id="task-2",
        channel="telegram",
        target="chat-1",
        error="timeout",
    )
    # Normal topics are never aggregated.
    for _ in range(3):
        await bus.emit("task.delivered", task_id="task-1", channel="telegram")

    rows = await db.fetchall(
        "SELECT topic, COUNT(*) AS n FROM events GROUP BY topic ORDER BY topic"
    )
    counts = {row["topic"]: int(row["n"]) for row in rows}
    assert counts["task.delivery_failed"] == 2
    assert counts["task.delivered"] == 3
    # In-process subscribers still saw every emission.
    assert seen.count("task.delivery_failed") == 6
    # Only the two persisted failures queued a durable delivery.
    deliveries = await db.fetchone(
        "SELECT COUNT(*) AS n FROM event_deliveries WHERE topic='task.delivery_failed'"
    )
    assert int(deliveries["n"]) == 2
    assert (await bus.stats())["aggregated_events"] == 4


async def test_aggregation_window_expires(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    bus = EventBus(persist=True)
    monkeypatch.setattr(EventBus, "_NOISY_WINDOW_SECONDS", 0)
    for _ in range(2):
        await bus.emit(
            "task.delivery_failed",
            task_id="task-1",
            channel="telegram",
            target="chat-1",
        )
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM events WHERE topic='task.delivery_failed'"
    )
    assert int(row["n"]) == 2
