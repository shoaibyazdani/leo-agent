"""Executor-level tests for the background process toolset.

Every tool call goes through ``ToolExecutorImpl`` (or the real handler, for the
bounds that only apply to direct calls). Processes are real short-lived
subprocesses; nothing is asserted about a fabricated state.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import RiskLevel, ToolCall
from leo.events import EventBus
from leo.security.permissions import ApprovalRequired, PermissionManagerImpl
from leo.tools import ToolExecutorImpl, ToolRegistry
from leo.tools import process_tools
from leo.tools.process_tools import MAX_LOG_CHARS, MAX_TRACKED_PROCESSES, ProcessTable

EXPECTED = ["process_start", "process_status", "process_log", "process_stop"]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    process_tools.reset_process_table()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    events = EventBus()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()
    process_tools.register(registry)
    executor = ToolExecutorImpl(registry, permissions, events, settings)
    yield SimpleNamespace(
        tmp_path=tmp_path, settings=settings, events=events,
        permissions=permissions, registry=registry, executor=executor,
    )
    process_tools.reset_process_table()


async def _run(env, name, arguments=None, **kwargs):
    return await env.executor.execute(ToolCall(name=name, arguments=arguments or {}, **kwargs))


async def _start(host, command, **extra):
    """Start a process, resolving the MEDIUM/approval path when one is raised."""
    args = {"command": command, "cwd": str(host.tmp_path), **extra}
    try:
        result = await _run(host, "process_start", args)
    except ApprovalRequired as pending:
        await host.permissions.resolve_approval(pending.approval_id, True, "operator")
        result = await host.executor.execute(
            ToolCall(name="process_start", arguments=args), approval_id=pending.approval_id
        )
    assert result.success, result.error
    return result.output


async def _settle(env, process_id, timeout=10.0):
    """Poll until the process reports exited, like a model would."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        status = await _run(env, "process_status", {"process_id": process_id})
        if status.output["state"] == "exited":
            return status.output
        assert asyncio.get_running_loop().time() < deadline, "process did not exit in time"
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------- registry


async def test_register_typed_specs(env):
    assert process_tools.register(ToolRegistry()) == EXPECTED
    specs = {spec.name: spec for spec in env.registry.list_specs()}
    assert list(specs) == EXPECTED
    for spec in specs.values():
        assert spec.category == "process"
        assert spec.input_schema["additionalProperties"] is False
    assert specs["process_start"].risk is RiskLevel.MEDIUM
    assert specs["process_stop"].risk is RiskLevel.MEDIUM
    assert specs["process_status"].risk is RiskLevel.LOW
    assert specs["process_log"].risk is RiskLevel.LOW
    assert specs["process_start"].permissions == ["process:run"]
    assert specs["process_stop"].permissions == ["process:run"]
    assert specs["process_status"].permissions == ["process:read"]
    assert specs["process_log"].permissions == ["process:read"]


# ---------------------------------------------------------------- start/status/log/stop


async def test_start_status_log_stop_roundtrip(env):
    started = await _start(
        env, f"{sys.executable} -c \"print('hello-process'); import sys; sys.exit(3)\""
    )
    process_id = started["process_id"]
    assert started["state"] in {"running", "exited"}
    assert started["pid"] > 0 and started["env"] == {}

    status = await _settle(env, process_id)
    assert status["exit_code"] == 3
    assert status["uptime_seconds"] >= 0

    log = await _run(env, "process_log", {"process_id": process_id})
    assert log.success, log.error
    assert "hello-process" in "\n".join(log.output["lines"])
    assert log.output["state"] == "exited" and log.output["exit_code"] == 3

    # A prefix id resolves to the same process.
    prefixed = await _run(env, "process_status", {"process_id": process_id[:8]})
    assert prefixed.output["process_id"] == process_id

    stopped = await _run(env, "process_stop", {"process_id": process_id})
    assert stopped.success, stopped.error
    assert stopped.output["stopped"] is False
    assert "already exited" in stopped.output["reason"]


async def test_stop_terminates_a_running_process(env):
    started = await _start(env, f"{sys.executable} -c \"import time; time.sleep(60)\"")
    process_id = started["process_id"]
    assert (await _run(env, "process_status", {"process_id": process_id})).output["state"] == "running"

    stopped = await _run(env, "process_stop", {"process_id": process_id})
    assert stopped.success, stopped.error
    assert stopped.output["stopped"] is True
    assert stopped.output["state"] == "exited"
    assert stopped.output["signal"] in {"SIGTERM", "SIGKILL"}


async def test_status_lists_tracked_processes(env):
    # Listing reaps exited processes, so keep the child alive until after the check.
    started = await _start(env, f"{sys.executable} -c \"import time; time.sleep(60)\"")
    process_id = started["process_id"]
    try:
        listed = await _run(env, "process_status", {})
        assert listed.success, listed.error
        assert listed.output["limit"] == MAX_TRACKED_PROCESSES
        assert any(item["process_id"] == process_id for item in listed.output["processes"])
    finally:
        await _run(env, "process_stop", {"process_id": process_id})


