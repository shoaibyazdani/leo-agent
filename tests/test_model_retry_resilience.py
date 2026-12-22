"""Model retry resilience (issue #408): transport drops must not kill a turn.

Covers the three gaps: transport errors losing retryability when wrapped,
any emitted fragment killing retry/failover, and the turn loop treating a
model error as terminal. Retry unit is the model call, never the turn:
completed tools never re-run and approval cards are never duplicated.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, ModelRetryConfig, Settings
from leo.contracts import ChatMessage, ModelRequest, ModelResponse, StreamChunk, Usage
from leo.core import LeoApp
from leo.models.provider import (
    ModelError,
    ModelHTTPError,
    ModelTimeoutError,
    ModelTransportError,
    OpenAIProvider,
    RecoveryBudget,
    classify_model_error,
    is_failoverable_model_error,
    is_retryable_model_error,
    stream_error_kind,
)
from leo.models.router import ModelRouter


def _request(**kwargs) -> ModelRequest:
    return ModelRequest(
        messages=[ChatMessage(role="user", content="hi")], **kwargs
    )


def _config(**overrides) -> ModelProviderConfig:
    values = dict(
        kind="openai-compatible",
        base_url="https://example.invalid/v1",
        model="m",
        timeout_seconds=5,
    )
    values.update(overrides)
    return ModelProviderConfig(**values)


def _completion(text: str = "hello") -> dict:
    return {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }


def _sse(*events: dict) -> bytes:
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    return (body + "data: [DONE]\n\n").encode()


class _DropStream(httpx.AsyncByteStream):
    """Yield SSE chunks, then drop the connection mid-response."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        raise httpx.ReadError("")

    async def aclose(self) -> None:
        pass


def _provider(handler, sleeps: list[float] | None = None, **config) -> OpenAIProvider:
    async def sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    return OpenAIProvider(
        _config(**config),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        sleep=sleep,
        backoff_base=0,
    )


# --- taxonomy / config / budget -------------------------------------------


def test_classifier_taxonomy() -> None:
    cases = [
        (httpx.ReadError(""), "transport_drop"),
        (httpx.ConnectError(""), "transport_drop"),
        (httpx.ReadTimeout(""), "timeout"),
        (ModelTimeoutError("t"), "timeout"),
        (ModelTransportError("x"), "transport_drop"),
        (ModelHTTPError(429, "slow", retryable=True, retry_after=5), "rate_limit"),
        (ModelHTTPError(429, "quota exceeded", retryable=True), "auth_quota"),
        (ModelHTTPError(503, "down", retryable=True), "server"),
        (ModelHTTPError(408, "slow", retryable=True), "request_timeout_conflict"),
        (ModelHTTPError(401, "bad key"), "auth_quota"),
        (ModelHTTPError(400, "bad request"), "bad_request"),
        (asyncio.CancelledError(), "cancelled"),
    ]
    for exc, kind in cases:
        assert classify_model_error(exc) == kind, exc
    assert is_retryable_model_error(ModelTransportError("x"))
    assert not is_retryable_model_error(ModelHTTPError(401, "bad key"))
    assert not is_retryable_model_error(ModelHTTPError(400, "bad"))
    assert is_failoverable_model_error(ModelHTTPError(401, "bad key"))
    assert not is_failoverable_model_error(ModelHTTPError(400, "bad"))
    assert not is_failoverable_model_error(asyncio.CancelledError())
    # x-should-retry: false wins over the kind table.
    assert not is_retryable_model_error(
        ModelHTTPError(500, "down", retryable=False)
    )


def test_retry_config_defaults() -> None:
    retry = ModelRetryConfig()
    assert retry.max_retries == 3
    assert retry.backoff_base_seconds == 1.0
    assert retry.backoff_cap_seconds == 8.0
    assert retry.turn_recovery_budget_seconds == 90
    assert retry.turn_recovery_max_attempts == 8
    assert retry.retry_after_partial == "discard"
    assert retry.status_after_seconds == 5
    # Per-provider max_retries inherits the global default when unset.
    assert ModelProviderConfig().max_retries is None
    provider = _provider(lambda r: httpx.Response(200, json=_completion()))
    assert provider.max_retries == 3
    assert provider.backoff_base == 0  # explicit test override above


