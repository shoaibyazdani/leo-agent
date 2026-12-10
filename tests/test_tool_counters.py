"""Durable tool-call counters.

The executor keeps one upserted row per (tool, scope) in ``tool_counters`` so
totals survive a restart instead of resetting with the process. These tests
cover the increment, a restart (new store and new executor over the same
database), concurrent increments, failure counts, and the ``/metrics``
report.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import RiskLevel, ToolCall, ToolSpec
from leo.events import EventBus
from leo.security.permissions import PermissionManagerImpl
from leo.tools.counters import ToolCounterStore, durable_summary
from leo.tools.executor import ToolExecutorImpl
from leo.tools.registry import ToolRegistry


async def _echo(args: dict, ctx: dict):
    return {"result": "ok", "echo": args}


async def _boom(args: dict, ctx: dict):
    raise ValueError("handler exploded")


def _make_executor(*, counters: ToolCounterStore | None = None) -> SimpleNamespace:
    settings = Settings()
    events = EventBus()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="ok_tool", description="always succeeds", risk=RiskLevel.LOW,
            input_schema={"type": "object", "properties": {}},
        ),
        _echo,
    )
    registry.register(
        ToolSpec(
            name="bad_tool", description="always raises", risk=RiskLevel.LOW,
            input_schema={"type": "object", "properties": {}},
        ),
        _boom,
    )
    executor = ToolExecutorImpl(
        registry, permissions, events, settings, counters=counters
    )
    return SimpleNamespace(executor=executor, registry=registry, settings=settings)


async def _call(env, name: str, *, actor: str = "assistant") -> Any:
    return await env.executor.execute(ToolCall(name=name, arguments={}, actor=actor))


async def test_a_call_increments_the_durable_counter() -> None:
    env = _make_executor()
    result = await _call(env, "ok_tool", actor="alice")
    assert result.success

    row = await db.fetchone(
        "SELECT calls, successes, failures FROM tool_counters WHERE tool=? AND scope=?",
        ("ok_tool", "alice"),
    )
    assert row is not None
    assert (row["calls"], row["successes"], row["failures"]) == (1, 1, 0)
    # The cache agrees with what was written.
    snapshot = env.executor.counters.snapshot()
    assert snapshot["durable"]["totals"] == {"calls": 1, "successes": 1, "failures": 0}


async def test_a_restart_reads_the_persisted_totals() -> None:
    first = _make_executor()
    for _ in range(3):
        await _call(first, "ok_tool", actor="alice")
    await _call(first, "bad_tool", actor="alice")

    # A "restarted" process: a fresh store and executor over the same database.
    second = _make_executor(counters=ToolCounterStore())
    assert second.executor.counters.snapshot()["durable"]["totals"]["calls"] == 0, (
        "precondition: an unhydrated store starts empty"
    )
    await second.executor.counters.hydrate()
    snapshot = second.executor.counters.snapshot()
    assert snapshot["durable"]["hydrated"] is True
    assert snapshot["durable"]["totals"] == {
        "calls": 4, "successes": 3, "failures": 1,
    }
    assert snapshot["durable"]["by_tool"]["ok_tool"]["calls"] == 3
    # Process state is never restored by hydration.
    assert snapshot["process"]["totals"]["calls"] == 0

    # New calls continue from the persisted totals.
    await _call(second, "ok_tool", actor="alice")
    fresh = await durable_summary()
    assert fresh["totals"]["calls"] == 5


async def test_concurrent_increments_are_not_lost() -> None:
    env = _make_executor()
    await asyncio.gather(*(_call(env, "ok_tool", actor="alice") for _ in range(20)))

    row = await db.fetchone(
        "SELECT calls, successes FROM tool_counters WHERE tool=? AND scope=?",
        ("ok_tool", "alice"),
    )
    assert (row["calls"], row["successes"]) == (20, 20)


async def test_failures_are_counted_separately() -> None:
    env = _make_executor()
    await _call(env, "ok_tool")
    failed = await _call(env, "bad_tool")
    assert not failed.success

    row = await db.fetchone(
        "SELECT calls, successes, failures FROM tool_counters "
        "WHERE tool=? AND scope=?",
        ("bad_tool", "assistant"),
    )
    assert (row["calls"], row["successes"], row["failures"]) == (1, 0, 1)
    # Different tools and scopes are separate rows, not one shared bucket.
    ok_row = await db.fetchone(
        "SELECT calls FROM tool_counters WHERE tool=?", ("ok_tool",)
    )
    assert ok_row["calls"] == 1


async def test_an_unknown_scope_is_bucketed_as_anonymous() -> None:
    env = _make_executor()
    call = ToolCall(name="ok_tool", arguments={}, actor="")
    await env.executor.execute(call)
    row = await db.fetchone(
        "SELECT calls FROM tool_counters WHERE tool=? AND scope=?",
        ("ok_tool", "anonymous"),
    )
    assert row["calls"] == 1


async def test_metrics_reports_durable_totals_across_restarts() -> None:
    from leo.core import LeoApp

    first = _make_executor()
    await _call(first, "ok_tool", actor="alice")
    await _call(first, "bad_tool", actor="alice")

    # A fresh app object stands in for the restarted process. ``metrics()``
    # reads SQLite directly, so it needs neither initialization nor hydration.
    app = LeoApp.__new__(LeoApp)
    app.settings = Settings()
    report = await app.metrics()
    assert report["tool_counters"]["totals"] == {
        "calls": 2, "successes": 1, "failures": 1,
    }
    assert report["tool_counters"]["by_tool"]["bad_tool"]["failures"] == 1
    assert report["tool_counters"]["by_scope"]["alice"]["calls"] == 2
    # The per-call audit rows stay a separate, windowed section.
    assert {row["tool"] for row in report["tool_calls"]} == {"ok_tool", "bad_tool"}


async def test_a_counter_write_failure_never_fails_the_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _make_executor()
    real_execute = db.execute

    async def broken_execute(sql: str, params=()):
        # Only the counter write fails; the audit trail and permissions still
        # work, so a failed call would be the counter's fault, not the tool's.
        if "tool_counters" in sql:
            raise RuntimeError("disk is on fire")
        return await real_execute(sql, params)

    monkeypatch.setattr(db, "execute", broken_execute)
    result = await _call(env, "ok_tool")
    assert result.success, "telemetry must not fail the call it describes"
    # The process tally is still truthful even though the write failed.
    assert env.executor.counters.snapshot()["process"]["totals"]["calls"] == 1
