"""OpenAI-compatible /v1 surface: offline contract tests.

Every test runs against the real FastAPI app with an injected offline
``LeoApp`` (mock provider, isolated SQLite) - the same pattern as
``tests/test_api.py`` - so the /v1 adapter is proven to go through LEO's chat
path rather than a bare model call.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.core import LeoApp
from leo.interfaces import api as api_module


@pytest.fixture
async def offline_app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    # Never inherit an operator token: auth tests set it explicitly and the
    # ordinary tests must behave like a loopback, token-less install.
    monkeypatch.delenv("LEO_API_TOKEN", raising=False)
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={
            "mock": ModelProviderConfig(kind="mock", model="mock-1"),
            "mock-2": ModelProviderConfig(kind="mock", model="mock-2"),
        },
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


@pytest.fixture
async def client(offline_app: LeoApp):
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def test_models_lists_configured_slots(
    offline_app: LeoApp, client: httpx.AsyncClient
) -> None:
    response = await client.get("/v1/models")
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "list"
    assert [item["id"] for item in body["data"]] == ["mock", "mock-2"]
    for item in body["data"]:
        assert item["object"] == "model"
        assert item["owned_by"] == "leo"
        assert isinstance(item["created"], int)

    one = await client.get("/v1/models/mock-2")
    assert one.status_code == 200 and one.json()["id"] == "mock-2"

    # A client may also address a slot by its upstream model id.
    upstream = await client.get("/v1/models/mock-1")
    assert upstream.status_code == 200

    missing = await client.get("/v1/models/does-not-exist")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "model_not_found"


async def test_disabled_model_is_hidden_and_rejected(
    offline_app: LeoApp, client: httpx.AsyncClient
) -> None:
    offline_app.settings.models.providers["mock-2"].enabled = False
    listed = await client.get("/v1/models")
    assert [item["id"] for item in listed.json()["data"]] == ["mock"]
    rejected = await client.post(
        "/v1/chat/completions",
        json={"model": "mock-2", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert rejected.status_code == 404
    assert rejected.json()["error"]["code"] == "model_not_found"


async def test_chat_completion_runs_leo_turn(
    offline_app: LeoApp,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple, dict]] = []
    original = offline_app.ask

    async def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return await original(*args, **kwargs)

    monkeypatch.setattr(offline_app, "ask", spy)

    response = await client.post(
        "/v1/chat/completions",
        json={
            "model": "mock",
            "messages": [
                {"role": "system", "content": "You are terse."},
                {"role": "user", "content": "Remember the code word: amber."},
                {"role": "assistant", "content": "Noted."},
                {"role": "user", "content": "What is the code word?"},
            ],
            "temperature": 0.1,
            "max_tokens": 64,
            "user": "tester",
            # Accepted and ignored rather than rejected.
            "tools": [{"type": "function", "function": {"name": "noop"}}],
            "stop": ["\n\n"],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["id"].startswith("chatcmpl-")
    assert body["model"] == "mock"
    choice = body["choices"][0]
    assert choice["index"] == 0
    assert choice["finish_reason"] == "stop"
    assert choice["message"]["role"] == "assistant"
    assert choice["message"]["content"]
    usage = body["usage"]
    assert set(usage) == {"prompt_tokens", "completion_tokens", "total_tokens"}
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]

    # It went through LEO's agent turn, with the client's messages translated
    # into one prompt (instructions separated from the transcript).
    assert len(calls) == 1
    prompt = calls[0][0][0]
    assert "You are terse." in prompt
    assert "assistant: Noted." in prompt
    assert "What is the code word?" in prompt
    assert calls[0][1]["turn"].surface == "api"

    # ... and the same loop wrote the durable transcript.
    from leo import db

    rows = await db.fetchall("SELECT role FROM messages ORDER BY id")
    assert rows and rows[0]["role"] == "user"


async def test_chat_completion_stream_is_openai_sse(
    offline_app: LeoApp, client: httpx.AsyncClient
) -> None:
    chunks: list[str] = []
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "mock",
            "stream": True,
            "messages": [{"role": "user", "content": "hello stream"}],
        },
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        async for line in response.aiter_lines():
            if line.startswith("data: "):
                chunks.append(line[6:])

    assert chunks[-1] == "[DONE]"
    payloads = [json.loads(item) for item in chunks[:-1]]
    assert payloads[0]["object"] == "chat.completion.chunk"
    assert payloads[0]["choices"][0]["delta"]["role"] == "assistant"
    assert all(item["id"] == payloads[0]["id"] for item in payloads)
    content = "".join(
        item["choices"][0]["delta"].get("content", "") for item in payloads
    )
    assert content
    assert payloads[-1]["choices"][0]["finish_reason"] == "stop"


async def test_auth_enforced_when_token_configured(
    offline_app: LeoApp,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEO_API_TOKEN", "test-secret-token")

    missing = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert missing.status_code == 401
    envelope = missing.json()["error"]
    assert envelope["type"] == "authentication_error"
    assert envelope["code"] == "invalid_api_key"
    assert "test-secret-token" not in missing.text

    assert (await client.get("/v1/models")).status_code == 401
    wrong = await client.get(
        "/v1/models", headers={"Authorization": "Bearer wrong-token"}
    )
    assert wrong.status_code == 401

    headers = {"Authorization": "Bearer test-secret-token"}
    assert (await client.get("/v1/models", headers=headers)).status_code == 200
    chat = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers=headers,
    )
    assert chat.status_code == 200


async def test_invalid_requests_use_openai_error_envelope(
    offline_app: LeoApp, client: httpx.AsyncClient
) -> None:
    unknown = await client.post(
        "/v1/chat/completions",
        json={"model": "gpt-nope", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "model_not_found"

    empty = await client.post("/v1/chat/completions", json={"messages": []})
    assert empty.status_code == 400
    assert empty.json()["error"]["type"] == "invalid_request_error"

    bad_role = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "wizard", "content": "hi"}]},
    )
    assert bad_role.status_code == 400

    blank = await client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "   "}]},
    )
    assert blank.status_code == 400

    not_json = await client.post(
        "/v1/chat/completions",
        content=b"this is not json",
        headers={"content-type": "application/json"},
    )
    assert not_json.status_code == 400
    assert not_json.json()["error"]["code"] == "invalid_json"


async def test_token_never_appears_in_responses_or_logs(
    offline_app: LeoApp,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-leo-test-secret-0123456789"
    monkeypatch.setenv("LEO_API_TOKEN", secret)
    caplog.set_level(logging.DEBUG)
    bodies: list[str] = []

    unauthorized = await client.get("/v1/models")
    bodies.append(unauthorized.text)

    headers = {"Authorization": f"Bearer {secret}"}
    authorized = await client.get("/v1/models", headers=headers)
    bodies.append(authorized.text)

    chat = await client.post(
        "/v1/chat/completions",
        json={"model": "mock", "messages": [{"role": "user", "content": "hello"}]},
        headers=headers,
    )
    bodies.append(chat.text)

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "mock",
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers=headers,
    ) as response:
        async for line in response.aiter_lines():
            bodies.append(line)

    assert all(secret not in body for body in bodies)
    assert secret not in caplog.text