def test_recovery_budget_caps_attempts_and_time() -> None:
    now = {"t": 0.0}
    budget = RecoveryBudget(
        budget_seconds=90, max_attempts=3, status_after_seconds=5,
        clock=lambda: now["t"],
    )
    budget.begin_episode("primary")
    assert budget.can_retry()
    budget.note_retry_attempt("primary")
    budget.note_retry_attempt("backup")
    assert budget.attempts == 3
    assert not budget.can_retry(), "attempt cap"
    assert budget.providers_tried == ["primary", "backup"]

    budget2 = RecoveryBudget(
        budget_seconds=10, max_attempts=8, clock=lambda: now["t"]
    )
    budget2.begin_episode("primary")
    now["t"] = 11.0
    assert not budget2.can_retry(), "wall-clock cap"
    budget2.end_episode()
    now["t"] = 1_000.0
    assert budget2.elapsed() == 11.0, "recovery time accumulates, idle time does not"


# --- Gap 1: transport errors retry ----------------------------------------


@pytest.mark.asyncio
async def test_read_error_pre_output_retried_complete() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadError("")
        return httpx.Response(200, json=_completion("recovered"), request=request)

    provider = _provider(handler)
    response = await provider.complete(_request())
    assert response.content == "recovered"
    assert calls == 2, "ReadError pre-output must retry (Gap 1)"
    await provider.aclose()


@pytest.mark.asyncio
async def test_read_error_pre_output_retried_stream() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError("")
        return httpx.Response(
            200,
            content=_sse({"choices": [{"delta": {"content": "ok"},
                                        "finish_reason": "stop"}]}),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    provider = _provider(handler)
    chunks = [c async for c in provider.stream_events(_request())]
    assert [c.text for c in chunks if c.kind == "text"] == ["ok"]
    assert calls == 2
    await provider.aclose()


@pytest.mark.asyncio
async def test_transport_error_type_and_message_survive_wrapping() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("")

    provider = _provider(handler, max_retries=0)
    with pytest.raises(ModelTransportError) as caught:
        await provider.complete(_request())
    assert caught.value.retryable is True
    assert caught.value.kind == "transport_drop"
    assert "connection dropped" in str(caught.value)
    await provider.aclose()


# --- Gap 2: partial-output states ------------------------------------------


@pytest.mark.asyncio
async def test_drop_after_reasoning_only_discarded_and_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                stream=_DropStream([_sse(
                    {"choices": [{"delta": {"reasoning_summary": "thinking…"}}]}
                )]),
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        return httpx.Response(
            200,
            content=_sse(
                {"choices": [{"delta": {"reasoning_summary": "thinking…"}}]},
                {"choices": [{"delta": {"content": "answer"},
                              "finish_reason": "stop"}]},
            ),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    provider = _provider(handler)
    chunks = [
        c async for c in provider.stream_events(_request(reasoning_show=True))
    ]
    assert calls == 2
    assert [c.kind for c in chunks] == ["reasoning", "reset", "reasoning", "text"]
    assert "".join(c.text for c in chunks if c.kind == "text") == "answer"
    assert provider.last_content == "answer"
    await provider.aclose()


@pytest.mark.asyncio
async def test_drop_after_tool_fragment_executes_once() -> None:
    calls = 0
    partial_seen_during_backoff: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                stream=_DropStream([_sse({"choices": [{"delta": {"tool_calls": [
                    {"index": 0, "id": "call_1",
                     "function": {"name": "lookup", "arguments": '{"q":'}}
                ]}}]})]),
                headers={"content-type": "text/event-stream"},
                request=request,
            )
        return httpx.Response(
            200,
            content=_sse({"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_1",
                 "function": {"name": "lookup", "arguments": '{"q": "x"}'}}
            ]}, "finish_reason": "tool_calls"}]}),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    provider = _provider(handler)
    original_sleep = provider._sleep

    async def sleep(delay: float) -> None:
        # During the retry backoff no partial tool call may be visible:
        # nothing executed, nothing for the caller to act on.
        partial_seen_during_backoff.append(list(provider.last_tool_calls))
        await original_sleep(delay)

    provider._sleep = sleep
    provider.backoff_base = 0.01  # ensure the backoff sleep actually runs
    chunks = [c async for c in provider.stream_events(_request())]
    assert calls == 2
    assert partial_seen_during_backoff == [[]]
    assert len(provider.last_tool_calls) == 1
    assert provider.last_tool_calls[0]["name"] == "lookup"
    assert provider.last_tool_calls[0]["arguments"] == {"q": "x"}
    assert not [c for c in chunks if c.kind == "text"]
    await provider.aclose()


