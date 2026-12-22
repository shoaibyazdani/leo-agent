"""Background-process completion wakes the originating chat (issue #412).

A render started at 16:26 promised delivery in "the next message" and never
came back until the user wrote again at 22:22. These tests pin the fix:
exit invokes the host handler exactly once with origin + exit code, and the
app handler folds into a live turn or wakes a new turn in that chat.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.core.app import LeoApp
from leo.tools import process_tools


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    process_tools.reset_process_table()
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    yield SimpleNamespace(tmp_path=tmp_path, settings=settings)
    process_tools.reset_process_table()


def _ctx(env, handler=None, origin=None):
    services = {}
    if handler is not None:
        services["process_completion"] = handler
    return {
        "settings": env.settings,
        "workdir": str(env.tmp_path),
        "services": services,
        "origin_context": origin or {},
    }


async def test_exit_invokes_handler_once_with_origin_and_failure(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    origin = {
        "channel": "telegram", "target": "12345",
        "conversation_id": "conv-render",
    }
    started = await process_tools.process_start(
        {
            "command": f"{sys.executable} -c \"print('render-done'); import sys; sys.exit(3)\"",
            "cwd": str(env.tmp_path),
        },
        _ctx(env, handler, origin),
    )
    assert started["completion_delivery"] == "origin_chat"
    await asyncio.wait_for(done.wait(), timeout=10)
    # Polling/stop after exit must not deliver a second time.
    await process_tools.process_status(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin)
    )
    await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin)
    )
    await asyncio.sleep(0.1)
    assert len(calls) == 1
    payload = calls[0]
    assert payload["process_id"] == started["process_id"]
    assert payload["exit_code"] == 3
    assert "render-done" in payload["log_tail"]
    assert payload["origin"]["conversation_id"] == "conv-render"
    assert payload["origin"]["channel"] == "telegram"
    assert payload["origin"]["target"] == "12345"


async def test_stop_also_delivers_completion(env):
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    origin = {"channel": "whatsapp", "target": "999", "conversation_id": "conv-wa"}
    started = await process_tools.process_start(
        {
            "command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
            "cwd": str(env.tmp_path),
        },
        _ctx(env, handler, origin),
    )
    stopped = await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin)
    )
    assert stopped["stopped"] is True
    await asyncio.wait_for(done.wait(), timeout=10)
    assert len(calls) == 1
    assert calls[0]["exit_code"] not in (0, None)


async def test_no_origin_means_poll_only_and_no_handler_call(env):
    calls = []

    async def handler(payload):
        calls.append(payload)

    started = await process_tools.process_start(
        {
            "command": f"{sys.executable} -c \"print('hi')\"",
            "cwd": str(env.tmp_path),
        },
        _ctx(env, handler, origin={}),
    )
    assert started["completion_delivery"] == "poll_only"
    await asyncio.sleep(0.5)
    assert calls == []


def _app_stub(*, live=False):
    app = object.__new__(LeoApp)
    app.asked = []
    app.sent = []
    app.folded = []

    async def ask(prompt, **kwargs):
        app.asked.append((prompt, kwargs))
        return {"content": "Render verified and delivered."}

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
    "process_id": "proc_abc",
    "command": "npx remotion render LeoPromo",
    "cwd": "/work",
    "exit_code": 0,
    "uptime_seconds": 42.0,
    "log_tail": "render complete",
    "origin": {
        "channel": "telegram", "target": "12345",
        "conversation_id": "conv-render", "thread_id": "",
    },
}


async def test_completion_wakes_origin_chat_and_delivers_answer():
    app = _app_stub(live=False)
    await app._process_completed(dict(_PAYLOAD))
    assert app.folded == []
    assert len(app.asked) == 1
    prompt, kwargs = app.asked[0]
    assert "not a user message" in prompt
    assert "proc_abc" in prompt and "render complete" in prompt
    assert kwargs["channel"] == "telegram"
    assert kwargs["subject"] == "12345"
    assert kwargs["conversation_id"] == "conv-render"
    assert kwargs["turn"].principal == "automation:background-process"
    assert len(app.sent) == 1
    channel, target, content, send_kwargs = app.sent[0]
    assert (channel, target) == ("telegram", "12345")
    assert content == "Render verified and delivered."
    assert send_kwargs["idempotency_key"] == "process-completion:proc_abc"
    assert send_kwargs["persist_message"] is False


async def test_completion_folds_into_live_turn_instead_of_interrupting():
    app = _app_stub(live=True)
    await app._process_completed(dict(_PAYLOAD))
    assert app.asked == [] and app.sent == []
    assert len(app.folded) == 1
    conversation_id, text, kwargs = app.folded[0]
    assert conversation_id == "conv-render"
    assert "finished successfully" in text
    assert kwargs["deliver"] == {
        "channel": "telegram", "address": "12345", "thread_id": None,
    }


async def test_failed_completion_wakes_with_exit_code():
    app = _app_stub(live=False)
    payload = dict(_PAYLOAD, exit_code=3, log_tail="ffmpeg exploded")
    await app._process_completed(payload)
    prompt, _ = app.asked[0]
    assert "exited with code 3" in prompt
    assert "ffmpeg exploded" in prompt
    assert "report failure honestly" in prompt


async def test_reader_cancelled_without_exit_delivers_nothing_until_real_exit(env):
    """Reader cancellation is not an exit (unkillable-child path)."""
    calls = []
    done = asyncio.Event()

    async def handler(payload):
        calls.append(payload)
        done.set()

    origin = {"channel": "telegram", "target": "12345",
              "conversation_id": "conv-reader-cancel"}
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler, origin),
    )
    handle = process_tools._table(_ctx(env, handler, origin)).get(
        started["process_id"])
    assert handle is not None and handle.reader is not None
    handle.reader.cancel()
    await asyncio.sleep(0.3)
    assert calls == []
    assert handle.exit_code is None
    # The real exit still delivers exactly once, with the real code.
    await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin))
    await asyncio.wait_for(done.wait(), timeout=10)
    assert len(calls) == 1
    assert calls[0]["exit_code"] not in (0, None)


async def test_watcher_cancellation_delivers_nothing(env):
    """Cancelling the watcher must not be swallowed as a completion."""
    calls = []

    async def handler(payload):
        calls.append(payload)

    origin = {"channel": "telegram", "target": "12345",
              "conversation_id": "conv-watcher-cancel"}
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"import time; time.sleep(60)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler, origin),
    )
    handle = process_tools._table(_ctx(env, handler, origin)).get(
        started["process_id"])
    assert handle is not None and handle.watcher is not None
    handle.watcher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handle.watcher
    await process_tools.process_stop(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin))
    await asyncio.sleep(0.3)
    assert calls == []


async def test_raising_handler_keeps_handle_readable_after_reap(env):
    """A failed delivery must not let reap() drop the only result record."""
    calls = []

    async def handler(payload):
        calls.append(payload)
        raise RuntimeError("wake failed")

    origin = {"channel": "telegram", "target": "12345",
              "conversation_id": "conv-handler-raises"}
    started = await process_tools.process_start(
        {"command": f"{sys.executable} -c \"print('kept'); import sys; sys.exit(2)\"",
         "cwd": str(env.tmp_path)},
        _ctx(env, handler, origin),
    )
    for _ in range(100):
        if calls:
            break
        await asyncio.sleep(0.05)
    assert len(calls) == 1
    await asyncio.sleep(0.1)
    # Routine listing (which reaps) must not drop the undelivered handle.
    listed = await process_tools.process_status({}, _ctx(env, handler, origin))
    assert started["process_id"] in {
        p["process_id"] for p in listed["processes"]}
    status = await process_tools.process_status(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin))
    assert status["exit_code"] == 2
    log = await process_tools.process_log(
        {"process_id": started["process_id"]}, _ctx(env, handler, origin))
    assert "kept" in log["lines"]


async def test_failed_wake_sends_plain_summary_to_origin():
    app = _app_stub(live=False)

    async def failing_ask(prompt, **kwargs):
        raise RuntimeError("model unavailable")

    app.ask = failing_ask
    await app._process_completed(dict(_PAYLOAD))
    assert len(app.sent) == 1
    channel, target, content, send_kwargs = app.sent[0]
    assert (channel, target) == ("telegram", "12345")
    assert "Background process proc_abc finished successfully" in content
    assert "render complete" in content
    assert send_kwargs["idempotency_key"] == (
        "process-completion:proc_abc:fallback")


async def test_failed_gateway_send_falls_back_to_summary():
    app = _app_stub(live=False)
    attempts = []

    async def flaky_send(channel, target, content, **kwargs):
        attempts.append((content, kwargs))
        if len(attempts) == 1:
            return {"success": False, "error": "adapter down"}
        return {"success": True, "message_id": "m2"}

    app.gateway = SimpleNamespace(
        adapters={"telegram": object()}, send=flaky_send)
    await app._process_completed(dict(_PAYLOAD))
    assert len(attempts) == 2
    assert attempts[0][0] == "Render verified and delivered."
    assert "Background process proc_abc" in attempts[1][0]
    assert attempts[1][1]["idempotency_key"] == (
        "process-completion:proc_abc:fallback")


async def test_empty_wake_answer_sends_nothing_new():
    app = _app_stub(live=False)

    async def quiet_ask(prompt, **kwargs):
        return {"content": "  "}

    app.ask = quiet_ask
    await app._process_completed(dict(_PAYLOAD))
    assert app.sent == []


async def test_failed_wake_local_origin_persists_summary(env):
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv-local", "cli", None, "2026-01-01", "2026-01-01"),
    )
    app = _app_stub(live=False)

    async def failing_ask(prompt, **kwargs):
        raise RuntimeError("model unavailable")

    app.ask = failing_ask
    payload = dict(_PAYLOAD)
    payload["origin"] = {"channel": "cli", "target": "",
                         "conversation_id": "conv-local", "thread_id": ""}
    await app._process_completed(payload)
    row = await db.fetchone(
        "SELECT content FROM messages WHERE conversation_id=?",
        ("conv-local",),
    )
    assert row is not None
    assert "Background process proc_abc finished successfully" in row["content"]
