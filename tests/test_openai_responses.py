"""Offline tests for the OpenAI Responses provider (no live network)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ChatMessage, ModelRequest
from leo.models import ModelRouter, OpenAIResponsesProvider, build_provider
from leo.models.overflow import is_context_overflow
from leo.models.provider import ModelEmptyOutputError, ModelHTTPError

RESPONSES_TOKEN = "secret-responses-value-424242"


def _config(**kwargs: Any) -> ModelProviderConfig:
    options: dict[str, Any] = {
        "kind": "openai-responses",
        "base_url": "https://responses.example.test",
        "api_key_env": "LEO_TEST_RESPONSES_KEY",
        "model": "subq-savant-1.4-free",
        "context_window": 4_000_000,
        "cost_per_million_input": 0.0,
        "cost_per_million_output": 0.0,
        "capabilities": ["text", "streaming", "tools", "structured", "usage"],
        "max_retries": 1,
    }
    options.update(kwargs)
    return ModelProviderConfig(**options)


def _request(**kwargs: Any) -> ModelRequest:
    messages = kwargs.pop("messages", None) or [ChatMessage(role="user", content="hello")]
    return ModelRequest(messages=messages, **kwargs)


def _sse(*events: Any) -> str:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"


def _tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }


@pytest.mark.asyncio
async def test_responses_complete_text_and_tool_call(monkeypatch) -> None:
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    seen: dict[str, Any] = {}

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen["url"] = str(http_request.url)
        seen["headers"] = dict(http_request.headers)
        seen["body"] = json.loads(http_request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "model": "subq-savant-1.4-free",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Checking Paris."}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call_9",
                        "name": "get_weather",
                        "arguments": json.dumps({"city": "Paris"}),
                    },
                ],
                "usage": {"input_tokens": 120, "output_tokens": 40, "total_tokens": 160},
            },
            request=http_request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        response = await provider.complete(
            _request(
                messages=[
                    ChatMessage(role="system", content="Be brief"),
                    ChatMessage(role="user", content="Weather in Paris?"),
                ],
                tools=[_tool_spec()],
                task_id="task-r1",
            )
        )

    assert seen["url"] == "https://responses.example.test/v1/responses"
    assert seen["headers"]["authorization"] == f"Bearer {RESPONSES_TOKEN}"
    body = seen["body"]
    assert body["model"] == "subq-savant-1.4-free"
    assert body["store"] is False
    assert body["max_output_tokens"] == 32_000
    assert body["input"] == [
        {"role": "system", "content": "Be brief"},
        {"role": "user", "content": "Weather in Paris?"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        }
    ]
    assert response.content == "Checking Paris."
    assert response.tool_calls == [
        {"id": "call_9", "name": "get_weather", "arguments": {"city": "Paris"}, "actor": "assistant"}
    ]
    assert response.finish_reason == "tool_calls"
    assert response.usage.input_tokens == 120
    assert response.usage.output_tokens == 40
    assert response.usage.estimated is False


def test_responses_tool_spec_is_flat() -> None:
    """The gateway rejects tools without a top-level name (live 400, 7 Dec 2026)."""
    from leo.models.provider import normalize_tool_spec

    flat = normalize_tool_spec(_tool_spec(), "responses")
    assert flat == {
        "type": "function",
        "name": "get_weather",
        "description": "Get weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    }
    # A flat input spec normalizes to the same shape.
    assert normalize_tool_spec(
        {
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
        "responses",
    ) == flat
    # The chat path is untouched: it still sends the nested shape.
    assert normalize_tool_spec(_tool_spec(), "openai") == _tool_spec()


@pytest.mark.asyncio
async def test_responses_input_items_tool_round_trip(monkeypatch) -> None:
    """A tool round replays as function_call + function_call_output items."""
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    seen: dict[str, Any] = {}

    def handler(http_request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(http_request.content)
        return httpx.Response(
            200,
            json={
                "id": "resp_2",
                "model": "subq-savant-1.4-free",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Sunny, 21C."}],
                    }
                ],
                "usage": {"input_tokens": 200, "output_tokens": 10, "total_tokens": 210},
            },
            request=http_request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        await provider.complete(
            _request(messages=[
                ChatMessage(role="user", content="Weather in Paris?"),
                ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=[{"id": "call_9", "name": "get_weather", "arguments": {"city": "Paris"}}],
                ),
                ChatMessage(role="tool", tool_call_id="call_9", content="Sunny, 21C."),
                ChatMessage(role="user", content="And tomorrow?"),
            ])
        )

    assert seen["body"]["input"] == [
        {"role": "user", "content": "Weather in Paris?"},
        {
            "type": "function_call",
            "call_id": "call_9",
            "name": "get_weather",
            "arguments": json.dumps({"city": "Paris"}),
        },
        {"type": "function_call_output", "call_id": "call_9", "output": "Sunny, 21C."},
        {"role": "user", "content": "And tomorrow?"},
    ]


@pytest.mark.asyncio
async def test_responses_stream_text_and_tool_call(monkeypatch) -> None:
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    events = _sse(
        {"type": "response.output_text.delta", "delta": "It is "},
        {"type": "response.output_text.delta", "delta": "sunny."},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {"type": "function_call", "id": "fc_1", "call_id": "call_7", "name": "get_weather"},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"city": '},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '"Paris"}'},
        {
            "type": "response.completed",
            "response": {
                "id": "resp_3",
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call_7",
                        "name": "get_weather",
                        "arguments": json.dumps({"city": "Paris"}),
                    }
                ],
                "usage": {"input_tokens": 90, "output_tokens": 30, "total_tokens": 120},
            },
        },
    )

    def handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=events.encode(), headers={"content-type": "text/event-stream"}, request=http_request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        chunks = [chunk async for chunk in provider.stream_events(_request(tools=[_tool_spec()]))]

    assert [chunk.text for chunk in chunks] == ["It is ", "sunny."]
    assert all(chunk.kind == "text" for chunk in chunks)
    assert provider.last_content == "It is sunny."
    assert provider.last_tool_calls == [
        {"id": "call_7", "name": "get_weather", "arguments": {"city": "Paris"}, "actor": "assistant"}
    ]
    assert provider.last_finish_reason == "tool_calls"
    assert provider.last_usage is not None
    assert provider.last_usage.input_tokens == 90
    assert provider.last_usage.output_tokens == 30


@pytest.mark.asyncio
async def test_responses_stream_incomplete_max_output_is_empty_output(monkeypatch) -> None:
    """An incomplete turn with no answer is the same empty-output error as chat."""
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    events = _sse(
        {
            "type": "response.incomplete",
            "response": {
                "id": "resp_4",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        },
    )

    def handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=events.encode(), headers={"content-type": "text/event-stream"}, request=http_request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        with pytest.raises(ModelEmptyOutputError, match="finish_reason=length"):
            async for _ in provider.stream_events(_request()):
                pass


@pytest.mark.asyncio
async def test_responses_context_length_error_is_overflow(monkeypatch) -> None:
    """A bare context_length_exceeded code must still trip the overflow detector."""
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)

    def handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "", "type": "invalid_request_error", "code": "context_length_exceeded"}},
            request=http_request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        with pytest.raises(ModelHTTPError) as excinfo:
            await provider.complete(_request())
    assert is_context_overflow(excinfo.value) is True
    assert "context_length_exceeded" in str(excinfo.value)


@pytest.mark.asyncio
async def test_responses_gateway_context_length_message_is_overflow(monkeypatch) -> None:
    """The gateway's wrapped message keeps the overflow phrase intact."""
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)

    def handler(http_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "Upstream request failed: [invalid_request_error] "
                        "This model's maximum context length is 1048576 tokens; "
                        "the prompt has 1048667 tokens (max_model_len)"
                    ),
                    "type": "invalid_request_error",
                }
            },
            request=http_request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(), name="subq", client=client)
        with pytest.raises(ModelHTTPError) as excinfo:
            await provider.complete(_request())
    assert is_context_overflow(excinfo.value) is True


