"""The protected prompt on the HTTP chat surface (web dashboard / Electron)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from leo.interfaces import api as api_module
from leo.interfaces.protected_channel import (
    ProtectedChannel,
    pending_count,
    reset_pending,
    resolve_secret,
)
from leo.security.protected_input import (
    ProtectedInputCancelled,
    SecretValue,
)


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


@pytest.fixture(autouse=True)
def clean_pending():
    yield
    reset_pending()


async def test_the_channel_emits_only_the_prompt_and_delivers_once() -> None:
    frames: list[dict] = []
    channel = ProtectedChannel(emit=frames.append)
    task = asyncio.create_task(channel.request(prompt="sudo password", purpose="sudo"))
    await asyncio.sleep(0)
    assert frames == [
        {
            "type": "secret.request",
            "request_id": frames[0]["request_id"],
            "prompt": "sudo password",
            "purpose": "sudo",
        }
    ]
    request_id = frames[0]["request_id"]
    assert pending_count() == 1
    assert resolve_secret(request_id, "hunter2") is True
    secret = await task
    assert isinstance(secret, SecretValue)
    assert bytes(secret.view()) == b"hunter2"
    secret.destroy()
    assert pending_count() == 0
    # One-shot: the same id cannot deliver again.
    assert resolve_secret(request_id, "again") is False
    assert "hunter2" not in json.dumps(frames)


async def test_the_channel_refuses_an_oversized_answer() -> None:
    frames: list[dict] = []
    channel = ProtectedChannel(emit=frames.append)
    task = asyncio.create_task(channel.request(prompt="pw"))
    await asyncio.sleep(0)
    request_id = frames[0]["request_id"]
    assert resolve_secret(request_id, "x" * 5000) is False
    assert not task.done()  # the prompt stays open for a valid answer
    assert resolve_secret(request_id, "ok") is True
    secret = await task
    assert bytes(secret.view()) == b"ok"
    secret.destroy()


async def test_cancel_all_fails_the_waiter() -> None:
    frames: list[dict] = []
    channel = ProtectedChannel(emit=frames.append)
    task = asyncio.create_task(channel.request(prompt="pw"))
    await asyncio.sleep(0)
    channel.cancel_all("the turn ended")
    with pytest.raises(ProtectedInputCancelled):
        await task
    assert frames[-1]["type"] == "secret.cancelled"
    assert frames[-1]["reason"] == "the turn ended"


async def test_the_chat_stream_carries_the_prompt_but_not_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End to end through chat_stream: the tool gets the value, the SSE does not."""
    from starlette.requests import Request

    from leo.interfaces.api import ChatStreamRequest, chat_stream
    from leo.security.protected_input import request_secret

    class StubApp:
        _active_conversations: set = set()

        async def admit_turn(self, text: str) -> None:
            return None

        async def ask_stream(self, *args, **kwargs):
            yield {"type": "run.started", "run_id": "run_1"}
            secret = await request_secret(prompt="sudo password", purpose="sudo")
            # A tool reports only what it did; the value itself never leaves it.
            yield {"type": "message.delta", "delta": f"used {len(secret)} bytes"}
            secret.destroy()
            yield {"type": "run.finished", "status": "completed"}

    monkeypatch.setattr(api_module, "_app", StubApp())
    request = Request({"type": "http", "headers": [], "method": "POST", "path": "/chat/stream"})
    response = await chat_stream(
        request, ChatStreamRequest(message="probe", channel="dashboard")
    )

    frames: list[str] = []

    async def consume() -> None:
        async for chunk in response.body_iterator:
            frames.append(chunk if isinstance(chunk, str) else chunk.decode())

    consumer = asyncio.create_task(consume())
    for _ in range(100):
        await asyncio.sleep(0)
        joined = "".join(frames)
        if '"secret.request"' in joined:
            break
    payload = next(
        json.loads(line[len("data: ") :])
        for frame in frames
        for line in frame.splitlines()
        if line.startswith("data: ") and "secret.request" in line
    )
    assert payload["prompt"] == "sudo password"
    assert resolve_secret(payload["request_id"], "hunter2") is True
    await asyncio.wait_for(consumer, timeout=10)

    joined = "".join(frames)
    assert "used 7 bytes" in joined
    assert "hunter2" not in joined


async def test_the_respond_route_delivers_the_value(client: httpx.AsyncClient) -> None:
    frames: list[dict] = []
    channel = ProtectedChannel(emit=frames.append)
    task = asyncio.create_task(channel.request(prompt="pw"))
    await asyncio.sleep(0)
    request_id = frames[0]["request_id"]

    response = await client.post(
        "/secret/respond", json={"request_id": request_id, "secret": "hunter2"}
    )
    assert response.status_code == 200
    assert response.json() == {"request_id": request_id, "delivered": True}
    assert "hunter2" not in response.text
    secret = await task
    assert bytes(secret.view()) == b"hunter2"
    secret.destroy()

    again = await client.post(
        "/secret/respond", json={"request_id": request_id, "secret": "hunter2"}
    )
    assert again.status_code == 404


async def test_the_respond_route_never_echoes_the_value(
    client: httpx.AsyncClient,
) -> None:
    unknown = await client.post(
        "/secret/respond", json={"request_id": "nope", "secret": "hunter2"}
    )
    assert unknown.status_code == 404
    assert "hunter2" not in unknown.text

    too_long = await client.post(
        "/secret/respond", json={"request_id": "nope", "secret": "x" * 5000}
    )
    assert too_long.status_code == 400
    assert "xxxx" not in too_long.text

    missing = await client.post("/secret/respond", json={"secret": "hunter2"})
    assert missing.status_code == 400
    assert "hunter2" not in missing.text


async def test_the_respond_route_rejects_a_cross_site_browser(
    client: httpx.AsyncClient,
) -> None:
    response = await client.post(
        "/secret/respond",
        json={"request_id": "x", "secret": "y"},
        headers={"sec-fetch-site": "cross-site"},
    )
    assert response.status_code == 403
