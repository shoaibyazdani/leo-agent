"""Async subagent delegation wakes the originating chat (issue #414).

The subagent twin of background-process completion (#412): agent_delegate
spawns and returns immediately, completion invokes the host handler exactly
once, and the app handler folds into a live turn or wakes a new one there.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from leo import db
from leo.core.app import LeoApp
from leo.tools import agent_tools


class _Registry:
    async def get(self, agent_id):
        return SimpleNamespace(id=agent_id, enabled=True)

    async def list(self, enabled_only=False):
        return []


class _Engine:
    def __init__(self, behaviour="ok"):
        self.behaviour = behaviour
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def delegate(self, objective, agent_id=None, context=None, verify=True):
        self.started.set()
        if self.behaviour == "hang":
            await self.release.wait()
        if self.behaviour == "boom":
            raise RuntimeError("worker exploded")
        # Real durable task row so _task_row/_runs read it back.
        await db.execute(
            "INSERT INTO tasks (id, objective, status, owner_agent, created_at, updated_at) "
            "VALUES (?, ?, 'completed', ?, '2026-12-22', '2026-12-22')",
            (f"task-async-{objective}", objective, agent_id or "general"),
        )
        return SimpleNamespace(
            task_id=f"task-async-{objective}", agent_id=agent_id or "general",
            success=True, output={"answer": objective}, error=None,
            evidence=[{"claim": "done"}],
        )


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    agent_tools.reset_delegations()
    yield SimpleNamespace(tmp_path=tmp_path)
    agent_tools.reset_delegations()


def _ctx(engine, handler=None, origin=None):
    services = {"agent_registry": _Registry(), "agent_engine": engine}
    if handler is not None:
        services["agent_completion"] = handler
    return {"services": services, "origin_context": origin or {}}


_ORIGIN = {"channel": "telegram", "target": "12345", "conversation_id": "conv-1"}


async def test_delegate_returns_immediately_and_completion_delivers_once(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    engine = _Engine("hang")
    started = await agent_tools.agent_delegate(
        {"objective": "Research X", "agent_id": "general"},
        _ctx(engine, handler, _ORIGIN),
    )
    # Returned while the subagent is still running: turn can end.
    assert started["async"] is True
    assert started["status"] == "running"
    assert started["completion_delivery"] == "origin_chat"
    delegation_id = started["delegation_id"]

    status = await agent_tools.agent_status(
        {"task_id": delegation_id}, _ctx(engine, handler, _ORIGIN))
    assert status["status"] == "running"
    result = await agent_tools.agent_result(
        {"task_id": delegation_id}, _ctx(engine, handler, _ORIGIN))
    assert result["ready"] is False

    engine.release.set()
    await asyncio.wait_for(done.wait(), timeout=10)
    await asyncio.sleep(0.05)
    assert len(calls) == 1
    payload = calls[0]
    assert payload["delegation_id"] == delegation_id
    assert payload["status"] == "completed"
    assert payload["success"] is True
    assert payload["output"] == {"answer": "Research X"}
    assert payload["origin"]["conversation_id"] == "conv-1"

    result = await agent_tools.agent_result(
        {"task_id": delegation_id}, _ctx(engine, handler, _ORIGIN))
    assert result["ready"] is True and result["success"] is True


async def test_failed_delegation_delivers_failure(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    started = await agent_tools.agent_delegate(
        {"objective": "Boom", "agent_id": "general"},
        _ctx(_Engine("boom"), handler, _ORIGIN),
    )
    assert started["status"] == "running"
    await asyncio.wait_for(done.wait(), timeout=10)
    assert calls[0]["status"] == "failed"
    assert "worker exploded" in calls[0]["error"]


async def test_cancel_delivers_cancelled_completion(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    engine = _Engine("hang")
    started = await agent_tools.agent_delegate(
        {"objective": "Long job", "agent_id": "general"},
        _ctx(engine, handler, _ORIGIN),
    )
    cancelled = await agent_tools.agent_cancel(
        {"delegation_id": started["delegation_id"]},
        _ctx(engine, handler, _ORIGIN),
    )
    assert cancelled["cancelled"] is True
    await asyncio.wait_for(done.wait(), timeout=10)
    assert calls[0]["status"] == "cancelled"
    # Second cancel is a no-op, no second delivery.
    again = await agent_tools.agent_cancel(
        {"delegation_id": started["delegation_id"]},
        _ctx(engine, handler, _ORIGIN),
    )
    assert again["cancelled"] is False
    await asyncio.sleep(0.05)
    assert len(calls) == 1


async def test_wait_true_and_no_origin_stay_synchronous(env):
    calls = []

    async def handler(payload):
        calls.append(payload)

    waited = await agent_tools.agent_delegate(
        {"objective": "Quick", "agent_id": "general", "wait": True},
        _ctx(_Engine(), handler, _ORIGIN),
    )
    assert waited["async"] is False and waited["success"] is True

    # No origin chat: nothing to wake, so run in-turn as before.
    await db.execute("DELETE FROM tasks WHERE id='task-async-Quick'")
    sync = await agent_tools.agent_delegate(
        {"objective": "Quick2", "agent_id": "general"},
        _ctx(_Engine(), handler, origin={}),
    )
    assert sync["async"] is False and sync["success"] is True
    assert calls == []


async def test_parallel_delegations_deliver_independently(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        if len(calls) == 2:
            done.set()

    engine = _Engine("hang")
    a = await agent_tools.agent_delegate(
        {"objective": "A", "agent_id": "general"}, _ctx(engine, handler, _ORIGIN))
    b = await agent_tools.agent_delegate(
        {"objective": "B", "agent_id": "general"}, _ctx(engine, handler, _ORIGIN))
    assert a["delegation_id"] != b["delegation_id"]
    engine.release.set()
    await asyncio.wait_for(done.wait(), timeout=10)
    assert {c["objective"] for c in calls} == {"A", "B"}


def _app_stub(*, live=False):
    app = object.__new__(LeoApp)
    app.asked, app.sent, app.folded = [], [], []

    async def ask(prompt, **kwargs):
        app.asked.append((prompt, kwargs))
        return {"content": "Subagent result delivered."}

    async def send(channel, target, content, **kwargs):
        app.sent.append((channel, target, content, kwargs))
        return {"success": True, "message_id": "m1"}

    async def turn_live(conversation_id):
        return live

    async def fold(conversation_id, text, **kwargs):
        app.folded.append((conversation_id, text, kwargs))
        return True

    app.ask = ask
    app.gateway = SimpleNamespace(adapters={"telegram": object()}, send=send)
    app._conversation_turn_live = turn_live
    app._fold_background_result = fold
    return app


_PAYLOAD = {
    "delegation_id": "deleg_abc", "objective": "Research X",
    "agent_id": "general", "status": "completed", "success": True,
    "task_id": "task-1", "output": {"answer": 42}, "error": None,
    "evidence": [], "runtime_seconds": 12.0,
    "origin": {"channel": "telegram", "target": "12345",
               "conversation_id": "conv-1", "thread_id": ""},
}


async def test_agent_completion_wakes_origin_chat():
    app = _app_stub(live=False)
    await app._agent_completed(dict(_PAYLOAD))
    assert app.folded == []
    prompt, kwargs = app.asked[0]
    assert "not a user message" in prompt
    assert "deleg_abc" in prompt and "Research X" in prompt
    assert kwargs["conversation_id"] == "conv-1"
    assert kwargs["turn"].principal == "automation:subagent"
    channel, target, content, send_kwargs = app.sent[0]
    assert (channel, target) == ("telegram", "12345")
    assert send_kwargs["idempotency_key"] == "agent-completion:deleg_abc"


async def test_agent_completion_folds_into_live_turn():
    app = _app_stub(live=True)
    await app._agent_completed(dict(_PAYLOAD))
    assert app.asked == [] and app.sent == []
    conversation_id, text, kwargs = app.folded[0]
    assert conversation_id == "conv-1"
    assert "completed" in text
    assert kwargs["deliver"]["address"] == "12345"