@pytest.mark.asyncio
async def test_drop_after_final_text_is_not_replayed_by_provider() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            stream=_DropStream([_sse(
                {"choices": [{"delta": {"content": "Hello wor"}}]}
            )]),
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    provider = _provider(handler)
    chunks = []
    with pytest.raises(ModelTransportError) as caught:
        async for chunk in provider.stream_events(_request()):
            chunks.append(chunk)
    assert calls == 1, "delivered final text must never replay"
    assert caught.value.partial_state == "final_text"
    assert caught.value.partial_text == "Hello wor"
    assert "".join(c.text for c in chunks) == "Hello wor"
    await provider.aclose()


# --- 429 Retry-After --------------------------------------------------------


@pytest.mark.asyncio
async def test_429_short_retry_after_waits_then_succeeds() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429, headers={"retry-after": "5"},
                json={"error": {"message": "slow down"}}, request=request,
            )
        return httpx.Response(200, json=_completion("ok"), request=request)

    provider = _provider(handler, sleeps=sleeps)
    response = await provider.complete(_request())
    assert response.content == "ok"
    assert sleeps == [5.0]
    await provider.aclose()


class _FakeProvider:
    def __init__(self, name, behavior, config):
        self.name = name
        self.model = name
        self.config = config
        self.capabilities = frozenset(
            {"text", "streaming", "tools", "structured", "usage"}
        )
        self.context_window = 128_000
        self.behavior = behavior
        self.calls = 0
        self.last_tool_calls = []
        self.last_content = ""
        self.last_reasoning = ""
        self.last_usage = Usage(estimated=True)
        self.last_finish_reason = "stop"

    async def complete(self, request):
        self.calls += 1
        if isinstance(self.behavior, BaseException):
            raise self.behavior
        return ModelResponse(
            content=f"answer from {self.name}", model=self.name,
            provider=self.name, usage=Usage(estimated=True),
        )

    async def stream_events(self, request):
        self.calls += 1
        for item in self.behavior:
            if isinstance(item, BaseException):
                raise item
            yield item
        self.last_content = "".join(
            i.text for i in self.behavior
            if isinstance(i, StreamChunk) and i.kind == "text"
        )


def _router_settings(**models) -> Settings:
    settings = Settings()
    configs = {
        name: ModelProviderConfig(kind="mock", model=name)
        for name in ("primary", "backup")
    }
    settings.models = ModelConfig(
        default="primary", fallback="backup", providers=configs,
        escalation_limit=0, **models,
    )
    return settings


def _router(settings, primary, backup) -> ModelRouter:
    return ModelRouter(
        settings, providers={"primary": primary, "backup": backup},
        now=lambda: 0.0,
    )


@pytest.mark.asyncio
async def test_429_long_retry_after_fails_over_immediately() -> None:
    settings = _router_settings()
    primary = _FakeProvider(
        "primary",
        ModelHTTPError(429, "slow down", retryable=True, retry_after=300),
        settings.models.providers["primary"],
    )
    backup = _FakeProvider(
        "backup", None, settings.models.providers["backup"]
    )
    router = _router(settings, primary, backup)
    response = await router.complete(_request())
    assert response.provider == "backup"
    assert primary.calls == 1 and backup.calls == 1


@pytest.mark.asyncio
async def test_router_failover_after_reasoning_only_partial() -> None:
    settings = _router_settings()
    primary = _FakeProvider(
        "primary",
        [StreamChunk(kind="reasoning", text="thinking…"),
         ModelTransportError("dropped")],
        settings.models.providers["primary"],
    )
    backup = _FakeProvider(
        "backup",
        [StreamChunk(kind="text", text="answer")],
        settings.models.providers["backup"],
    )
    router = _router(settings, primary, backup)
    chunks = [c async for c in router.stream_events(_request())]
    kinds = [c.kind for c in chunks]
    assert kinds == ["reasoning", "reset", "status", "text"]
    assert "switched to backup" in chunks[2].text
    assert "".join(c.text for c in chunks if c.kind == "text") == "answer"
    assert router.last_stream_content == "answer"
    assert router.last_stream_reasoning == ""


