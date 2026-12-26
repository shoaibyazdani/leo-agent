"""Per-table retention, safe space reclamation, storage health and event noise.

Every test uses a temporary SQLite database; nothing here touches the network
or the operator's real database.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import aiosqlite
import pytest

from leo import db, maintenance
from leo.config import Settings, StorageConfig
from leo.core import LeoApp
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


async def test_reclaim_checkpoints_the_wal_and_vacuums(settings: Settings) -> None:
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
    assert report.status == "vacuumed"
    assert (not wal.exists()) or wal.stat().st_size == 0
    # The first guarded VACUUM converts the database so future prunes can use
    # cheap incremental vacuum instead of taking an exclusive lock again.
    assert report.auto_vacuum == maintenance.AUTO_VACUUM_INCREMENTAL
    fresh = await aiosqlite.connect(db.get_db_path(), isolation_level=None)
    try:
        mode = await (await fresh.execute("PRAGMA auto_vacuum")).fetchone()
    finally:
        await fresh.close()
    assert int(mode[0]) == maintenance.AUTO_VACUUM_INCREMENTAL


async def test_reclaim_refuses_when_checkpoint_is_busy(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(maintenance, "RECLAIM_BUSY_TIMEOUT_MS", 50)
    reader = await aiosqlite.connect(db.get_db_path(), isolation_level=None)
    try:
        # An open read transaction in WAL mode makes a TRUNCATE checkpoint
        # return busy; the pass must refuse rather than queue an exclusive lock.
        await reader.execute("BEGIN")
        await (await reader.execute("SELECT COUNT(*) FROM events")).fetchall()
        report = await maintenance.reclaim_space(force=True)
    finally:
        await reader.execute("ROLLBACK")
        await reader.close()

    assert report.status == "busy"
    assert "busy" in report.message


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
    # A changed error text is new information: same key, different error.
    await bus.emit(
        "task.delivery_failed",
        task_id="task-1",
        channel="telegram",
        target="chat-1",
        error="connection reset",
    )
    # Normal topics are never aggregated.
    for _ in range(3):
        await bus.emit("task.delivered", task_id="task-1", channel="telegram")

    rows = await db.fetchall(
        "SELECT topic, COUNT(*) AS n FROM events GROUP BY topic ORDER BY topic"
    )
    counts = {row["topic"]: int(row["n"]) for row in rows}
    assert counts["task.delivery_failed"] == 3
    assert counts["task.delivered"] == 3
    # In-process subscribers still saw every emission.
    assert seen.count("task.delivery_failed") == 7
    # Only the three persisted failures queued a durable delivery.
    deliveries = await db.fetchone(
        "SELECT COUNT(*) AS n FROM event_deliveries WHERE topic='task.delivery_failed'"
    )
    assert int(deliveries["n"]) == 3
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


def test_shipped_defaults_preserve_existing_behavior() -> None:
    cfg = StorageConfig()
    # Pre-#279 effective defaults: an upgrade tightens nothing on its own.
    assert (cfg.event_days, cfg.delivery_days) == (30, 14)
    assert cfg.failed_delivery_days == 30
    assert cfg.task_retention_days == 0
    assert cfg.agent_run_days == 0
    assert cfg.message_days == 0
    assert cfg.message_keep_recent == 200
    assert cfg.vacuum_enabled is False
    assert cfg.retention_timezone == "Asia/Karachi"


async def test_shipped_defaults_keep_memory_and_skip_vacuum(settings: Settings) -> None:
    settings.storage = StorageConfig()
    await _event("ev-old", _iso(40))
    await _agent_run("run-old", "completed", _iso(400))
    await _task("task-old", "completed", _iso(400))
    await _message("conv", "user", _iso(400))

    report = await maintenance.run_retention(settings)

    assert report.counts["events"] == 1
    assert report.counts["agent_runs"] == 0
    assert report.counts["tasks_deleted"] == 0
    assert report.counts["messages_deleted"] == 0
    assert report.reclaim.status == "disabled"
    assert await db.fetchone("SELECT id FROM agent_runs WHERE id='run-old'") is not None
    assert await db.fetchone("SELECT id FROM tasks WHERE id='task-old'") is not None
    assert await db.fetchone("SELECT id FROM messages WHERE conversation_id='conv'") is not None


async def test_dry_run_reports_without_writing(settings: Settings) -> None:
    await _event("ev-old", _iso(40))
    # Its delivery is also old and terminal, so both rows would go in one
    # pass; the dry run must count the event even though it is still
    # referenced at count time.
    await _event("ev-dependent", _iso(40))
    await _delivery("ev-dependent", "delivered", _iso(40))
    await _task("task-old", "completed", _iso(60))
    await _message("conv", "tool", _iso(20), content="z" * 5000)

    report = await maintenance.run_retention(settings, dry_run=True)

    assert report.counts["events"] == 2
    assert report.counts["deliveries"] == 1
    assert report.counts["tasks"] == 1
    assert report.counts["messages"] == 1
    assert report.reclaim.status == "dry-run"
    # Nothing changed.
    assert await db.fetchone("SELECT id FROM events WHERE id='ev-old'") is not None
    assert await db.fetchone("SELECT id FROM events WHERE id='ev-dependent'") is not None
    task = await db.fetchone("SELECT history FROM tasks WHERE id='task-old'")
    assert task["history"] != "[]"
    message = await db.fetchone("SELECT content FROM messages WHERE conversation_id='conv'")
    assert len(message["content"]) == 5000

    real = await maintenance.run_retention(settings)
    assert real.counts["events"] == 2
    assert await db.fetchone("SELECT id FROM events WHERE id='ev-old'") is None
    assert await db.fetchone("SELECT id FROM events WHERE id='ev-dependent'") is None


async def test_message_retention_keep_recent_zero_removes_whole_old_conversation(
    settings: Settings,
) -> None:
    settings.storage.message_keep_recent = 0
    await _message("conv-all-old", "user", _iso(400))
    await _message("conv-all-old", "assistant", _iso(400))
    await _message("conv-mixed", "user", _iso(400))
    await _message("conv-mixed", "user", _iso(1))

    report = await maintenance.run_retention(settings)

    assert report.counts["messages_deleted"] == 3
    assert not await db.fetchall(
        "SELECT id FROM messages WHERE conversation_id='conv-all-old'"
    )
    mixed = await db.fetchall("SELECT id FROM messages WHERE conversation_id='conv-mixed'")
    assert len(mixed) == 1


async def test_failed_delivery_rows_keep_a_longer_window(settings: Settings) -> None:
    # delivery_days=14, failed_delivery_days=30.
    await _event("ev-ok", _iso(20))
    await _delivery("ev-ok", "delivered", _iso(20))
    await _event("ev-fail-old", _iso(40))
    await _delivery("ev-fail-old", "failed", _iso(40))
    await _event("ev-fail-mid", _iso(20))
    await _delivery("ev-fail-mid", "failed", _iso(20))
    await db.execute(
        "INSERT INTO event_outbox(id,topic,source,payload,created_at,status,attempts,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        ("ob-fail-mid", "test", "t", "{}", _iso(20), "failed", 2, _iso(20)),
    )

    report = await maintenance.run_retention(settings)

    assert report.counts["deliveries"] == 2  # delivered 20d + failed 40d
    left = {row["event_id"] for row in await db.fetchall("SELECT event_id FROM event_deliveries")}
    assert left == {"ev-fail-mid"}
    assert await db.fetchone("SELECT id FROM event_outbox WHERE id='ob-fail-mid'") is not None


async def test_prunes_inbound_updates_and_gateway_dedupe(settings: Settings) -> None:
    # inbound_updates is the real gateway dedupe table, keyed by the platform
    # message identity (channel, chat, message id).
    for message_id, created, updated in (
        ("in-old", _iso(40), _iso(40)),
        ("in-new", _iso(1), _iso(1)),
        # An old claim retried recently must survive: activity is the newest
        # timestamp, not the original receipt.
        ("in-retried", _iso(40), _iso(1)),
    ):
        await db.execute(
            "INSERT INTO inbound_updates(channel,chat_id,message_id,status,created_at,updated_at) "
            "VALUES('telegram','chat',?,'done',?,?)",
            (message_id, created, updated),
        )
    for key, created in (
        ("gateway:message:telegram:old", _iso(40)),
        ("gateway:message:telegram:new", _iso(1)),
        ("unrelated:old", _iso(40)),
    ):
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)", (key, "{}", created)
        )

    report = await maintenance.run_retention(settings)

    assert report.counts["inbound_updates"] == 1
    assert report.counts["gateway_dedupe"] == 1
    inbound = {
        row["message_id"]
        for row in await db.fetchall("SELECT message_id FROM inbound_updates")
    }
    assert inbound == {"in-new", "in-retried"}
    keys = {
        row["key"]
        for row in await db.fetchall(
            "SELECT key FROM kv WHERE key LIKE 'gateway:message:%'"
        )
    }
    assert keys == {"gateway:message:telegram:new"}
    assert await db.fetchone("SELECT key FROM kv WHERE key='unrelated:old'") is not None


async def test_storage_stats_is_cached(settings: Settings) -> None:
    maintenance.clear_storage_stats_cache()
    first = await maintenance.storage_stats()
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("ev-big", "test", "t", "x" * 500_000, _iso(1)),
    )
    cached = await maintenance.storage_stats()
    fresh = await maintenance.storage_stats(max_age=0)

    assert cached["total_bytes"] == first["total_bytes"]
    assert fresh["total_bytes"] > first["total_bytes"]


async def test_retention_schedule_uses_pkt_wall_clock() -> None:
    class FakeScheduler:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def register_cron(self, name: str, expression: str, objective: str, **kwargs: Any):
            self.calls.append({"name": name, "expression": expression, **kwargs})

    class FakeTasks:
        def register_worker(self, *args: Any, **kwargs: Any) -> None:
            pass

    app = LeoApp.__new__(LeoApp)
    app.settings = Settings()
    app.scheduler = FakeScheduler()
    app.tasks = FakeTasks()

    await app._register_state_retention_schedule()

    assert app.scheduler.calls[0]["payload"]["timezone"] == "Asia/Karachi"


async def test_restart_keeps_one_missed_retention_run(settings):
    from leo.schedules.clock import FrozenClock
    from leo.tasks import DurableTaskEngine, Scheduler

    # 03:30 in Karachi is 22:30 UTC the previous day.
    clock = FrozenClock(datetime(2026, 12, 24, 22, tzinfo=UTC))
    events = EventBus()
    app = LeoApp.__new__(LeoApp)
    app.settings = settings
    app.tasks = DurableTaskEngine(settings, events)
    app.scheduler = Scheduler(app.tasks, settings, events, clock=clock)

    await app._register_state_retention_schedule()
    assert await app.scheduler.tick() == []
    clock.advance(seconds=3 * 86400)
    await app._register_state_retention_schedule()
    created = await app.scheduler.tick()
    assert len(created) == 1
    assert created[0].metadata["scheduled_for"] == "2026-12-24T22:30:00+00:00"
    assert await app.scheduler.tick() == []
    row = await app.scheduler.get("state-retention")
    assert row["next_run_at"] == "2026-12-27T22:30:00+00:00"

    # Changing the cron must not replay an occurrence from the old schedule.
    clock.advance(seconds=3600)
    settings.storage.retention_cron = "30 4 * * *"
    await app._register_state_retention_schedule()
    assert await app.scheduler.tick() == []
    row = await app.scheduler.get("state-retention")
    assert row["next_run_at"] == "2026-12-27T23:30:00+00:00"