# ---------------------------------------------------------------- approval


async def test_start_requires_approval_for_high_risk_command(env):
    # `rm -rf <dir>` is classified HIGH by the shared shell policy, so the
    # executor must hold it for approval before anything spawns.
    target = env.tmp_path / "victim"
    target.mkdir()
    with pytest.raises(ApprovalRequired):
        await _run(env, "process_start", {"command": f"rm -rf {target}", "cwd": str(env.tmp_path)})
    assert target.exists()
    row = await db.fetchone("SELECT COUNT(*) AS n FROM approvals")
    assert row["n"] >= 1


async def test_start_denies_hardline_before_spawn(env):
    result = await _run(env, "process_start", {"command": "rm -rf /", "cwd": str(env.tmp_path)})
    assert not result.success
    assert "hardline" in (result.error or "")
    assert result.decision == "denied"


async def test_start_rejects_secret_env_names(env):
    result = await _run(
        env, "process_start",
        {"command": "echo ok", "cwd": str(env.tmp_path), "env": {"API_TOKEN": "abc"}},
    )
    assert not result.success
    assert "secret" in (result.error or "").lower()
    # The value never reaches the error text.
    assert "abc" not in (result.error or "")


def test_credential_env_names_cover_every_known_source():
    """The denylist is derived, not hand-maintained, so it cannot drift."""
    from leo.integrations.channels.specs import FieldKind, channel_specs
    from leo.models.presets import PRESETS

    names = process_tools.credential_env_names()
    for preset in PRESETS.values():
        if preset.get("api_key_env"):
            assert preset["api_key_env"] in names, preset["api_key_env"]
    for channel, spec in channel_specs().items():
        for field in spec.fields:
            if field.kind is FieldKind.SECRET:
                assert field.name in names, f"{channel}:{field.name}"
    for name in process_tools.LEO_CREDENTIAL_ENV:
        assert name in names


async def test_child_env_excludes_every_credential(env, monkeypatch):
    """Each known credential name is planted in the parent env and must vanish.

    Parameterized over the derived list rather than a hardcoded count: a new
    provider key or channel secret is covered the moment it is declared.
    """
    names = sorted(process_tools.credential_env_names())
    assert names, "credential list must not be empty"
    for name in names:
        monkeypatch.setenv(name, "planted-secret-value")
    monkeypatch.setenv("LEO_TEST_HARMLESS", "kept")

    child_env, _ = process_tools._child_env(None)

    leaked = [name for name in names if name in child_env]
    assert leaked == [], f"credential env names leaked to the child: {leaked}"
    assert child_env.get("LEO_TEST_HARMLESS") == "kept"


# ---------------------------------------------------------------- bounds


async def test_log_is_capped_to_a_bounded_tail(env):
    started = await _start(
        env,
        f"{sys.executable} -c \"print('x' * {MAX_LOG_CHARS * 2})\"",
    )
    process_id = started["process_id"]
    await _settle(env, process_id)
    # Let the reader finish ingesting the tail.
    for _ in range(200):
        log = await _run(env, "process_log", {"process_id": process_id, "lines": 500})
        if log.output["truncated"]:
            break
        await asyncio.sleep(0.05)
    assert log.success, log.error
    assert log.output["truncated"] is True
    kept = "\n".join(log.output["lines"])
    assert len(kept) <= MAX_LOG_CHARS
    # The old head was dropped; the tail survived.
    assert log.output["total_lines"] >= 1

    # A page request is itself bounded by the schema maximum.
    invalid = await _run(env, "process_log", {"process_id": process_id, "lines": 10_000})
    assert not invalid.success and invalid.decision == "invalid_arguments"


async def test_process_count_is_capped(env):
    table = ProcessTable(max_processes=2)
    handles = []
    for _ in range(2):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        handle = process_tools.ProcessHandle(
            id=f"proc-{len(handles)}", command="sleep", cwd=str(env.tmp_path),
            argv=["sleep"], env_names=[], proc=proc, started_at=0.0,
        )
        table.add(handle)
        handles.append(handle)
    try:
        assert table.claim_slot() is not None  # full of live processes: refuse
        handles[0].proc.kill()
        await handles[0].proc.wait()
        assert table.reap() == 1  # an exited process is evicted to make room
        assert table.claim_slot() is None
    finally:
        for handle in handles:
            if handle.proc.returncode is None:
                handle.proc.kill()
                await handle.proc.wait()


async def test_env_values_are_redacted_in_status_and_log(env):
    started = await _start(
        env,
        f"{sys.executable} -c \"import os; print('value=' + os.environ['GREETING'])\"",
        env={"GREETING": "visible-only-to-child"},
    )
    process_id = started["process_id"]
    assert started["env"] == {"GREETING": "[REDACTED]"}
    status = await _settle(env, process_id)
    # The child really saw the value ...
    log = await _run(env, "process_log", {"process_id": process_id})
    assert "value=visible-only-to-child" in "\n".join(log.output["lines"])
    # ... but the status projection never echoes it.
    assert "visible-only-to-child" not in str(status)
    assert log.output["env"] == {"GREETING": "[REDACTED]"}


