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


async def test_process_stop_after_restart_actually_stops_and_delivers_once(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    row = await background_work.get(started["process_id"])
    pid = row["pid"]
    assert background_work.pid_alive(pid)
    process_tools.reset_process_table()  # restart: only the durable row

    stopped = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler))
    assert stopped["stopped"] is True
    assert stopped["state"] == "exited"
    assert stopped["exit_code"] not in (0, None)
    for _ in range(100):
        if not background_work.pid_alive(pid):
            break
        await asyncio.sleep(0.05)
    assert not background_work.pid_alive(pid)
    await asyncio.wait_for(done.wait(), timeout=10)
    assert len(calls) == 1
    assert calls[0]["process_id"] == started["process_id"]
    # Recovery afterwards delivers nothing a second time.
    app = _app_stub()
    assert await app._recover_background_work() == 0
    # Stopping again is an honest no-op.
    again = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler))
    assert again["stopped"] is False
    assert len(calls) == 1


async def test_spawn_validation_against_target_cwd_and_env(env):
    sub = env.tmp_path / "sub"
    sub.mkdir()
    script = sub / "hello.sh"
    script.write_text("#!/bin/sh\necho from-script\n")
    script.chmod(0o755)
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    # ./script resolves against the requested cwd, not LEO's cwd.
    started = await process_tools.process_start(
        {"command": "./hello.sh", "cwd": str(sub)}, _ctx(env, handler))
    await asyncio.wait_for(done.wait(), timeout=10)
    assert calls[0]["exit_code"] == 0
    assert "from-script" in calls[0]["log_tail"]

    # Relative PATH entries also resolve against the target cwd.
    bin_dir = sub / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "mytool"
    tool.write_text("#!/bin/sh\necho from-path\n")
    tool.chmod(0o755)
    calls.clear()
    done.clear()
    await process_tools.process_start(
        {"command": "mytool", "cwd": str(sub),
         "env": {"PATH": "bin:/usr/bin:/bin"}},
        _ctx(env, handler))
    await asyncio.wait_for(done.wait(), timeout=10)
    assert "from-path" in calls[0]["log_tail"]

    # An empty PATH entry means the target cwd, not LEO's cwd.
    calls.clear()
    done.clear()
    await process_tools.process_start(
        {"command": "hello.sh", "cwd": str(sub),
         "env": {"PATH": ":/usr/bin:/bin"}},
        _ctx(env, handler))
    await asyncio.wait_for(done.wait(), timeout=10)
    assert "from-script" in calls[0]["log_tail"]

    # Non-executable file: refused to the caller, no fake completion.
    plain = sub / "plain.sh"
    plain.write_text("#!/bin/sh\necho nope\n")
    plain.chmod(0o644)
    calls.clear()
    with pytest.raises(PermissionError, match="not executable"):
        await process_tools.process_start(
            {"command": "./plain.sh", "cwd": str(sub)}, _ctx(env, handler))
    with pytest.raises(FileNotFoundError, match="command not found"):
        await process_tools.process_start(
            {"command": "./missing.sh", "cwd": str(sub)}, _ctx(env, handler))
    await asyncio.sleep(0.2)
    assert calls == []


async def test_wrapper_spawn_failure_surfaces_to_caller(env):
    # Executable file whose interpreter does not exist: validation
    # passes, the wrapper's Popen fails, and the caller must hear it.
    bad = env.tmp_path / "bad.sh"
    bad.write_text("#!/nonexistent/interpreter-xyz\necho nope\n")
    bad.chmod(0o755)
    calls = []

    async def handler(payload):
        calls.append(payload)

    with pytest.raises((FileNotFoundError, PermissionError, OSError)):
        await process_tools.process_start(
            {"command": "./bad.sh", "cwd": str(env.tmp_path)},
            _ctx(env, handler))
    await asyncio.sleep(0.2)
    assert calls == []
    # The row is closed out, so recovery does not announce it later.
    app = _app_stub()
    assert await app._recover_background_work() == 0
    assert app.asked == []


async def test_identity_unavailable_live_wrapper_not_consumed(env, monkeypatch):
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(1); "
                    f"print('still-alive')\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    process_tools.reset_process_table()
    # Simulate a platform where identity cannot be verified.
    monkeypatch.setattr(background_work, "proc_identity", lambda pid: None)
    app = _app_stub()
    assert await app._recover_background_work() == 0
    assert app.asked == []  # not consumed as interrupted
    for _ in range(200):
        if app.asked:
            break
        await asyncio.sleep(0.05)
    assert len(app.asked) == 1
    assert "finished successfully" in app.asked[0][0]
    assert "still-alive" in app.asked[0][0]
    assert await app._recover_background_work() == 0


