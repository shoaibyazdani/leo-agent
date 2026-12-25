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