async def test_unknown_process_is_an_ordinary_failure(env):
    for name in ("process_status", "process_log", "process_stop"):
        result = await _run(env, name, {"process_id": "proc-missing"})
        assert not result.success
        assert "unknown process" in (result.error or "")


# ---------------------------------------------------------------- descendants


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - exists but not ours
        return True
    return True


async def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while _pid_alive(pid):
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def test_exit_is_reaped_when_grandchild_holds_stdout(env):
    # The child prints, spawns a grandchild that inherits stdout and sleeps
    # well past the test, then exits. EOF never arrives, so the exit must be
    # reported from the direct child's returncode instead of the pipe.
    started = await _start(
        env,
        f"{sys.executable} -c \"import subprocess, sys; "
        f"print('child-done', flush=True); "
        f"g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"print('grandchild=' + str(g.pid), flush=True); sys.exit(0)\"",
    )
    process_id = started["process_id"]
    status = await _settle(env, process_id, timeout=15.0)
    assert status["exit_code"] == 0

    log = await _run(env, "process_log", {"process_id": process_id})
    text = "\n".join(log.output["lines"])
    assert "child-done" in text
    grandchild_pid = int(text.split("grandchild=")[1].split()[0])
    handle = process_tools._table().get(process_id)
    try:
        assert _pid_alive(grandchild_pid), "grandchild should still be holding stdout"
        # The reader must finish even though the pipe never reaches EOF; a
        # pinned reader would keep the process slot "occupied" forever.
        assert handle is not None and handle.reader is not None
        await asyncio.wait_for(asyncio.shield(handle.reader), timeout=10.0)
        assert handle.reader.done()
        # And the slot is evictable again.
        assert process_tools._table().reap() >= 1
    finally:
        # The reader closed our end of the pipe; the grandchild outlives it.
        os.kill(grandchild_pid, signal.SIGKILL)


async def test_stop_kills_the_whole_process_group(env):
    # A shell pipeline: the tracked child leads a group containing both the
    # shell and the long-lived grandchild. Stopping the child alone would
    # leave the grandchild running.
    started = await _start(
        env,
        f"/bin/sh -c '{sys.executable} -c \"import time; time.sleep(60)\" & "
        f"echo grandchild=$!; wait'",
    )
    process_id = started["process_id"]
    # Wait until the grandchild pid is in the log.
    text = ""
    deadline = asyncio.get_running_loop().time() + 10.0
    while "grandchild=" not in text:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.05)
        log = await _run(env, "process_log", {"process_id": process_id})
        text = "\n".join(log.output["lines"])
    grandchild_pid = int(text.split("grandchild=")[1].split()[0])
    assert _pid_alive(grandchild_pid)

    stopped = await _run(env, "process_stop", {"process_id": process_id})
    assert stopped.success, stopped.error
    assert stopped.output["stopped"] is True
    assert stopped.output["signalled"] == "process group"
    assert await _wait_dead(grandchild_pid), "grandchild survived process_stop"


async def test_start_with_missing_executable_is_a_clean_failure(env):
    result = await _run(
        env, "process_start",
        {"command": "definitely-not-a-real-executable-xyz", "cwd": str(env.tmp_path)},
    )
    assert not result.success
    assert "command not found" in (result.error or "")
    assert "definitely-not-a-real-executable-xyz" in (result.error or "")
    # No slot is leaked by the failed spawn.
    status = await _run(env, "process_status", {})
    assert status.output["count"] == 0


async def test_start_and_stop_consume_their_approval(env):
    # Both mutating process tools are one-shot: one approval, one spawn/kill.
    from leo.tools.process_tools import _SPECS

    specs = {spec.name: spec for spec, _ in _SPECS}
    assert specs["process_start"].consume_approval is True
    assert specs["process_stop"].consume_approval is True
    assert specs["process_status"].consume_approval is False
    assert specs["process_log"].consume_approval is False

    target = env.tmp_path / "victim"
    target.mkdir()
    arguments = {"command": f"rm -rf {target}", "cwd": str(env.tmp_path)}
    with pytest.raises(ApprovalRequired) as pending:
        await _run(env, "process_start", arguments)
    approval_id = pending.value.approval_id
    await env.permissions.resolve_approval(approval_id, True, "operator")
    first = await env.executor.execute(
        ToolCall(name="process_start", arguments=arguments), approval_id=approval_id
    )
    assert first.success, first.error
    # Replaying the same approval is refused and nothing spawns again.
    replay = await env.executor.execute(
        ToolCall(name="process_start", arguments=arguments), approval_id=approval_id
    )
    assert not replay.success
    assert "consumed" in (replay.error or "")
