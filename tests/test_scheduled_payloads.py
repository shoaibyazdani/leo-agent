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


async def test_incompressible_payload_stays_raw(tmp_path):
    import random

    await db.initialize(tmp_path / "raw.db")
    await EventOutbox().ensure_schema()
    bus = EventBus()
    rng = random.Random(442)
    alphabet = "".join(chr(c) for c in range(33, 127) if chr(c) not in '"\\')
    noise = "".join(rng.choice(alphabet) for _ in range(40000))
    event = Event(topic="tool.called", payload={"output": noise})
    await bus.publish(event)
    raw = (await db.fetchone("SELECT payload FROM events WHERE id=?", (event.id,)))[0]
    assert "_leo_zlib_v1" not in json.loads(raw)
    assert Event.model_validate_json(event_json(raw)) == event


async def test_default_off_undelivered_schedule_survives_regular_compaction(tmp_path):
    """Regression: the delivery guard must not depend on large_output_hours."""
    await db.initialize(tmp_path / "default-off.db")
    await EventOutbox().ensure_schema()
    settings = Settings()
    assert settings.storage.large_output_hours == 0
    settings.storage.task_days = 30
    big = json.dumps("x" * 50000)
    cases = {
        "missing": {"schedule": "daily"},
        "failed": {"schedule": "daily", "task.delivery": {"a": {"status": "failed"}}},
        "mixed": {"schedule": "daily", "task.delivery": {
            "a": {"status": "sent"}, "b": {"status": "pending"}}},
        "malformed-receipt": {"schedule": "daily", "task.delivery": {"a": "sent"}},
        "malformed-delivery": {"schedule": "daily", "task.delivery": [{"status": "sent"}]},
        "empty-delivery": {"schedule": "daily", "task.delivery": {}},
        "all-sent": {"schedule": "daily", "task.delivery": {
            "a": {"status": "sent"}, "b": {"status": "sent"}}},
        "not-scheduled": {},
    }
    for name, meta in cases.items():
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,metadata,created_at,updated_at) "
            "VALUES(?,'test','completed',?,?,date('now','-200 days'),date('now','-200 days'))",
            (name, big, json.dumps(meta)),
        )
    await db.execute(
        "INSERT INTO tasks(id,objective,status,result,metadata,created_at,updated_at) "
        "VALUES('invalid-metadata','test','completed',?,'not json',"
        "date('now','-200 days'),date('now','-200 days'))",
        (big,),
    )
    report = await maintenance.run_retention(settings)
    # Stable report shape even with the opt-in off.
    assert report.counts["orchestrator_caches"] == 0
    assert report.counts["large_task_outputs"] == 0
    assert report.counts["agent_results"] == 0
    for row in await db.fetchall("SELECT id,result FROM tasks"):
        compacted = row["result"] != big
        assert compacted == (row["id"] in ("all-sent", "not-scheduled")), row["id"]


async def test_live_runs_and_undelivered_schedule_block_new_steps(tmp_path):
    await db.initialize(tmp_path / "live.db")
    await EventOutbox().ensure_schema()
    settings = Settings()
    settings.storage.large_output_hours = 24
    big = json.dumps("x" * 50000)
    meta = {"result_task_ids": ["child"], "shared_state": {"results": {"a": "x" * 50000}}}
    # Orchestrator cache + large output, but a live run references the task.
    await db.execute(
        "INSERT INTO tasks(id,objective,owner_agent,status,result,metadata,created_at,updated_at) "
        "VALUES('live','test','orchestrator','completed',?,?,date('now','-3 days'),date('now','-3 days'))",
        (big, json.dumps(meta)),
    )
    await db.execute(
        "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at) "
        "VALUES('run-live','research','live','running',date('now','-3 days'))"
    )
    # Finished agent results: undelivered schedule vs confirmed delivery.
    for name, delivery in (("undelivered", None), ("delivered", {"a": {"status": "sent"}})):
        task_meta = {"schedule": "daily"}
        if delivery:
            task_meta["task.delivery"] = delivery
        await db.execute(
            "INSERT INTO tasks(id,objective,status,result,metadata,created_at,updated_at) "
            "VALUES(?,'test','completed','{}',?,date('now','-3 days'),date('now','-3 days'))",
            (name, json.dumps(task_meta)),
        )
        await db.execute(
            "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at,finished_at,result) "
            "VALUES(?,'research',?,'completed',date('now','-3 days'),date('now','-3 days'),?)",
            (f"run-{name}", name, big),
        )
    await maintenance.run_retention(settings)
    live = await db.fetchone("SELECT result,metadata FROM tasks WHERE id='live'")
    assert live["result"] == big
    assert len(live["metadata"]) > 50000
    runs = {row["id"]: row["result"] for row in await db.fetchall("SELECT id,result FROM agent_runs")}
    assert runs["run-undelivered"] == big
    assert runs["run-delivered"] != big


async def test_event_query_is_fail_soft_per_corrupt_row(tmp_path):
    from leo.tools.event_tools import event_query

    await db.initialize(tmp_path / "corrupt.db")
    await EventOutbox().ensure_schema()
    rows = [
        ("good-1", json.dumps({"id": "good-1", "topic": "tool.called", "payload": {"n": 1}})),
        ("bad", json.dumps({"id": "bad", "topic": "tool.called",
                             "payload": {"task_id": "t"}, "_leo_zlib_v1": "!!!not-base64!!!"})),
        ("good-2", json.dumps({"id": "good-2", "topic": "tool.called", "payload": {"n": 2}})),
    ]
    for index, (event_id, payload) in enumerate(rows):
        await db.execute(
            "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,'tool.called','test',?,?)",
            (event_id, payload, f"2026-01-01T00:00:0{index}Z"),
        )
    page = await event_query({}, {})
    assert page["success"] and page["total"] == 3 and len(page["events"]) == 3
    by_id = {event["id"]: event["payload"] for event in page["events"]}
    assert by_id["good-1"]["payload"] == {"n": 1}
    assert by_id["good-2"]["payload"] == {"n": 2}
    assert by_id["bad"]["corrupt"] is True
    assert by_id["bad"]["payload"] == {"task_id": "t"}
    assert "_leo_zlib_v1" not in by_id["bad"]


def test_stored_shared_preserves_and_bounds_non_dict_state():
    from leo.agents.engine import _stored_shared

    shared = {
        "correlation_id": "c",
        "results": {
            "child": {"task_id": "t1", "agent_id": "research", "success": True,
                      "output": "x" * 50000},
            "note": "small",
            "blob": "y" * 50000,
        },
        "messages": [{"body": "m" * 5000} for _ in range(30)],
        "artifacts": {"report": "z" * 50000, "name": "keep"},
    }
    stored = _stored_shared(shared)
    assert stored["results"]["child"] == {
        "task_id": "t1", "agent_id": "research", "success": True}
    assert stored["results"]["note"] == "small"
    assert stored["results"]["blob"]["truncated"] is True
    assert len(stored["messages"]) == 20 and stored["messages_truncated"] == 10
    assert all(len(json.dumps(m)) < 4096 for m in stored["messages"])
    assert stored["artifacts"]["report"]["truncated"] is True
    assert stored["artifacts"]["name"] == "keep"
    assert len(json.dumps(stored)) < 65536
    # Live shared state is untouched.
    assert shared["results"]["blob"] == "y" * 50000
    assert len(shared["messages"]) == 30
