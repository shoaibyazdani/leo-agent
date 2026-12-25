import json

import pytest

from leo import db, maintenance
from leo.config import Settings, StorageConfig
from leo.events_outbox import EventOutbox


def test_thresholds_and_forecast():
    with pytest.raises(ValueError):
        StorageConfig(budget_mib=(1, 3, 2, 5))
    for size, name in enumerate(("normal", "watch", "compact", "reclaim", "critical")):
        report = maintenance.budget_status(
            {"managed_bytes": size * 2**20, "daily_growth_bytes": 2**20},
            StorageConfig(budget_mib=(1, 2, 3, 4)),
        )
        assert report["pressure"] == name
        assert report["days_to_budget"] == 4 - size


async def test_pressure_compaction_preserves_live_data(tmp_path):
    await db.initialize(tmp_path / "test.db")
    await EventOutbox().ensure_schema()
    cfg = Settings()
    cfg.storage.budget_mib = (1, 2, 50, 100)
    result = json.dumps({"body": "a" * 1100000})
    for status in ("completed", "running"):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,created_at,updated_at) "
            "VALUES(?, 'test', ?, ?, date('now','-10 days'),date('now','-10 days'))",
            (status, status, result),
        )
    assert (await maintenance.run_retention(cfg)).counts["tasks"] == 0
    cfg.storage.budget_actions = True
    assert (await maintenance.run_retention(cfg, dry_run=True)).counts["tasks"] == 1
    assert (await maintenance.run_retention(cfg)).counts["tasks"] == 1
    for row in await db.fetchall("SELECT status,result FROM tasks"):
        if row["status"] == "completed":
            assert json.loads(row["result"])["compacted"]
            assert len(row["result"]) <= cfg.storage.task_payload_chars
        else:
            assert row["result"] == result
    assert (await maintenance.run_retention(cfg)).counts["tasks"] == 0


async def test_early_output_cap_is_selective_and_replay_safe(tmp_path):
    await db.initialize(tmp_path / "early.db")
    await EventOutbox().ensure_schema()
    settings = Settings()
    big = json.dumps(["x" * 9000])
    for name, status, age in (("done", "completed", 3), ("fresh", "completed", 0),
                              ("busy", "completed", 3), ("live", "running", 3)):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,history,evidence,metadata,created_at,updated_at) "
            "VALUES(?, 'test', ?, ?, ?, ?, ?, datetime('now'), datetime('now',?))",
            (name, status, big, big, big, '{"delivery":"ok"}', f"-{age} days"),
        )
    for name, status in (("done", "completed"), ("busy", "running")):
        await db.execute(
            "INSERT INTO agent_runs(id,agent_id,task_id,status,result,started_at,finished_at) "
            "VALUES(?, 'agent', ?, ?, ?, date('now','-4 days'), date('now','-3 days'))",
            (name, name, status, big),
        )
    await maintenance.run_retention(settings)
    settings.storage.large_output_hours = 24
    preview = await maintenance.run_retention(settings, dry_run=True)
    assert preview.counts["large_task_outputs"] == preview.counts["agent_results"] == 1
    assert all(r["result"] == big for r in await db.fetchall("SELECT result FROM tasks"))
    report = await maintenance.run_retention(settings)
    assert report.counts["large_task_outputs"] == report.counts["agent_results"] == 1
    for run in await db.fetchall("SELECT status,result FROM agent_runs"):
        if run["status"] == "running":
            assert run["result"] == big
        else:
            assert json.loads(run["result"])["compacted"]
    for row in await db.fetchall("SELECT * FROM tasks"):
        assert row["metadata"] == '{"delivery":"ok"}'
        if row["id"] == "done":
            assert json.loads(row["result"])["compacted"]
            assert row["history"] == row["evidence"] == "[]"
        else:
            assert row["result"] == row["history"] == row["evidence"] == big
    assert (await maintenance.run_retention(settings)).counts["large_task_outputs"] == 0


def test_progress_payload_does_not_duplicate_large_details():
    from types import SimpleNamespace
    from leo.tasks.engine import _history

    task = SimpleNamespace(history=[])
    _history(task, "progress", note="n" * 10000, iteration=2, blob="x" * 50000)
    entry = task.history[0]
    assert entry["iteration"] == 2 and entry["details_omitted"]
    assert len(entry["note"]) <= 4096 and "blob" not in entry


async def test_early_window_keeps_small_fields_and_live_parent_runs(tmp_path):
    from leo.events import EventBus
    from leo.tasks.engine import DurableTaskEngine

    await db.initialize(tmp_path / "small.db")
    await EventOutbox().ensure_schema()
    cfg = Settings()
    cfg.storage.large_output_hours = 24
    bus = EventBus()
    await DurableTaskEngine(cfg, bus)._emit("task.progress", "one", note="n" * 20000)
    assert len((await bus.history("task.progress"))[0].payload["note"]) <= 4096
    assert await db.fetchone("SELECT 1 FROM sqlite_master WHERE name='idx_delivery_event'")
    big = json.dumps("x" * 9000)
    for status in ("running", "completed"):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,history,evidence,created_at,updated_at) "
            "VALUES(?, 't', ?, ?, '[1]', '[2]', date('now','-5 days'), date('now','-5 days'))",
            (status, status, big),
        )
        await db.execute(
            "INSERT INTO agent_runs(id,agent_id,task_id,status,result,started_at,finished_at) "
            "VALUES(?, 'a', ?, 'completed', ?, date('now','-5 days'),date('now','-4 days'))",
            (status, status, big),
        )
    await maintenance.run_retention(cfg)
    for row in await db.fetchall("SELECT * FROM tasks"):
        assert row["history"] == "[1]" and row["evidence"] == "[2]"
    for row in await db.fetchall("SELECT * FROM agent_runs"):
        assert (row["result"] == big) == (row["task_id"] == "running")
