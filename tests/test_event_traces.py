"""End-to-end trace projection over existing durable events.

Every trace here is synthetic. The tests pin the acceptance rules: one task is
followed across gateway, tools, approvals, a child task, delivery, a retry and
a restart; retries/replays collapse to one final outcome and one billed
delivery; and no prompt, tool output, credential or personal path survives.

The last test compares tracing enabled vs disabled with the M01 timing parser
(``scripts/leo_turn_timing.py``): the same turn is measured once from baseline
telemetry only and once with the approval records the trace supplies.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from leo import db
from leo.events import Event, EventBus, _trace_match_sql
from scripts import leo_turn_timing as timing

BASE = datetime.now(timezone.utc) - timedelta(minutes=10)

# Deliberately conspicuous values: the trace must never copy them.
PROMPT_SENTINEL = "PROMPT_SENTINEL_7f3a"
OUTPUT_SENTINEL = "OUTPUT_SENTINEL_7f3a"
CREDENTIAL_SENTINEL = "CREDENTIAL_SENTINEL_7f3a"
COMMAND_SENTINEL = "COMMAND_SENTINEL_7f3a"
CONTENT_SENTINEL = "CONTENT_SENTINEL_7f3a"
ERROR_SENTINEL = "ERROR_SENTINEL_7f3a"
PATH_SENTINEL = "/Users/sentinel-private/workspace/secret.txt"
SENTINELS = (
    PROMPT_SENTINEL, OUTPUT_SENTINEL, CREDENTIAL_SENTINEL, COMMAND_SENTINEL,
    CONTENT_SENTINEL, ERROR_SENTINEL, PATH_SENTINEL,
)


def _at(seconds: float) -> str:
    return (BASE + timedelta(seconds=seconds)).isoformat()


async def _publish(bus: EventBus, topic: str, seconds: float, **payload) -> Event:
    correlation = payload.get("correlation_id")
    event = Event(
        topic=topic,
        source="test",
        payload=payload,
        correlation_id=str(correlation) if correlation is not None else None,
        created_at=_at(seconds),
    )
    await bus.publish(event)
    return event


async def _seed_task(bus: EventBus) -> None:
    """One task through gateway -> run -> tool -> approval -> child -> delivery."""
    correlation, outbox, key = "corr-42", "out-42", "idem-42"
    await _publish(
        bus, "gateway.message", 0, correlation_id=correlation, outbox_id=outbox,
        conversation_id="conv-42", channel="telegram",
        prompt=PROMPT_SENTINEL,
    )
    await _publish(bus, "run.started", 1, correlation_id=correlation, run_id="run-42")
    await _publish(
        bus, "task.created", 2, correlation_id=correlation, task_id="task-root",
        idempotency_key=key,
    )
    await _publish(
        bus, "tool.called", 6, correlation_id=correlation, call_id="call-42",
        task="task:task-root", approval_id="apr-42", duration_ms=4_000,
        output=OUTPUT_SENTINEL, command=COMMAND_SENTINEL,
    )
    await _publish(
        bus, "approval.requested", 3, correlation_id=correlation,
        approval_id="apr-42", action="tool:shell", resource=PATH_SENTINEL,
        content_preview=CONTENT_SENTINEL,
    )
    await _publish(
        bus, "approval.resolved", 5, correlation_id=correlation,
        approval_id="apr-42", status="approved",
    )
    await _publish(
        bus, "task.created", 7, correlation_id=correlation, task_id="task-child",
        parent_task_id="task-root",
    )
    await _publish(
        bus, "agent.message", 8, correlation_id=correlation, task_id="task-child",
        agent_id="researcher", content=CONTENT_SENTINEL,
    )
    # First attempt died and was recorded, then recovery and a retry ran once.
    await _publish(
        bus, "task.failed", 9, correlation_id=correlation, task_id="task-root",
        error=f"{ERROR_SENTINEL} token=abc",
    )
    await _publish(
        bus, "task.recovered", 10, correlation_id=correlation, task_id="task-root",
        source="interruption", reason="recovered after interruption",
    )
    await _publish(
        bus, "task.retry", 11, correlation_id=correlation, task_id="task-root", attempt=1,
    )
    await _publish(
        bus, "task.completed", 12, correlation_id=correlation, task_id="task-root",
    )
    # The reply was delivered once; a replayed outbox row was suppressed.
    await _publish(
        bus, "gateway.sent", 13, correlation_id=correlation, idempotency_key=key,
        outbox_id=outbox, channel="telegram", target=PATH_SENTINEL,
    )
    await _publish(
        bus, "gateway.outbox.processed", 14, correlation_id=correlation,
        idempotency_key=key, outbox_id=outbox, channel="telegram",
    )
    await _publish(
        bus, "gateway.outbox.duplicate_suppressed", 15, correlation_id=correlation,
        idempotency_key=key, outbox_id=outbox, channel="telegram",
    )


async def test_one_task_traces_gateway_tools_child_recovery_and_delivery() -> None:
    bus = EventBus()
    await _seed_task(bus)
    await db.execute(
        "INSERT INTO model_usage(ts,provider,model,task_id,agent_id,input_tokens,"
        "output_tokens,latency_ms,cost,success,metadata) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (_at(6), "mock", "mock", "task-root", None, 10, 5, 12.0, 0.0, 1, "{}"),
    )
    usage_before = int((await db.fetchone("SELECT COUNT(*) AS n FROM model_usage"))["n"])
    events_before = int((await db.fetchone("SELECT COUNT(*) AS n FROM events"))["n"])

    # A restart: a fresh bus has no in-memory state, only durable events.
    restarted = EventBus()
    report = await restarted.trace("task-root")
    payload = json.dumps(report.model_dump())

    # One final outcome despite two terminal task events and a retry.
    assert report.final is not None
    assert (report.final.scope, report.final.id) == ("task", "task-root")
    assert report.final.status == "completed"
    assert report.final.terminal_events == 2
    assert report.final.attempts == 2
    assert len([o for o in report.outcomes if o.scope == "task" and o.id == "task-root"]) == 1
    failed = next(e for e in report.entries if e.topic == "task.failed")
    completed = next(e for e in report.entries if e.topic == "task.completed")
    assert failed.superseded is True and failed.outcome is None
    assert completed.superseded is False and completed.outcome == "completed"

    # The identifiers of every hop are correlated in one report.
    topics = {entry.topic for entry in report.entries}
    assert {
        "gateway.message", "run.started", "task.created", "tool.called",
        "approval.requested", "approval.resolved", "task.recovered",
        "gateway.outbox.processed",
    } <= topics
    assert {"task-root", "task-child"} <= set(report.ids["task"])
    assert report.ids["run"] == ["run-42"]
    assert report.ids["tool"] == ["call-42"]
    assert report.ids["approval"] == ["apr-42"]
    assert {"idem-42", "out-42"} <= set(report.ids["delivery"])
    assert report.counts["kind.recovery"] == 1

    # One billed delivery: the replay is a duplicate, never a second charge.
    assert len(report.deliveries) == 1
    delivery = report.deliveries[0]
    assert delivery.key == "idem-42"
    # Two receipt events (sent + outbox processed) are still one billed send.
    assert (delivery.receipts, delivery.duplicates, delivery.billed) == (2, 1, 1)
    assert report.counts["billed_deliveries"] == 1
    assert report.counts["duplicate_deliveries"] == 1
    assert report.counts["superseded_terminals"] == 1
    sent = next(e for e in report.entries if e.topic == "gateway.sent")
    processed = next(e for e in report.entries if e.topic == "gateway.outbox.processed")
    suppressed = next(
        e for e in report.entries if e.topic == "gateway.outbox.duplicate_suppressed"
    )
    assert (sent.duplicate, processed.duplicate, suppressed.duplicate) == (False, True, True)

    # Read-only: building a trace never writes usage/billing rows or extends
    # the events retention with a new trace store.
    usage_after = int((await db.fetchone("SELECT COUNT(*) AS n FROM model_usage"))["n"])
    events_after = int((await db.fetchone("SELECT COUNT(*) AS n FROM events"))["n"])
    assert usage_after == usage_before == 1
    assert events_after == events_before

    # No raw prompt, tool output, command, credential, error or personal path.
    for sentinel in SENTINELS:
        assert sentinel not in payload


async def test_trace_is_bounded_in_window_events_and_cardinality() -> None:
    bus = EventBus()
    old = Event(topic="task.completed", payload={"task_id": "old-task"},
               created_at=(BASE - timedelta(days=2)).isoformat())
    await bus.publish(old)
    for index in range(120):
        await _publish(
            bus, "tool.called", index / 100, correlation_id="bulk",
            task_id=f"task-{index}", call_id=f"call-{index}",
            approval_id=f"apr-{index}", duration_ms=1,
        )
    report = await bus.trace("bulk", max_events=5, max_ids=2, window_hours=24)

    assert len(report.entries) == 5
    assert report.truncated is True
    assert report.scanned <= EventBus._MAX_TRACE_SCAN
    assert all(len(values) <= 2 for values in report.ids.values())
    assert report.dropped.get("ids.task", 0) > 0
    assert "old-task" not in report.ids.get("task", [])  # outside the window
    stats = await bus.stats()
    assert stats["trace_builds"] == 1
    assert stats["trace_truncations"] == 1
    # Bounded output: five entries, two ids per dimension.
    assert len(json.dumps(report.model_dump())) < 20_000

    # Hostile arguments are clamped, never trusted or raised on.
    clamped = await bus.trace(
        "bulk", max_events=-5, max_scan="oops", max_ids=10**9, max_depth=0,
        window_hours=float("inf"),
    )
    assert len(clamped.entries) == 1
    assert clamped.truncated is True


async def test_trace_redacts_paths_secrets_and_unsafe_seed() -> None:
    bus = EventBus()
    seed = "sk-" + "a" * 24
    await _publish(
        bus, "tool.called", 0, correlation_id=seed,
        task_id=PATH_SENTINEL, approval_id="apr-safe",
        call_id="api_key:abcd1234",
    )
    report = await bus.trace(seed)
    payload = json.dumps(report.model_dump())

    assert report.seed == "<redacted>"
    assert report.ids["approval"] == ["apr-safe"]
    assert "task" not in report.ids  # the path-shaped task id was dropped
    assert "tool" not in report.ids  # the credential-shaped call id was dropped
    assert report.redacted_ids >= 2
    for sentinel in (seed, PATH_SENTINEL, "abcd1234"):
        assert sentinel not in payload


def test_trace_query_stays_under_the_legacy_sqlite_variable_limit() -> None:
    # SQLite before 3.32 allows 999 bound variables per statement; the
    # frontier cap must keep one trace query below that.
    values = [f"id-{index}" for index in range(EventBus._MAX_TRACE_FRONTIER)]
    _clause, params = _trace_match_sql(values)
    assert len(params) < 999


async def test_entry_id_cap_keeps_identity_fields_first() -> None:
    bus = EventBus()
    await _publish(
        bus, "tool.called", 0, correlation_id="corr-p", task_id="task-p",
        parent_task_id="task-root-p", run_id="run-p", call_id="call-p",
        approval_id="apr-p", agent_id="agent-p", schedule_id="sched-p",
        conversation_id="conv-p", admission_id="adm-p", incident_id="inc-p",
    )
    report = await bus.trace("task-p")
    ids = report.entries[0].ids

    assert len(ids) <= EventBus._MAX_TRACE_IDS_PER_ENTRY
    for field in ("task_id", "run_id", "call_id", "approval_id", "correlation_id"):
        assert field in ids


async def test_non_unique_context_ids_are_recorded_but_not_followed() -> None:
    bus = EventBus()
    shared = "conv-shared"
    await _publish(
        bus, "tool.called", 0, correlation_id="turn-a", task_id="task-a",
        conversation_id=shared, call_id="call-a",
    )
    await _publish(
        bus, "task.completed", 1, correlation_id="turn-a", task_id="task-a",
        conversation_id=shared,
    )
    # A second task in the same conversation must stay out of this trace.
    await _publish(
        bus, "task.completed", 2, correlation_id="turn-b", task_id="task-b",
        conversation_id=shared,
    )
    await _publish(
        bus, "gateway.sent", 3, correlation_id="turn-b", task_id="task-b",
        idempotency_key="key-b", channel="telegram",
    )
    report = await bus.trace("task-a")
    payload = json.dumps(report.model_dump())

    assert [outcome.id for outcome in report.outcomes] == ["task-a"]
    assert report.deliveries == []
    assert report.ids["task"] == ["task-a"]
    assert "task-b" not in payload and "key-b" not in payload
    # The conversation is still recorded, as a digest, without expanding it.
    assert len(report.ids["conversation"]) == 1
    assert report.ids["conversation"][0].startswith("sha256:")
    assert shared not in payload


async def test_target_bearing_ids_are_hashed_in_the_report() -> None:
    bus = EventBus()
    target_key = "telegram:987654321:77"
    sender = "wa-web:923001234567"
    await _publish(
        bus, "task.delivered", 0, correlation_id="turn-x", task_id="task-x",
        delivery_key=target_key, conversation_id=sender, channel="telegram",
    )
    report = await bus.trace("task-x")
    payload = json.dumps(report.model_dump())

    for raw in (target_key, "987654321", sender, "923001234567"):
        assert raw not in payload
    assert len(report.deliveries) == 1
    assert report.deliveries[0].key.startswith("sha256:")
    assert report.ids["conversation"][0].startswith("sha256:")


async def test_trace_tolerates_malformed_rows_and_unknown_seeds() -> None:
    bus = EventBus()
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,correlation_id,created_at) "
        "VALUES(?,?,?,?,?,?)",
        ("bad-row", "task.completed", "test", "not-json", "seed-9", _at(0)),
    )
    report = await bus.trace("seed-9")
    assert [entry.event_id for entry in report.entries] == ["bad-row"]
    assert report.outcomes == []  # no task_id survived the malformed payload
    assert report.truncated is False

    empty = await bus.trace("never-emitted")
    assert empty.entries == [] and empty.outcomes == [] and empty.final is None


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp() * 1000.0


async def test_tracing_enabled_vs_disabled_on_the_m01_timing_evidence() -> None:
    """The same turn, measured with and without the trace's approval records.

    Baseline telemetry (provider rounds + the tool span) is what M01 can see
    without tracing. The trace adds the approval request/resolution pair, so
    the parser attributes human wait separately instead of leaving it inside
    the tool span. Nothing is counted twice: the tool span shrinks by exactly
    the human wait the trace adds.
    """
    bus = EventBus()
    await _publish(
        bus, "tool.called", 6, correlation_id="turn-7", call_id="call-7",
        approval_id="apr-7", duration_ms=4_000, tool="shell",
    )
    await _publish(
        bus, "approval.requested", 3, correlation_id="turn-7", approval_id="apr-7",
    )
    await _publish(
        bus, "approval.resolved", 5, correlation_id="turn-7", approval_id="apr-7",
        status="approved",
    )
    report = await bus.trace("turn-7")
    tool = next(entry for entry in report.entries if entry.topic == "tool.called")
    requested = next(entry for entry in report.entries if entry.topic == "approval.requested")
    resolved = next(entry for entry in report.entries if entry.topic == "approval.resolved")

    turn_start = _epoch(_at(0))
    turn_end = _epoch(_at(10))
    tool_end = _epoch(tool.at)
    tool_start = tool_end - float(tool.duration_ms)
    baseline = [
        {"type": "turn", "start": turn_start, "end": turn_end},
        {"type": "provider_round", "start": _epoch(_at(0)), "end": _epoch(_at(2)), "round": 1},
        {"type": "provider_round", "start": _epoch(_at(8)), "end": _epoch(_at(10)), "round": 2},
        {"type": "tool_call", "call_id": tool.ids["call_id"], "tool": "shell",
         "start": tool_start, "end": tool_end, "round": 1, "approval_id": tool.ids["approval_id"]},
    ]
    traced = baseline + [{
        "type": "approval", "approval_id": requested.ids["approval_id"],
        "call_id": tool.ids["call_id"],
        "requested_at": _epoch(requested.at), "resolved_at": _epoch(resolved.at),
        "status": "approved",
    }]

    without = timing.analyze(baseline)
    with_trace = timing.analyze(traced)

    def ms(result, name):
        return result["categories"][name]["ms"]

    assert ms(without, "provider_wait") == ms(with_trace, "provider_wait") == 4_000
    assert ms(without, "human_wait") == 0
    assert ms(with_trace, "human_wait") == 2_000
    assert ms(without, "tool_exec") == 4_000
    assert ms(with_trace, "tool_exec") == 2_000
    # The human wait moved out of the tool span; it was not added on top.
    assert ms(without, "tool_exec") == ms(with_trace, "tool_exec") + ms(with_trace, "human_wait")
    for result in (without, with_trace):
        assert sum(item["ms"] for item in result["categories"].values()) == 10_000
    assert any("approval records" in item for item in without["missing_evidence"])
    assert not any("approval records" in item for item in with_trace["missing_evidence"])
    assert with_trace["warnings"] == []
