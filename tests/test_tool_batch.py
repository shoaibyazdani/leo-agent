"""Executor-level tests for bounded tool batching (M09).

The contract under test: only calls that are explicitly marked independent
AND provably read-only overlap, at most ``max_parallel_reads`` at a time.
Everything else is a barrier, so write-after-read ordering, dependencies and
approval-bound calls stay serialized. Overlap is proven with barriers and
counters, never with sleeps alone; the one timing test compares the batch's
elapsed wall time with the summed per-call durations.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import RiskLevel, ToolCall, ToolSpec
from leo.events import EventBus
from leo.security.permissions import ApprovalRequired, PermissionManagerImpl
from leo.tools import ToolExecutorImpl, ToolRegistry


def _register(env, name: str, risk: RiskLevel, handler, **extra) -> ToolSpec:
    spec = ToolSpec(
        name=name,
        description=f"test tool {name}",
        risk=risk,
        input_schema={"type": "object", "properties": {}, "additionalProperties": True},
        **extra,
    )
    env.registry.register(spec, handler)
    return spec


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    events = EventBus()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()
    executor = ToolExecutorImpl(registry, permissions, events, settings)
    return SimpleNamespace(
        tmp_path=tmp_path, settings=settings, events=events,
        permissions=permissions, registry=registry, executor=executor,
    )


def _call(call_id: str, name: str, arguments: dict | None = None) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments or {})


def _ids(calls) -> list[str]:
    return [call.id for call in calls]


# ---------------------------------------------------------------------------
# Bounded overlap, proven with a barrier
# ---------------------------------------------------------------------------
async def test_barrier_proves_reads_overlap_only_up_to_the_bound(env):
    limit = 2
    barrier = asyncio.Barrier(limit)
    active = 0
    peak = 0
    finished: list[str] = []

    async def handler(args, ctx):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            # Exactly `limit` calls must be in flight for the barrier to open.
            # With unbounded fan-out more calls would be active at once, and
            # with serialization the first would wait here alone and time out.
            await asyncio.wait_for(barrier.wait(), timeout=2)
            finished.append(str(args["tag"]))
            return {"tag": args["tag"]}
        finally:
            active -= 1

    _register(env, "read_tool", RiskLevel.LOW, handler, permissions=["file:read"])
    calls = [_call(f"r{index}", "read_tool", {"tag": f"r{index}"}) for index in range(6)]

    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=limit
    )

    assert peak == limit
    assert sorted(finished) == _ids(calls)
    assert [slot.success for slot in slots] == [True] * len(calls)
    # Ordered slots: each result stays paired with its own call.
    assert [slot.call_id for slot in slots] == _ids(calls)


async def test_unmarked_or_not_read_only_calls_do_not_overlap(env):
    active = 0
    peak = 0
    order: list[str] = []

    async def handler(args, ctx):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append(f"start:{ctx['call_id']}")
        try:
            await asyncio.sleep(0.02)
            order.append(f"end:{ctx['call_id']}")
            return "ok"
        finally:
            active -= 1

    _register(env, "read_tool", RiskLevel.LOW, handler, permissions=["file:read"])
    _register(env, "writer_tool", RiskLevel.LOW, handler, permissions=["file:write"])
    _register(env, "medium_tool", RiskLevel.MEDIUM, handler)
    calls = [
        _call("read-a", "read_tool"),
        _call("writer", "writer_tool"),
        _call("unmarked", "read_tool"),
        _call("medium", "medium_tool"),
        _call("read-b", "read_tool"),
    ]

    slots = await env.executor.execute_batch(
        # Everything is marked independent: eligibility still refuses the
        # writer, the MEDIUM call and the unmarked read.
        calls, independent=_ids(calls), max_parallel_reads=4
    )

    assert peak == 1
    assert order == [
        "start:read-a", "end:read-a",
        "start:writer", "end:writer",
        "start:unmarked", "end:unmarked",
        "start:medium", "end:medium",
        "start:read-b", "end:read-b",
    ]
    assert [slot.success for slot in slots] == [True] * len(calls)


async def test_mcp_and_permissionless_tools_never_overlap(env):
    """Empty permissions are not read-only proof; opaque MCP tools stay barriers."""
    active = {"mcp": 0, "utility": 0, "read": 0}
    peak = {"mcp": 0, "utility": 0, "read": 0}

    def make(kind: str):
        async def handler(args, ctx):
            active[kind] += 1
            peak[kind] = max(peak[kind], active[kind])
            try:
                await asyncio.sleep(0.02)
                return kind
            finally:
                active[kind] -= 1
        return handler

    # MCP tools are registered with category "mcp", no permissions and a risk
    # taken from the server config (which may be LOW).
    _register(env, "mcp_remote", RiskLevel.LOW, make("mcp"), category="mcp")
    _register(env, "utility", RiskLevel.LOW, make("utility"))  # no permissions
    _register(env, "read_tool", RiskLevel.LOW, make("read"),
              permissions=["file:read"])
    calls = [
        _call("mcp-a", "mcp_remote"), _call("mcp-b", "mcp_remote"),
        _call("util-a", "utility"), _call("util-b", "utility"),
        _call("read-a", "read_tool"), _call("read-b", "read_tool"),
    ]

    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=4
    )

    # Only the two declared-read calls overlap; MCP and permissionless tools
    # are serialized (a false negative, never a false positive).
    assert peak == {"mcp": 1, "utility": 1, "read": 2}
    assert [slot.success for slot in slots] == [True] * len(calls)


# ---------------------------------------------------------------------------
# Ordering: a write waits for earlier reads; a later read waits for the write
# ---------------------------------------------------------------------------
async def test_write_after_read_and_read_after_write(env):
    order: list[tuple[str, str]] = []

    async def handler(args, ctx):
        name = str(args["name"])
        order.append((name, "start"))
        await asyncio.sleep(0)
        order.append((name, "end"))
        return name

    _register(env, "read_tool", RiskLevel.LOW, handler, permissions=["file:read"])
    _register(env, "writer_tool", RiskLevel.LOW, handler, permissions=["file:write"])
    calls = [
        _call("read-1", "read_tool", {"name": "read-1"}),
        _call("read-2", "read_tool", {"name": "read-2"}),
        _call("write", "writer_tool", {"name": "write"}),
        _call("read-3", "read_tool", {"name": "read-3"}),
    ]

    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=2
    )

    starts = {name: [kind for item, kind in order if item == name] for name in
              ("read-1", "read-2", "write", "read-3")}
    write_start = next(i for i, item in enumerate(order) if item == ("write", "start"))
    write_end = next(i for i, item in enumerate(order) if item == ("write", "end"))
    for read in ("read-1", "read-2"):
        read_end = next(i for i, item in enumerate(order) if item == (read, "end"))
        assert read_end < write_start
        assert starts[read] == ["start", "end"]
    read_3_start = next(i for i, item in enumerate(order) if item == ("read-3", "start"))
    assert write_end < read_3_start
    assert [slot.output for slot in slots] == ["read-1", "read-2", "write", "read-3"]


# ---------------------------------------------------------------------------
# Slow failure: one call fails late, its siblings and later calls still run
# ---------------------------------------------------------------------------
async def test_slow_failure_keeps_siblings_and_later_calls(env):
    fast_done = asyncio.Event()
    later_ran: list[str] = []

    async def slow_fail(args, ctx):
        await asyncio.wait_for(fast_done.wait(), timeout=2)
        raise RuntimeError("slow boom")

    async def fast(args, ctx):
        fast_done.set()
        return "fast"

    async def soft_fail(args, ctx):
        return {"success": False, "error": "handler says no"}

    async def later(args, ctx):
        later_ran.append("later")
        return "later"

    _register(env, "slow_fail", RiskLevel.LOW, slow_fail, permissions=["file:read"])
    _register(env, "fast_read", RiskLevel.LOW, fast, permissions=["file:read"])
    _register(env, "soft_fail", RiskLevel.LOW, soft_fail, permissions=["file:read"])
    _register(env, "later_tool", RiskLevel.MEDIUM, later)
    calls = [
        _call("slow", "slow_fail"),
        _call("fast", "fast_read"),
        _call("soft", "soft_fail"),
        _call("later", "later_tool"),
    ]

    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=4
    )

    assert slots[0].success is False and slots[0].decision == "error"
    assert "slow boom" in (slots[0].error or "")
    assert slots[1].success and slots[1].output == "fast"
    assert slots[2].success is False and "handler says no" in (slots[2].error or "")
    assert slots[3].success and slots[3].output == "later"
    assert later_ran == ["later"]


# ---------------------------------------------------------------------------
# Stop mid-batch: in-flight calls unwind, queued calls never start
# ---------------------------------------------------------------------------
async def test_stop_mid_batch_cancels_children_and_unwinds(env):
    started: list[str] = []
    completed: list[str] = []
    unwound: list[str] = []
    release = asyncio.Event()
    fast_done = asyncio.Event()

    async def handler(args, ctx):
        tag = str(args["tag"])
        started.append(tag)
        try:
            if tag == "fast":
                completed.append(tag)
                return tag
            await release.wait()
            return tag
        finally:
            if tag == "fast":
                fast_done.set()
            else:
                unwound.append(tag)

    _register(env, "read_tool", RiskLevel.LOW, handler, permissions=["file:read"])
    calls = [
        _call("fast", "read_tool", {"tag": "fast"}),
        _call("slow-1", "read_tool", {"tag": "slow-1"}),
        _call("slow-2", "read_tool", {"tag": "slow-2"}),
        _call("slow-3", "read_tool", {"tag": "slow-3"}),
    ]

    task = asyncio.create_task(
        env.executor.execute_batch(calls, independent=_ids(calls), max_parallel_reads=2)
    )
    for _ in range(100):
        if fast_done.is_set() and {"slow-1", "slow-2"} <= set(started):
            break
        await asyncio.sleep(0.005)
    assert fast_done.is_set()
    # Two slots were in use: slow-1 and slow-2 hold them, slow-3 is queued.
    assert {"slow-1", "slow-2"} <= set(started) and "slow-3" not in started
    assert completed == ["fast"]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert set(unwound) == {"slow-1", "slow-2"}
    assert "slow-3" not in started
    # The batch task itself is settled and every handler it started unwound.
    assert task.done()


# ---------------------------------------------------------------------------
# Mixed permission batch: approvals and denials serialize, reads still run
# ---------------------------------------------------------------------------
async def test_mixed_permission_batch(env):
    env.settings.security.allow_medium_risk = False
    ran: list[str] = []

    async def read(args, ctx):
        ran.append("read")
        return "read"

    async def mutate(args, ctx):  # pragma: no cover - must never be dispatched
        ran.append("mutate")
        return "mutate"

    _register(env, "read_tool", RiskLevel.LOW, read, permissions=["file:read"])
    _register(env, "high_tool", RiskLevel.HIGH, mutate, permissions=["file:write"])
    _register(env, "medium_tool", RiskLevel.MEDIUM, mutate)
    _register(env, "scoped_tool", RiskLevel.LOW, mutate, permissions=["file:read"])
    calls = [
        _call("read-1", "read_tool"),
        _call("high", "high_tool", {"path": str(env.tmp_path / "x.txt")}),
        _call("read-2", "read_tool"),
        _call("medium", "medium_tool"),
        _call("scoped", "scoped_tool"),
        _call("read-3", "read_tool"),
    ]

    slots = await env.executor.execute_batch(
        calls,
        independent=_ids(calls),
        max_parallel_reads=4,
        scope=frozenset({"read_tool", "high_tool", "medium_tool"}),
    )

    assert [slots[index].output for index in (0, 2, 5)] == ["read", "read", "read"]
    assert isinstance(slots[1], ApprovalRequired)
    assert slots[3].success is False and slots[3].decision == "denied"
    assert slots[4].success is False and slots[4].decision == "out_of_scope"
    # Nothing unauthorized reached a handler.
    assert ran == ["read", "read", "read"]
    rows = await db.fetchall("SELECT status, action FROM approvals")
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert rows[0]["action"] == "tool:high_tool"


# ---------------------------------------------------------------------------
# Timeouts stay per call
# ---------------------------------------------------------------------------
async def test_timeout_is_per_call_not_per_batch(env):
    async def slow(args, ctx):
        await asyncio.sleep(0.3)
        return "too late"

    async def fast(args, ctx):
        return "fast"

    _register(env, "slow_read", RiskLevel.LOW, slow, permissions=["file:read"],
              timeout_seconds=0.01)
    _register(env, "fast_read", RiskLevel.LOW, fast, permissions=["file:read"])
    calls = [_call("slow", "slow_read"), _call("fast", "fast_read")]

    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=2
    )

    assert slots[0].decision == "timeout" and slots[0].success is False
    assert slots[1].success and slots[1].output == "fast"


# ---------------------------------------------------------------------------
# Elapsed wall time versus summed call durations
# ---------------------------------------------------------------------------
async def test_elapsed_time_is_below_summed_call_durations(env):
    per_call_seconds = 0.03

    async def handler(args, ctx):
        await asyncio.sleep(per_call_seconds)
        return "ok"

    _register(env, "read_tool", RiskLevel.LOW, handler, permissions=["file:read"])
    calls = [_call(f"r{index}", "read_tool") for index in range(8)]

    started = time.perf_counter()
    slots = await env.executor.execute_batch(
        calls, independent=_ids(calls), max_parallel_reads=4
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    summed_ms = sum(slot.duration_ms for slot in slots)
    # 8 calls at 4 in flight is two waves: the wall span is about half the
    # summed durations, never less than one wave. Generous margins keep this
    # honest without depending on scheduler jitter.
    assert all(slot.success for slot in slots)
    assert elapsed_ms < summed_ms * 0.75, (elapsed_ms, summed_ms)
    assert elapsed_ms >= per_call_seconds * 1000.0, (elapsed_ms, summed_ms)