def test_build_provider_registers_openai_responses(monkeypatch) -> None:
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    provider = build_provider("subq", _config())
    assert isinstance(provider, OpenAIResponsesProvider)
    assert provider.path == "/v1/responses"
    assert provider.style == "openai-responses"


def test_router_builds_openai_responses_provider(monkeypatch) -> None:
    """The exact failure from 7 Dec 2026: the router must build subq, not skip it."""
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "secret-subq-token")
    monkeypatch.setenv("LEO_OPENCODE_SESSION", "secret-session")
    config = _config(
        api_key_env="ANTHROPIC_AUTH_TOKEN",
        extra_header_env={"x-opencode-session": "LEO_OPENCODE_SESSION"},
        extra_headers={"User-Agent": "leo-agent-os/0.1.0"},
    )
    settings = Settings(
        models=ModelConfig(
            default="subq-savant-1.4-free",
            fallback="deepseek-v4.1-flash",
            providers={"subq-savant-1.4-free": config},
        )
    )
    router = ModelRouter(settings=settings)
    assert "subq-savant-1.4-free" in router.providers
    assert isinstance(router.providers["subq-savant-1.4-free"], OpenAIResponsesProvider)
    assert router._build_errors == []


@pytest.mark.parametrize("stream", [False, True])
def test_parallel_calls_flag_only_for_tool_enabled_chat(stream):
    from leo.models.provider import OpenAIProvider

    for provider in [OpenAIResponsesProvider(_config()), OpenAIProvider(_config())]:
        request = _request(tools=[_tool_spec()], task_category="conversation")
        assert provider._body(request, stream)["parallel_tool_calls"] is True
        assert "parallel_tool_calls" not in provider._body(_request(), stream)
        assert "parallel_tool_calls" not in provider._body(_request(tools=[_tool_spec()]), stream)


@pytest.mark.parametrize("stream", [False, True])
async def test_gateway_can_reject_parallel_hint_once(monkeypatch, stream):
    monkeypatch.setenv("LEO_TEST_RESPONSES_KEY", RESPONSES_TOKEN)
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body.get("parallel_tool_calls"))
        if len(sent) == 1:
            return httpx.Response(400, json={"error": {"message": "unknown parallel_tool_calls"}})
        if stream:
            return httpx.Response(200, text=_sse(
                {"type": "response.output_text.delta", "delta": "ok"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ))
        return httpx.Response(200, json={"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "ok"}]},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = OpenAIResponsesProvider(_config(max_retries=0), client=client)
        for _ in range(2):
            request = _request(tools=[_tool_spec()], task_category="conversation")
            if stream:
                assert [c.text async for c in provider.stream_events(request)] == ["ok"]
            else:
                assert (await provider.complete(request)).content == "ok"
    assert sent == [True, None, None]
