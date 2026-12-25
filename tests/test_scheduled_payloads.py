import json

import pytest

from leo import db, maintenance
from leo.agents import AgentEngine, AgentRegistry
from leo.config import Settings
from leo.events import Event, EventBus, event_json
from leo.events_outbox import EventOutbox
from leo.tasks.engine import DurableTaskEngine


@pytest.mark.parametrize("topic,key", [("tool.called", "output"), ("schedule.terminal", "result")])
async def test_storage_round_trip_and_late_delivery(tmp_path, topic, key):
    await db.initialize(tmp_path / "events.db")
    await EventOutbox().ensure_schema()
    bus = EventBus()
    obj = {"report": "تحقیق" * 50000, "_leo_zlib_v1": "literal"}
    event = Event(topic=topic, payload={"task_id": "demo", key: obj})
    await bus.publish(event)
    raw = (await db.fetchone("SELECT payload FROM events WHERE id=?", (event.id,)))[0]
    assert len(raw) < 16384
    assert json.loads(raw)["payload"]["task_id"] == "demo"
    assert Event.model_validate_json(event_json(raw)) == event
    restarted = EventBus()
    assert (await restarted.history(topic))[0] == event
    seen = []
    await restarted.subscribe_durable("late", topic, seen.append)
    await restarted.drain()
    assert seen == [event]


async def test_research_evidence_survives_reload_without_duplicate_output(tmp_path):
    await db.initialize(tmp_path / "agents.db")
    await EventOutbox().ensure_schema()
    registry = await AgentRegistry().initialize()
    tasks = DurableTaskEngine(Settings(), EventBus())
    engine = AgentEngine(registry, tasks=tasks)
    proof = [{"source": "tool", "claim": "evidence" * 10000}]
    engine.set_handler("research", lambda **kwargs: {"output": "answer", "evidence": proof})
    result = await engine.delegate("Investigate", agent_id="research", verify=False)
    assert result.success, result.error
    rows = await db.fetchall("SELECT * FROM tasks")
    assert len(rows) == 2
    for row in rows:
        assert len(row["metadata"]) < 16384
        assert len(row["result"]) < 16384
        assert json.loads(row["evidence"]) == proof
    fresh = AgentEngine(registry, tasks=tasks)
    task = await tasks.get(result.task_id)
    assert fresh._prior_result(task.id, task).evidence == proof


async def test_failed_coordinator_retains_routing_and_errors(tmp_path):
    await db.initialize(tmp_path / "failed.db")
    await EventOutbox().ensure_schema()
    settings = Settings()
    settings.storage.large_output_hours = 24
    big = "x" * 50000
    meta = {"result_task_ids": ["child"], "shared_state": {"results": {"a": big}},
            "delivery": "keep", "dead_letter": True}
    await db.execute(
        "INSERT INTO tasks(id,objective,owner_agent,status,result,metadata,errors,created_at,updated_at) "
        "VALUES('t','test','orchestrator','failed',?,?,?,date('now','-3 days'),date('now','-3 days'))",
        (json.dumps(big), json.dumps(meta), '["error"]'),
    )
    preview = await maintenance.run_retention(settings, dry_run=True)
    assert preview.counts["orchestrator_caches"] == preview.counts["large_task_outputs"] == 1
    assert len((await db.fetchone("SELECT metadata FROM tasks"))[0]) > 50000
    await maintenance.run_retention(settings)
    row = await db.fetchone("SELECT * FROM tasks")
    stored = json.loads(row["metadata"])
    assert stored["delivery"] == "keep" and stored["dead_letter"] and stored["result_task_ids"] == ["child"]
    assert stored["shared_state"]["results"] == {}
    assert row["errors"] == '["error"]' and json.loads(row["result"])["compacted"]


@pytest.mark.parametrize("days", [2, 200])
async def test_pending_schedule_keeps_original_until_delivery(tmp_path, days):
    await db.initialize(tmp_path / "pending.db")
    await EventOutbox().ensure_schema()
    settings = Settings()
    settings.storage.large_output_hours = 24
    big = json.dumps("x" * 50000)
    for status in ("missing", "failed", "sent"):
        meta = {"schedule": "daily"}
        if status != "missing":
            meta["task.delivery"] = {"channel": {"status": status}}
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,metadata,created_at,updated_at) "
            "VALUES(?,'test','completed',?,?,date('now',?),date('now',?))",
            (status, big, json.dumps(meta), f"-{days} days", f"-{days} days"),
        )
    await maintenance.run_retention(settings)
    for row in await db.fetchall("SELECT id,result FROM tasks"):
        assert (row["result"] == big) == (row["id"] != "sent")
