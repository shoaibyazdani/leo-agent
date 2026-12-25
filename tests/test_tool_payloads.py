from leo import db, maintenance, tool_payloads
from leo.config import Settings
from leo.events_outbox import EventOutbox


async def test_shared_payload_replay_and_release(tmp_path):
    await db.initialize(tmp_path / "payload.db")
    await EventOutbox().ensure_schema()
    original = "🦁" * 10000
    for cid in ("one", "two"):
        await db.execute(
            "INSERT INTO conversations(id,channel,created_at,updated_at) VALUES(?,'cli','','')", (cid,)
        )
        await tool_payloads.save_tool_output(cid, original, {}, "2000-01-01")
    rows = await db.fetchall("SELECT * FROM messages")
    assert all(len(row["content"].encode()) <= 16384 for row in rows)
    assert len(await db.fetchall("SELECT * FROM tool_payloads")) == 1
    assert [r["content"] for r in await tool_payloads.restore_outputs(rows)] == [original] * 2
    await db.execute("DELETE FROM conversations WHERE id='one'")
    assert len(await db.fetchall("SELECT * FROM tool_payloads")) == 1
    await maintenance.run_retention(Settings(), dry_run=True)
    assert len(await db.fetchall("SELECT * FROM tool_payloads")) == 1
    await maintenance.run_retention(Settings())
    assert not await db.fetchall("SELECT * FROM tool_payloads")
    assert maintenance.digest(original) in (await db.fetchone("SELECT metadata FROM messages"))[0]
