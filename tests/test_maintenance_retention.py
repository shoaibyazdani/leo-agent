"""Retention policy, tool-output capping and the /maintenance command.

Extends ``test_state_retention.py``: the same append-only tables, but focused
on the guarantees that make the pass safe to run nightly and by hand --
recent/active rows survive, pending deliveries survive, a capped tool row keeps
its audit marker, a second run is a no-op, and the policy is configurable.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from leo import db, maintenance
from leo.commands import create_registry
from leo.commands.registry import CommandStatus
from leo.config import Settings
from leo.core import LeoApp
from leo.events import EventBus
from leo.events_outbox import EventOutbox


def _iso(days_ago: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    await EventOutbox().ensure_schema()
    settings = Settings()
    settings.storage.event_days = 30
    settings.storage.delivery_days = 14
    settings.storage.task_days = 30
    settings.storage.task_payload_chars = 1000
    settings.storage.tool_content_days = 7
    settings.storage.tool_content_chars = 1000
    settings.storage.tool_keep_recent_turns = 2
    settings.storage.usage_days = 30
    app = LeoApp.__new__(LeoApp)
    app.settings = settings
    app.events = EventBus(persist=False)
    return app


async def _event(event_id: str, created: str) -> None:
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        (event_id, "test", "t", "{}", created),
    )


async def _delivery(event_id: str, status: str, created: str) -> None:
    await db.execute(
        "INSERT INTO event_deliveries(subscription,event_id,topic,payload,status,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        ("sub", event_id, "test", "{}", status, created, created),
    )


async def test_old_events_pruned_but_recent_and_active_rows_kept(env) -> None:
    await _event("ev-old", _iso(40))
    await _event("ev-recent", _iso(1))
    # An old event still referenced by a pending delivery must survive: a
    # consumer can still replay it.
    await _event("ev-pending", _iso(40))
    await _delivery("ev-pending", "pending", _iso(40))
    # An old event whose delivery already succeeded is prunable.
    await _event("ev-done", _iso(40))
    await _delivery("ev-done", "delivered", _iso(40))

    report = await maintenance.run_retention(env.settings)

    assert report.counts["events"] == 2
    assert report.counts["deliveries"] == 1
    left = {row["id"] for row in await db.fetchall("SELECT id FROM events")}
    assert left == {"ev-recent", "ev-pending"}
    deliveries = {
        row["event_id"] for row in await db.fetchall("SELECT event_id FROM event_deliveries")
    }
    assert deliveries == {"ev-pending"}


async def test_delivery_retention_keeps_pending_and_recent(env) -> None:
    for event_id, status, created in (
        ("d-old-done", "delivered", _iso(40)),
        ("d-old-pending", "pending", _iso(40)),
        ("d-old-retry", "retry", _iso(40)),
        ("d-new-done", "delivered", _iso(1)),
    ):
        await _event(event_id, created)
        await _delivery(event_id, status, created)

    report = await maintenance.run_retention(env.settings)

    assert report.counts["deliveries"] == 1
    left = {
        row["event_id"] for row in await db.fetchall("SELECT event_id FROM event_deliveries")
    }
    assert left == {"d-old-pending", "d-old-retry", "d-new-done"}


async def test_task_pruning_never_touches_live_tasks(env) -> None:
    for task_id, status, updated in (
        ("t-done-old", "completed", _iso(60)),
        ("t-waiting-old", "waiting", _iso(60)),
        ("t-blocked-old", "blocked", _iso(60)),
        ("t-running-old", "running", _iso(60)),
        ("t-failed-recent", "failed", _iso(1)),
    ):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,plan,history,checkpoints,result,evidence,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, "objective", status, '["plan"]', "[" + "x" * 3000 + "]",
                "[]", "y" * 3000, "[]", updated, updated,
            ),
        )

    report = await maintenance.run_retention(env.settings)

    assert report.counts["tasks"] == 1
    compacted = await db.fetchone("SELECT history FROM tasks WHERE id='t-done-old'")
    assert compacted["history"] == "[]"
    for live in ("t-waiting-old", "t-blocked-old", "t-running-old", "t-failed-recent"):
        row = await db.fetchone("SELECT history FROM tasks WHERE id=?", (live,))
        assert row["history"] != "[]", live


async def test_tool_output_capping_keeps_marker_and_metadata(env) -> None:
    await db.execute(
        "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,?,?,?)",
        ("conv-cap", "test", _iso(1), _iso(1)),
    )
    # Rows are inserted in id order, which is turn order. The last two openers
    # are the two most recent turns (the fixture keeps the newest 2).
    for role, content, metadata, created in (
        # A tool row from an old turn: outside the floor, must be capped.
        ("tool", "A" * 5000, '{"name": "shell", "tool_call_id": "call_1"}', _iso(20)),
        # The two newest openers define the floor (their ids 2 and 3).
        ("user", "first ask", "{}", _iso(20)),
        ("user", "second ask", "{}", _iso(20)),
        # Between the floor and the newest turn: kept verbatim.
        ("tool", "B" * 5000, '{"name": "shell"}', _iso(20)),
        # Recent turn, large tool row: outside the age window, kept.
        ("tool", "C" * 5000, '{"name": "shell"}', _iso(1)),
        # Old user text: never capped, tool-only policy.
        ("user", "D" * 5000, "{}", _iso(20)),
    ):
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
            "VALUES(?,?,?,?,?)",
            ("conv-cap", role, content, metadata, created),
        )

    report = await maintenance.run_retention(env.settings)

    assert report.counts["messages"] == 1
    capped = await db.fetchone(
        "SELECT content, metadata FROM messages WHERE content LIKE 'A%' OR content LIKE ?",
        (maintenance.DEFAULT_CAP_MARKER + "%",),
    )
    assert capped is not None
    assert capped["content"].startswith(maintenance.DEFAULT_CAP_MARKER)
    assert len(capped["content"]) <= 1000
    assert "tool=shell" in capped["content"]
    assert "original_chars=5000" in capped["content"]
    import json

    metadata = json.loads(capped["metadata"])
    assert metadata["tool_output_capped"] is True
    assert metadata["tool_name"] == "shell"
    assert metadata["original_chars"] == 5000
    assert metadata["content_digest"] == maintenance.digest("A" * 5000)
    # The tool_call_id is preserved for pairing.
    assert metadata["tool_call_id"] == "call_1"

    # Every other row is untouched.
    others = await db.fetchall(
        "SELECT content FROM messages WHERE content LIKE 'B%' OR content LIKE 'C%' "
        "OR content LIKE 'D%' ORDER BY id"
    )
    assert [row["content"] for row in others] == ["B" * 5000, "C" * 5000, "D" * 5000]
    # Tool output that was merely truncated is not reported as uncapped text:
    # only the one row above carries the marker.
    markers = await db.fetchall(
        "SELECT id FROM messages WHERE content LIKE ?", (maintenance.DEFAULT_CAP_MARKER + "%",)
    )
    assert len(markers) == 1


async def test_second_retention_run_is_idempotent(env) -> None:
    await _event("ev-old", _iso(40))
    await _delivery("ev-old", "delivered", _iso(40))
    await db.execute(
        "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,?,?,?)",
        ("conv-idem", "test", _iso(1), _iso(1)),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) VALUES(?,?,?,?,?)",
        ("conv-idem", "tool", "Z" * 5000, '{"name": "shell"}', _iso(20)),
    )
    # A newer opener closes the turn, so the old tool row is outside the
    # recent-turns floor and eligible for capping.
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) VALUES(?,?,?,?,?)",
        ("conv-idem", "user", "next", "{}", _iso(1)),
    )

    first = await maintenance.run_retention(env.settings)
    second = await maintenance.run_retention(env.settings)

    assert first.counts["events"] == 1 and first.counts["messages"] == 1
    assert all(value == 0 for value in second.counts.values())
    # The capped text was not truncated a second time.
    row = await db.fetchone("SELECT content FROM messages WHERE role='tool'")
    assert row["content"].count(maintenance.DEFAULT_CAP_MARKER) == 1


def test_storage_config_parsing_and_bounds() -> None:
    from leo.config import StorageConfig

    defaults = StorageConfig()
    assert defaults.retention_enabled is True
    assert defaults.tool_keep_recent_turns == 40
    assert defaults.usage_days == 365

    parsed = StorageConfig(
        retention_enabled=False,
        event_days=7,
        delivery_days=3,
        tool_content_days=2,
        tool_content_chars=800,
        tool_keep_recent_turns=5,
        usage_days=0,
    )
    assert parsed.retention_enabled is False
    assert parsed.event_days == 7
    assert parsed.tool_keep_recent_turns == 5
    assert parsed.usage_days == 0

    with pytest.raises(ValueError):
        StorageConfig(event_days=0)
    with pytest.raises(ValueError):
        StorageConfig(tool_keep_recent_turns=-1)

    # YAML-level parsing reaches the nested model.
    import yaml

    loaded = Settings.model_validate(
        yaml.safe_load("storage:\n  event_days: 9\n  tool_keep_recent_turns: 3\n")
    )
    assert loaded.storage.event_days == 9
    assert loaded.storage.tool_keep_recent_turns == 3


async def test_maintenance_command_status_and_retention() -> None:
    # The dispatcher initializes the app, so this uses the real composition
    # root over the isolated test database rather than a duck-typed stub.
    from leo.config import ModelConfig, ModelProviderConfig

    registry = create_registry()
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    settings.storage.event_days = 30
    app = LeoApp(settings)
    await app.initialize()
    await _event("ev-old", _iso(40))
    before = (await db.fetchone("SELECT COUNT(*) AS n FROM events"))["n"]

    async def call(text: str):
        return await registry.dispatch(
            text, app=app, principal="local", surface="cli", channel="cli",
        )

    status = await call("/maintenance")
    assert status.status is CommandStatus.OK
    # status is read-only: it reports what existed when it ran, and nothing
    # (not even the old event) was deleted. Dispatching the command itself
    # appends a slash.command event, so the total may only grow.
    assert status.data["rows"]["events"] >= before
    assert status.data["policy"]["event_days"] == 30
    assert (await db.fetchone("SELECT id FROM events WHERE id='ev-old'")) is not None
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM events"))["n"] >= before

    pruned = await call("/maintenance retention")
    assert pruned.status is CommandStatus.OK
    # The one seeded old event goes; boot-time events within the window stay.
    assert pruned.data["events"] == 1
    assert (await db.fetchone("SELECT id FROM events WHERE id='ev-old'")) is None
    assert "reclaimable" in pruned.message

    again = await call("/maintenance retention")
    assert again.status is CommandStatus.OK
    assert again.data["events"] == 0

    bad = await call("/maintenance nonsense")
    assert bad.status is CommandStatus.ERROR
    await app.shutdown()


def test_cap_tool_outputs_in_memory_preserves_newest() -> None:
    rows = [
        {"role": "tool", "content": "x" * 500, "metadata": '{"name": "shell"}'},
        {"role": "assistant", "content": "ok", "metadata": "{}"},
        {"role": "tool", "content": "y" * 500, "metadata": '{"name": "read"}'},
    ]
    capped = maintenance.cap_tool_outputs_sync(rows, keep_recent=1, cap=100)
    assert capped[0]["content"].startswith(maintenance.DEFAULT_CAP_MARKER)
    assert "tool=shell" in capped[0]["content"]
    assert capped[1] == rows[1]
    assert capped[2]["content"] == "y" * 500  # newest tool result untouched
    # Input is not mutated.
    assert rows[0]["content"] == "x" * 500


async def test_recent_turns_floor_is_per_conversation(env) -> None:
    """A busy conversation must not push a quiet one past its floor."""
    for conv in ("conv-busy", "conv-quiet"):
        await db.execute(
            "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,?,?,?)",
            (conv, "test", _iso(1), _iso(1)),
        )
    # conv-busy: an old tool row, then many openers (the fixture keeps 2).
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv-busy", "tool", "B" * 5000, '{"name": "shell"}', _iso(20)),
    )
    for _ in range(5):
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
            "VALUES(?,?,?,?,?)",
            ("conv-busy", "user", "ask", "{}", _iso(20)),
        )
    # conv-quiet: one opener followed by its tool row, so the tool row sits
    # inside that conversation's own recent turn and must be kept.
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv-quiet", "user", "ask", "{}", _iso(20)),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv-quiet", "tool", "Q" * 5000, '{"name": "shell"}', _iso(20)),
    )

    report = await maintenance.run_retention(env.settings)

    # Only the busy conversation's stray tool row is capped; the quiet
    # conversation keeps its single turn verbatim.
    assert report.counts["messages"] == 1
    quiet = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id='conv-quiet' AND role='tool'"
    )
    assert quiet["content"] == "Q" * 5000
    busy = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id='conv-busy' AND role='tool'"
    )
    assert busy["content"].startswith(maintenance.DEFAULT_CAP_MARKER)


async def test_capped_row_with_lost_metadata_is_not_recapped(env) -> None:
    """The marker prefix alone must protect a row whose metadata was lost."""
    await db.execute(
        "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,?,?,?)",
        ("conv-meta", "test", _iso(1), _iso(1)),
    )
    original = maintenance._capped_text(
        maintenance.DEFAULT_CAP_MARKER, "shell", "A" * 5000, maintenance.digest("A" * 5000), 1000,
    )
    # Metadata was lost/cleared but the content still carries the marker.
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv-meta", "tool", original, "{}", _iso(20)),
    )

    report = await maintenance.run_retention(env.settings)

    assert report.counts["messages"] == 0
    row = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id='conv-meta'"
    )
    assert row["content"] == original


async def test_batches_resume_after_commit_and_protect_pending_events(env, monkeypatch, caplog):
    import logging

    env.settings.storage.retention_batch_size = 2
    for i in range(12):
        await _event(str(i), _iso(45))
        if i >= 5:
            await _delivery(str(i), "processing", _iso(45))
    original = maintenance._commit_batch
    commits = []

    async def interrupt(conn, table, changed, total):
        await original(conn, table, changed, total)
        assert not conn.in_transaction
        commits.append((table, changed))
        if len(commits) == 1:
            raise InterruptedError("simulated stop after first commit")

    monkeypatch.setattr(maintenance, "_commit_batch", interrupt)
    caplog.set_level(logging.INFO, logger="leo.maintenance")
    preview = await maintenance.run_retention(env.settings, dry_run=True)
    assert preview.counts["events"] == 5 and not commits
    with pytest.raises(InterruptedError):
        await maintenance.run_retention(env.settings)
    assert len(await db.fetchall("SELECT id FROM events")) == 10
    assert not await db.fetchall("SELECT * FROM storage_samples")
    assert "wal_bytes=" in caplog.text
    report = await maintenance.run_retention(env.settings)
    assert report.counts["events"] == 3
    assert commits == [("events", 2), ("events", 2), ("events", 1)]
    assert {r[0] for r in await db.fetchall("SELECT id FROM events")} == {str(i) for i in range(5, 12)}
    assert (await maintenance.run_retention(env.settings)).counts["events"] == 0


async def test_batch_rechecks_tasks_between_commits(env, monkeypatch):
    env.settings.storage.retention_batch_size = 1
    for i in range(3):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,created_at,updated_at) "
            "VALUES(?, 'test','completed',?,?,?)", (str(i), "x" * 5000, _iso(50), _iso(50)),
        )
    original = maintenance._commit_batch

    async def resume_task(conn, table, changed, total):
        await original(conn, table, changed, total)
        if table == "tasks" and total == 1:
            await db.execute("UPDATE tasks SET status='running' WHERE id='1'")

    monkeypatch.setattr(maintenance, "_commit_batch", resume_task)
    report = await maintenance.run_retention(env.settings)
    assert report.counts["tasks"] == 2
    assert (await db.fetchone("SELECT result FROM tasks WHERE id='1'"))[0] == "x" * 5000


async def test_batch_checkpoint_is_passive_and_after_commit(env, monkeypatch):
    monkeypatch.setattr(maintenance, "_WAL_CHECKPOINT_BYTES", 1)
    statements = []
    async with db.connection() as conn:
        await conn.set_trace_callback(statements.append)
        try:
            await conn.execute("UPDATE events SET source='test' WHERE 0")
            await maintenance._commit_batch(conn, "events", 0, 0)
        finally:
            await conn.set_trace_callback(None)
    assert statements.index("COMMIT") < statements.index("PRAGMA wal_checkpoint(PASSIVE)")