@pytest.mark.asyncio
async def test_router_bad_request_does_not_fail_over_auth_does() -> None:
    settings = _router_settings()
    primary = _FakeProvider(
        "primary", ModelHTTPError(400, "bad request"),
        settings.models.providers["primary"],
    )
    backup = _FakeProvider("backup", None, settings.models.providers["backup"])
    router = _router(settings, primary, backup)
    with pytest.raises(ModelHTTPError):
        await router.complete(_request())
    assert backup.calls == 0, "same request fails everywhere"

    primary2 = _FakeProvider(
        "primary", ModelHTTPError(401, "bad key"),
        settings.models.providers["primary"],
    )
    backup2 = _FakeProvider("backup", None, settings.models.providers["backup"])
    router2 = _router(settings, primary2, backup2)
    response = await router2.complete(_request())
    assert response.provider == "backup", "a different key/model may work"


@pytest.mark.asyncio
async def test_transport_drop_benches_provider_after_exhaustion() -> None:
    settings = _router_settings()
    primary = _FakeProvider(
        "primary", ModelTransportError("dropped"),
        settings.models.providers["primary"],
    )
    backup = _FakeProvider("backup", None, settings.models.providers["backup"])
    router = _router(settings, primary, backup)
    await router.complete(_request())
    await router.complete(_request())
    assert primary.calls == 1, "benched transport drop is skipped next call"
    assert backup.calls == 2


# --- user stop during backoff ----------------------------------------------


@pytest.mark.asyncio
async def test_user_stop_during_backoff_cancels_no_retry() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadError("")

    provider = OpenAIProvider(
        _config(),
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        backoff_base=60.0,  # real sleep; cancellation must interrupt it
    )
    task = asyncio.create_task(provider.complete(_request()))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1, "cancelled in backoff: no further attempt"
    await provider.aclose()


# --- Gap 3: turn-loop recovery, continuation, resume, approvals ------------


def _app_settings(**retry) -> Settings:
    settings = Settings()
    settings.max_chat_tool_rounds = 8
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
        retry=ModelRetryConfig(backoff_base_seconds=0, **retry),
    )
    return settings


@pytest.fixture
async def app():
    instance = LeoApp(_app_settings())
    await instance.initialize()
    yield instance
    await instance.shutdown()


class _DropThenContinueRouter:
    """Stream partial final text, drop, then continue on re-entry."""

    def __init__(self) -> None:
        self.calls = 0
        self.requests = []
        self.last_stream_provider = "fake"
        self.last_stream_tool_calls = []
        self.last_stream_content = ""
        self.last_stream_usage = Usage(estimated=True)
        self.last_stream_model = "fake"
        self.last_stream_finish_reason = "stop"

    async def stream_events(self, request):
        self.calls += 1
        self.requests.append(request)
        if self.calls == 1:
            yield StreamChunk(kind="text", text="Hello wor")
            error = ModelTransportError("connection dropped")
            error.partial_state = "final_text"
            error.partial_text = "Hello wor"
            raise error
        self.last_stream_content = "ld."
        yield StreamChunk(kind="text", text="ld.")


@pytest.mark.asyncio
async def test_final_text_drop_continues_without_duplication(app) -> None:
    router = _DropThenContinueRouter()
    app.router = router
    events = [e async for e in app.ask_stream("say hello", channel="test")]
    finished = [e for e in events if e.get("type") == "message.finished"]
    assert finished and finished[-1]["content"] == "Hello world."
    assert router.calls == 2
    second = router.requests[1].messages
    assert any(
        m.role == "assistant" and m.content == "Hello wor" for m in second
    ), "partial is carried as assistant context"
    assert any(
        m.role == "user" and "Continue exactly where you stopped" in m.content
        for m in second
    )