async def test_claim_heartbeat_prevents_reclaim_during_long_handler(
        env, monkeypatch):
    monkeypatch.setattr(background_work, "CLAIM_STALE_SECONDS", 0.3)
    await background_work.record_start(
        work_id="proc_slow_wake", kind="process", origin=dict(ORIGIN),
        summary="slow")
    second_claims = []

    async def slow_handler(payload):
        await asyncio.sleep(0.8)
        second_claims.append(
            await background_work.claim_delivery("proc_slow_wake"))

    assert await background_work.deliver_once(
        "proc_slow_wake", slow_handler, {"process_id": "proc_slow_wake"})
    assert second_claims == [False]


async def test_prune_delivered_removes_old_rows_and_files(env):
    log_path = env.tmp_path / "old.log"
    exit_path = env.tmp_path / "old.exit"
    log_path.write_text("old output")
    exit_path.write_text("0")
    await background_work.record_start(
        work_id="proc_old", kind="process", origin=dict(ORIGIN),
        summary="old", log_path=str(log_path), exit_path=str(exit_path))
    await background_work.finish_delivery("proc_old", True)
    await db.execute(
        "UPDATE background_work SET updated_at='2020-01-01T00:00:00+00:00'"
        " WHERE id='proc_old'")
    assert await background_work.prune_delivered() == 1
    assert await background_work.get("proc_old") is None
    assert not log_path.exists() and not exit_path.exists()


async def test_chatty_process_log_file_is_bounded(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"print('x' * 1200000); "
                    f"print('TAIL-MARKER')\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler),
    )
    await asyncio.wait_for(done.wait(), timeout=20)
    row = await background_work.get(started["process_id"])
    size = os.path.getsize(row["log_path"])
    assert size <= 1_100_000, size
    assert "TAIL-MARKER" in calls[0]["log_tail"]


async def test_paced_chatty_completion_keeps_final_tail(env):
    # Paced output lets the drain reader keep up with the wrapper, so
    # its byte offset passes the rotation point: when the wrapper
    # truncates the log to its last 256 KB past 1 MB, a stale offset
    # would read empty forever and lose the final output.
    script = env.tmp_path / "chatty.py"
    script.write_text(
        "import sys, time\n"
        "for i in range(12):\n"
        "    sys.stdout.write('x' * 100000 + '\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.1)\n"
        "print('TAIL-MARKER', flush=True)\n")
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    started = await process_tools.process_start(
        {"command": f"{sys.executable} {script}",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler),
    )
    await asyncio.wait_for(done.wait(), timeout=30)
    assert calls[0]["exit_code"] == 0
    assert "TAIL-MARKER" in calls[0]["log_tail"]
    log = await process_tools.process_log(
        {"process_id": started["process_id"]}, _ctx(env, handler))
    assert any("TAIL-MARKER" in line for line in log["lines"])
    row = await background_work.get(started["process_id"])
    assert os.path.getsize(row["log_path"]) <= 1_100_000


async def test_durable_stop_without_sigkill_constant(env, monkeypatch):
    # Windows has no signal.SIGKILL: durable stop must not raise
    # AttributeError evaluating the escalation signal.
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    row = await background_work.get(started["process_id"])
    pid = row["pid"]
    process_tools.reset_process_table()
    monkeypatch.delattr(signal, "SIGKILL")
    assert process_tools._sigkill() == 9
    stopped = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler=None))
    assert stopped["stopped"] is True
    assert stopped["state"] == "exited"
    for _ in range(100):
        if not background_work.pid_alive(pid):
            break
        await asyncio.sleep(0.05)
    assert not background_work.pid_alive(pid)


async def test_pidless_row_status_and_stop_resolve_started_file(env):
    # Row persisted before spawn, pid update never landed (LEO died in
    # the window, or update_spawn failed): status must show the real
    # pid and stop must stop the live wrapper, not report it gone.
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    row = await background_work.get(started["process_id"])
    pid = row["pid"]
    await db.execute(
        "UPDATE background_work SET pid=NULL, pgid=NULL,"
        " proc_start=NULL, cmdline_digest=NULL WHERE id=?",
        (started["process_id"],))
    process_tools.reset_process_table()

    status = await process_tools.process_status(
        {"process_id": started["process_id"]}, _ctx(env, handler))
    assert status["pid"] == pid
    assert status["state"] == "running"

    stopped = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler))
    assert stopped["stopped"] is True
    assert stopped["state"] == "exited"
    for _ in range(100):
        if not background_work.pid_alive(pid):
            break
        await asyncio.sleep(0.05)
    assert not background_work.pid_alive(pid)
    await asyncio.wait_for(done.wait(), timeout=10)
    assert len(calls) == 1


async def test_update_spawn_failure_is_retried(env, monkeypatch):
    real_update = background_work.update_spawn
    attempts = []

    async def flaky_update(work_id, *, pid, pgid=None):
        attempts.append(work_id)
        if len(attempts) == 1:
            return False
        return await real_update(work_id, pid=pid, pgid=pgid)

    monkeypatch.setattr(background_work, "update_spawn", flaky_update)
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler=None),
    )
    assert len(attempts) == 2
    row = await background_work.get(started["process_id"])
    assert row["pid"] is not None
    process_tools.reset_process_table()
    stopped = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler=None))
    assert stopped["stopped"] is True
