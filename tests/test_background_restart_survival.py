"""Restart survival for background work (issue #416).

Spawn, simulate LEO dying (in-memory tables/handlers gone), then run the
startup recovery pass: exactly one completion/interrupted report in the
originating chat, real exit code/log when the process finished during
downtime, no duplicates across two restarts, no resurrection of
cancelled work, no claiming a reused pid.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from types import SimpleNamespace

import pytest

from leo import background_work, db
from leo.config import Settings
from leo.core.app import LeoApp
from leo.tools import agent_tools, process_tools

ORIGIN = {"channel": "telegram", "target": "12345",
          "conversation_id": "conv-1", "thread_id": ""}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    process_tools.reset_process_table()
    agent_tools.reset_delegations()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    yield SimpleNamespace(tmp_path=tmp_path, settings=settings)
    process_tools.reset_process_table()
    agent_tools.reset_delegations()


def _ctx(env, handler=None):
    services = {}
    if handler is not None:
        services["process_completion"] = handler
        services["agent_completion"] = handler
    return {"settings": env.settings, "workdir": str(env.tmp_path),
            "services": services, "origin_context": dict(ORIGIN)}


def _app_stub():
    app = object.__new__(LeoApp)
    app.asked, app.sent = [], []

    async def ask(prompt, **kwargs):
        app.asked.append((prompt, kwargs))
        return {"content": "Delivered."}

    async def send(channel, target, content, **kwargs):
        app.sent.append((channel, target, content, kwargs))
        return {"success": True, "message_id": "m1"}

    async def turn_live(conversation_id):
        return False

    app.ask = ask
    app.gateway = SimpleNamespace(adapters={"telegram": object()}, send=send)
    app._conversation_turn_live = turn_live
    return app


async def _wait_exit_file(process_id, env):
    row = await background_work.get(process_id)
    for _ in range(200):
        if background_work.read_exit_code(row["exit_path"]) is not None:
            return row
        await asyncio.sleep(0.05)
    raise AssertionError("exit file never appeared")


async def test_process_finished_during_downtime_delivers_real_exit_once(env):
    # Handler that never runs = LEO died before delivery.
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"print('render-done'); "
                    f"import sys; sys.exit(3)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    # No handler: poll-only in the old world; origin still recorded.
    await _wait_exit_file(started["process_id"], env)
    process_tools.reset_process_table()  # restart: memory gone

    app = _app_stub()
    assert await app._recover_background_work() == 1
    prompt, kwargs = app.asked[0]
    assert "exited with code 3" in prompt
    assert "render-done" in prompt
    assert kwargs["conversation_id"] == "conv-1"
    assert kwargs["turn"].principal == "automation:background-process"
    assert app.sent[0][3]["idempotency_key"] == \
        f"process-completion:{started['process_id']}"
    # Second restart: nothing redelivered.
    assert await app._recover_background_work() == 0
    assert len(app.asked) == 1


async def test_process_killed_during_downtime_reports_interrupted(env):
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    row = await background_work.get(started["process_id"])
    # LEO dies first: watcher/reader gone, then the process group is killed
    # (deploy/cgroup teardown), so no exit file is ever written.
    table = process_tools._table(_ctx(env))
    handle = table.get(started["process_id"])
    handle.watcher.cancel()
    handle.reader.cancel()
    await asyncio.sleep(0.1)
    os.killpg(row["pgid"], signal.SIGKILL)
    await asyncio.sleep(0.3)
    process_tools.reset_process_table()

    app = _app_stub()
    assert await app._recover_background_work() == 1
    prompt, _ = app.asked[0]
    assert "interrupted by a LEO restart" in prompt
    assert "do not claim success" in prompt
    assert await app._recover_background_work() == 0


async def test_live_process_reattaches_and_delivers_at_exit(env):
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(1); "
                    f"print('late-done')\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    process_tools.reset_process_table()  # restart while still running
    app = _app_stub()
    assert await app._recover_background_work() == 0  # reattached, not yet
    for _ in range(200):
        if app.asked:
            break
        await asyncio.sleep(0.05)
    assert len(app.asked) == 1
    assert "finished successfully" in app.asked[0][0]
    assert "late-done" in app.asked[0][0]
    assert await app._recover_background_work() == 0


async def test_reused_pid_is_never_claimed(env):
    # Row points at this test process with a bogus identity: recovery must
    # report interrupted, not reattach to a foreign process.
    await background_work.record_start(
        work_id="proc_reused", kind="process", origin=dict(ORIGIN),
        summary="sleep 60", pid=os.getpid(), pgid=os.getpid(),
        log_path=str(env.tmp_path / "x.log"),
        exit_path=str(env.tmp_path / "x.exit"),
    )
    await db.execute(
        "UPDATE background_work SET proc_start='1', cmdline_digest='bogus'"
        " WHERE id='proc_reused'")
    app = _app_stub()
    assert await app._recover_background_work() == 1
    assert "interrupted" in app.asked[0][0]


class _Registry:
    async def get(self, agent_id):
        return SimpleNamespace(id=agent_id, enabled=True)

    async def list(self, enabled_only=False):
        return []


class _HangEngine:
    def __init__(self):
        self.release = asyncio.Event()

    async def delegate(self, objective, agent_id=None, context=None, verify=True):
        await self.release.wait()
        raise AssertionError("unreachable in restart test")


async def test_delegation_interrupted_by_restart_reports_once(env):
    engine = _HangEngine()
    ctx = {"services": {"agent_registry": _Registry(),
                        "agent_engine": engine,
                        "agent_completion": lambda payload: asyncio.sleep(0)},
           "origin_context": dict(ORIGIN)}
    started = await agent_tools.agent_delegate(
        {"objective": "Research X", "agent_id": "general"}, ctx)
    delegation_id = started["delegation_id"]
    # Simulate restart: in-memory delegation gone, runner task killed
    # without delivery (cancel the underlying task and swallow handler).
    record = agent_tools._DELEGATIONS.pop(delegation_id)
    record["handler"] = None
    record["notified"] = True  # dead process delivers nothing
    record["task"].cancel()
    await asyncio.sleep(0.1)
    await db.execute(
        "UPDATE background_work SET status='running',"
        " delivery_state='pending', claimed_at=NULL WHERE id=?",
        (delegation_id,))

    app = _app_stub()
    assert await app._recover_background_work() == 1
    prompt, kwargs = app.asked[0]
    assert "interrupted" in prompt
    assert "Research X" in prompt
    assert "not been replayed" in prompt
    assert kwargs["turn"].principal == "automation:subagent"
    assert await app._recover_background_work() == 0
    # Status remains readable after restart.
    status = await agent_tools.agent_status(
        {"task_id": delegation_id}, ctx)
    assert status["status"] == "interrupted" and status["durable"] is True


async def test_cancelled_delegation_not_resurrected(env):
    await background_work.record_start(
        work_id="deleg_cancel", kind="agent", origin=dict(ORIGIN),
        summary="Do not redo",
        payload={"objective": "Do not redo", "agent_id": "general"})
    ctx = {"services": {"agent_registry": _Registry(),
                        "agent_engine": _HangEngine()},
           "origin_context": dict(ORIGIN)}
    cancelled = await agent_tools.agent_cancel(
        {"delegation_id": "deleg_cancel"}, ctx)
    assert cancelled["cancelled"] is True
    app = _app_stub()
    assert await app._recover_background_work() == 1
    assert "cancelled" in app.asked[0][0]
    assert await app._recover_background_work() == 0


async def test_terminal_delegation_undelivered_recovers_result(env):
    payload = {
        "delegation_id": "deleg_done", "objective": "Research Y",
        "agent_id": "general", "status": "completed", "success": True,
        "task_id": "task-9", "output": {"answer": 42}, "error": None,
        "evidence": [], "runtime_seconds": 5.0, "origin": dict(ORIGIN),
    }
    await background_work.record_start(
        work_id="deleg_done", kind="agent", origin=dict(ORIGIN),
        summary="Research Y", payload={"objective": "Research Y"})
    await background_work.record_terminal("deleg_done", "completed", payload)
    app = _app_stub()
    assert await app._recover_background_work() == 1
    assert "42" in app.asked[0][0]
    assert await app._recover_background_work() == 0
    # Process status list exposes durable work.
    listing = await process_tools.process_status({}, _ctx(env))
    ids = {row["id"] for row in listing["background_work"]}
    assert "deleg_done" in ids