class _ToolThenDropRouter:
    """One calculator round, then every model call drops."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content="", model="fake", provider="fake",
                tool_calls=[{"id": "c1", "name": "calculator",
                             "arguments": {"expression": "21*2"}}],
                usage=Usage(estimated=True),
            )
        raise ModelTransportError("connection dropped mid-response")


class _AnswerRouter:
    def __init__(self) -> None:
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        return ModelResponse(
            content="The answer is 42.", model="fake", provider="fake",
            usage=Usage(estimated=True),
        )


@pytest.mark.asyncio
async def test_all_providers_drop_budget_terminal_then_continue_resumes() -> None:
    settings = _app_settings(turn_recovery_max_attempts=3)
    instance = LeoApp(settings)
    await instance.initialize()
    try:
        instance.router = _ToolThenDropRouter()
        result = await instance.ask(
            "What is 21 times 2?", channel="test",
            conversation_id="conv-drop-resume",
        )
        assert result["status"] == "error"
        assert "attempts" in result["content"]
        assert "continue" in result["content"]
        rows = await db.fetchall(
            "SELECT * FROM tool_calls WHERE tool='calculator'"
        )
        assert len(rows) == 1, "calculator executed exactly once"

        answer = _AnswerRouter()
        instance.router = answer
        resumed = await instance.ask(
            "continue", channel="test", conversation_id="conv-drop-resume"
        )
        assert resumed["content"] == "The answer is 42."
        rows = await db.fetchall(
            "SELECT * FROM tool_calls WHERE tool='calculator'"
        )
        assert len(rows) == 1, "resume must not re-run completed tools"
        sent = answer.requests[0].messages
        assert any(m.role == "tool" and "42" in m.content for m in sent), (
            "prior tool result replays into the resumed request"
        )
        assert any(
            m.role == "user" and "RESUME" in m.content for m in sent
        )
    finally:
        await instance.shutdown()


class _ApprovalThenDropRouter:
    """Approval-gated tool round, drop on the next model call, then answer."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content="", model="fake", provider="fake",
                tool_calls=[{"id": "s1", "name": "schedule_create",
                             "arguments": {
                                 "name": "trip-pack", "schedule": "in 2h",
                                 "prompt": "Pack for the trip.",
                             }}],
                usage=Usage(estimated=True),
            )
        if self.calls == 2:
            raise ModelTransportError("connection dropped")
        return ModelResponse(
            content="Reminder is waiting for your approval.",
            model="fake", provider="fake", usage=Usage(estimated=True),
        )


@pytest.mark.asyncio
async def test_approval_pending_drop_retry_mints_exactly_one_card(app) -> None:
    router = _ApprovalThenDropRouter()
    app.router = router
    result = await app.ask("Plan my trip", channel="tui")
    assert router.calls == 3, f"drop + retry must happen (result={result!r})"
    approvals = await db.fetchall(
        "SELECT * FROM approvals WHERE kind='schedule_create'"
    )
    assert len(approvals) == 1, "model retry must not mint a second card"


# --- review round: SSE classification, auth bench, terminal wording -------


def test_stream_error_kind_uses_provider_type() -> None:
    cases = [
        ({"type": "overloaded_error", "message": "Overloaded"}, "server"),
        ({"type": "api_error", "message": "boom"}, "server"),
        ({"type": "authentication_error", "message": "bad key"}, "auth_quota"),
        ({"type": "billing_error", "message": "no credit"}, "auth_quota"),
        ({"code": "insufficient_quota", "message": "quota"}, "auth_quota"),
        ({"type": "invalid_request_error", "message": "bad"}, "bad_request"),
        ({"code": "rate_limit_exceeded", "message": "slow"}, "rate_limit"),
        ({"code": "server_error", "message": "failed"}, "server"),
        ({"message": "something odd"}, "stream_parse"),
        (None, "stream_parse"),
    ]
    for detail, kind in cases:
        assert stream_error_kind(detail) == kind, detail


@pytest.mark.asyncio
async def test_sse_auth_error_not_retried_overloaded_is() -> None:
    calls = {"auth": 0, "overloaded": 0}

    def auth_handler(request: httpx.Request) -> httpx.Response:
        calls["auth"] += 1
        return httpx.Response(200, content=_sse(
            {"error": {"type": "authentication_error", "message": "bad key"}},
        ))

    provider = _provider(auth_handler)
    with pytest.raises(ModelError) as caught:
        [c async for c in provider.stream_events(_request())]
    assert classify_model_error(caught.value) == "auth_quota"
    assert not is_retryable_model_error(caught.value)
    assert is_failoverable_model_error(caught.value)
    assert calls["auth"] == 1, "auth SSE error is not same-provider retried"
    await provider.aclose()

    def overloaded_handler(request: httpx.Request) -> httpx.Response:
        calls["overloaded"] += 1
        if calls["overloaded"] == 1:
            return httpx.Response(200, content=_sse(
                {"error": {"type": "overloaded_error", "message": "Overloaded"}},
            ))
        return httpx.Response(200, content=_sse(
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        ))

    provider2 = _provider(overloaded_handler)
    chunks = [c async for c in provider2.stream_events(_request())]
    assert "".join(c.text for c in chunks if c.kind == "text") == "ok"
    assert calls["overloaded"] == 2, "overloaded SSE error retries"
    await provider2.aclose()


