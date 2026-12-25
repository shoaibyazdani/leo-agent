import time

from leo import db, maintenance
from leo.config import Settings
from leo.events_outbox import EventOutbox


async def test_daily_growth_and_read_only_preview(tmp_path):
    await db.initialize(tmp_path / "growth.db")
    await EventOutbox().ensure_schema()
    async with db.connection() as conn:
        assert (await maintenance.storage_trend(conn, 200))["daily_growth_bytes"] is None
        await conn.execute("INSERT INTO storage_samples VALUES(date('now','-1 day'), ?, 100)",
                           (int(time.time()) - 86400,))
        assert (await maintenance.storage_trend(conn, 200))["daily_growth_bytes"] == 100
    await maintenance.run_retention(Settings(), dry_run=True)
    assert len(await db.fetchall("SELECT * FROM storage_samples")) == 1
    for _ in range(2):
        await maintenance.run_retention(Settings())
    assert len(await db.fetchall("SELECT * FROM storage_samples")) == 2
    stats = await maintenance.storage_stats(max_age=0)
    assert stats["last_retention_at"]
    assert stats["managed_bytes"] == stats["total_bytes"] + stats["artifact_bytes"]