@pytest.mark.asyncio
async def test_deterministic_stream_error_bounded_across_layers() -> None:
    """Provider + router + turn loop together retry malformed data once."""
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=_sse(
            {"error": {"message": "garbled frame"}},
        ))

    settings = _router_settings()
    primary = _provider(handler)
    primary.name = "primary"
    primary.model = "primary"
    backup = _FakeProvider(
        "backup",
        [ModelTransportError("garbled", kind="stream_parse")],
        settings.models.providers["backup"],
    )
    router = ModelRouter(
        settings, providers={"primary": primary, "backup": backup},
        now=lambda: 0.0,
    )
    request = _request()
    with pytest.raises(ModelError) as caught:
        [c async for c in router.stream_events(request)]
    assert classify_model_error(caught.value) == "stream_parse"
    assert calls == 2, "initial attempt + exactly one parse retry"
    assert backup.calls == 0, "allowance spent: no router failover on top"
    # Turn loop must not re-enter either.
    from leo.models.provider import recovery_budget_for

    budget = recovery_budget_for(request)
    assert budget is not None
    assert LeoApp._recovery_decision(
        LeoApp.__new__(LeoApp), caught.value, budget
    ) == "terminal"
    await primary.aclose()


@pytest.mark.asyncio
async def test_auth_failure_does_not_bench_provider() -> None:
    settings = _router_settings()
    primary = _FakeProvider(
        "primary", ModelHTTPError(401, "bad key"),
        settings.models.providers["primary"],
    )
    backup = _FakeProvider("backup", None, settings.models.providers["backup"])
    router = _router(settings, primary, backup)
    await router.complete(_request())
    await router.complete(_request())
    assert primary.calls == 2, (
        "auth fails over but never benches: next turn sees the real auth "
        "error again (or succeeds after the key is fixed), not cooling down"
    )
    assert backup.calls == 2


def test_rate_limit_terminal_error_retryable_and_worded_by_kind() -> None:
    settings = _router_settings()
    primary = _FakeProvider("primary", None, settings.models.providers["primary"])
    backup = _FakeProvider("backup", None, settings.models.providers["backup"])
    router = _router(settings, primary, backup)
    terminal = router._terminal_error([
        ModelHTTPError(429, "slow", retryable=True, retry_after=30),
        ModelHTTPError(429, "slow", retryable=True, retry_after=60),
    ])
    assert classify_model_error(terminal) == "rate_limit"
    assert is_retryable_model_error(terminal), "resumable flag must agree"
    terminal.attempts = 3
    terminal.providers_tried = ["primary", "backup"]
    _, content = LeoApp._model_error_content(terminal)
    assert "rate limited" in content
    assert "kept dropping" not in content, "a 429 is not a dropped connection"
    assert "continue" in content


@pytest.mark.asyncio
async def test_rate_limit_terminal_row_resumable(app) -> None:
    error = ModelError(
        "every model tier is rate limited", code="model_rate_limited",
        kind="rate_limit", retryable=True,
    )
    error.attempts = 3
    error.providers_tried = ["primary", "backup"]
    conversation = "conv-rate-limit-terminal"
    await db.execute(
        "INSERT INTO conversations(id,channel,created_at,updated_at) "
        "VALUES(?,?,?,?)",
        (conversation, "test", "2026-12-22", "2026-12-22"),
    )
    result = await app._terminal_model_error(
        conversation, "test", error, [], 0,
    )
    row = await db.fetchone(
        "SELECT metadata FROM messages WHERE conversation_id=? "
        "ORDER BY created_at DESC LIMIT 1",
        (conversation,),
    )
    metadata = json.loads(row["metadata"])
    assert metadata["resumable"] is True
    assert "rate limited" in result["content"]
    assert "kept dropping" not in result["content"]
