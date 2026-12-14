"""End-to-end smoke tests for the composed LEO application."""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import RiskLevel, RiskReason
from leo.core import LeoApp


@pytest.fixture
def mock_settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        fallback="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


@pytest.mark.asyncio
async def test_app_initializes_and_all_engines_attached(mock_settings: Settings) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    health = await app.health()
    assert health["status"] == "ok"
    # Growth is visible from health: the database size is reported.
    assert health["storage"]["total_bytes"] > 0
    assert health["storage"]["page_size"] > 0
    assert health["tools"] >= 9
    assert health["skills"] >= 12
    expected_handlers = sum(
        1 for spec in await app.agent_registry.list(enabled_only=True)
        if callable(app.agent_registry.get_handler(spec.id))
    )
    assert health["agents"] == expected_handlers
    assert all(
        getattr(app, name) is not None
        for name in ("router", "registry", "executor", "memory", "search", "tasks", "scheduler", "agent_registry", "agent_engine", "skills", "factory", "gateway")
    )
    await app.shutdown()


@pytest.mark.asyncio
async def test_chat_records_conversation_and_usage(mock_settings: Settings) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    result = await app.ask("Hello LEO", channel="test")
    assert result["content"]
    assert result["provider"] == "mock"
    assert result["conversation_id"]
    assert (await app.router.usage_report())
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_persists_across_app_restarts(mock_settings: Settings) -> None:
    first = LeoApp(mock_settings)
    await first.initialize()
    record = await first.remember("The user prefers dark mode", tags=["preference"])
    await first.shutdown()

    second = LeoApp(mock_settings)
    await second.initialize()
    found = await second.search.search("dark mode", limit=3)
    assert any(m.id == record.id for m in found)
    await second.shutdown()


@pytest.mark.asyncio
async def test_safe_tool_calls_run_before_a_call_that_may_wait(mock_settings: Settings) -> None:
    """A pending card must not hold up unrelated steps in the same batch."""
    mock_settings.security.wait_for_approval = True
    app = LeoApp(mock_settings)
    await app.initialize()
    calls = [
        {"id": "gated", "name": "shell", "arguments": {"command": "git push --force origin main"}},
        {"id": "safe", "name": "read_file", "arguments": {"path": "README.md"}},
        {"id": "also-gated", "name": "shell", "arguments": {"command": "rm -rf build"}},
    ]

    ordered = await app._safe_calls_before_wait(calls)

    assert [call["id"] for call in ordered] == ["safe", "gated", "also-gated"]
    # The original batch is untouched: provider pairing still follows the ids.
    assert [call["id"] for call in calls] == ["gated", "safe", "also-gated"]
    await app.shutdown()


@pytest.mark.asyncio
async def test_no_approval_wait_keeps_the_models_order(mock_settings: Settings) -> None:
    mock_settings.security.wait_for_approval = True
    mock_settings.security.approval_mode = "off"  # no HIGH call will hold
    app = LeoApp(mock_settings)
    await app.initialize()
    calls = [
        {"id": "high", "name": "shell", "arguments": {"command": "git push --force origin main"}},
        {"id": "safe", "name": "read_file", "arguments": {"path": "README.md"}},
    ]

    assert [c["id"] for c in await app._safe_calls_before_wait(calls)] == ["high", "safe"]
    await app.shutdown()


@pytest.mark.asyncio
async def test_a_reviewable_call_does_not_trigger_a_reorder(
    mock_settings: Settings, monkeypatch
) -> None:
    """A smart reviewer may answer the call, so no human wait is predicted."""
    import leo.core.app as app_module

    mock_settings.security.wait_for_approval = True
    mock_settings.security.approval_mode = "smart"
    mock_settings.security.reviewer_enabled = True
    app = LeoApp(mock_settings)
    await app.initialize()

    async def reviewer(**_kwargs):
        return "allow", "fine"

    app.permissions.set_reviewer(reviewer)
    monkeypatch.setattr(
        app_module, "assess_call",
        lambda *_a, **_k: (RiskLevel.HIGH, RiskReason("localhost request", trustable=True)),
    )
    calls = [
        {"id": "maybe", "name": "shell", "arguments": {"command": "curl http://localhost"}},
        {"id": "safe", "name": "read_file", "arguments": {"path": "README.md"}},
    ]

    assert [c["id"] for c in await app._safe_calls_before_wait(calls)] == ["maybe", "safe"]
    await app.shutdown()


# --- memory recall: per-request opt-out and its precedence -----------------

class _CapturingRouter:
    """Record every ModelRequest the turn builds, then answer like a mock."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> Any:
        from leo.contracts import ModelResponse

        self.requests.append(request)
        return ModelResponse(content="done", model="mock", provider="mock")


async def _recall_app(monkeypatch, settings: Settings, router: _CapturingRouter) -> LeoApp:
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(app, "router", router)
    return app


def _prompt_text(request: Any) -> str:
    return "\n".join(message.content for message in request.messages)


@pytest.mark.asyncio
async def test_memory_recall_is_on_by_default(mock_settings, monkeypatch) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    await app.remember("The launch code word is orion")
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    result = await app.ask("what is the launch code word")
    assert any(m.name == "memory" for m in router.requests[0].messages)
    assert "orion" in _prompt_text(router.requests[0])
    assert result["memories_used"], result
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_recall_opt_out_per_request(mock_settings, monkeypatch) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    await app.remember("The launch code word is orion")
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    result = await app.ask("what is the launch code word", memory_recall=False)
    prompt = _prompt_text(router.requests[0])
    assert not any(m.name == "memory" for m in router.requests[0].messages)
    assert "orion" not in prompt
    assert result["memories_used"] == []
    # The stored memory is untouched: it is still there for the next turn.
    found = await app.search.search("launch code word", limit=3)
    assert any("orion" in record.content for record in found)
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_recall_opt_out_does_not_persist(mock_settings, monkeypatch) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    await app.remember("The launch code word is orion")
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    await app.ask("what is the launch code word", memory_recall=False)
    await app.ask("what is the launch code word")
    assert not any(m.name == "memory" for m in router.requests[0].messages)
    # The very next request with no flag recalls normally: nothing persisted.
    assert any(m.name == "memory" for m in router.requests[1].messages)
    assert "orion" in _prompt_text(router.requests[1])
    assert await app.recall_state.get(None) is None
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_recall_precedence_request_over_conversation(mock_settings, monkeypatch) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    await app.remember("The launch code word is orion")
    conversation_id = "conv_recall_precedence"
    # A conversation setting of "off" is overridden by an explicit request "on".
    await app.recall_state.set(conversation_id, False)
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    await app.ask(
        "what is the launch code word", conversation_id=conversation_id,
        memory_recall=True,
    )
    assert any(m.name == "memory" for m in router.requests[0].messages)
    # Without a request flag the conversation setting decides (off).
    await app.ask("what is the launch code word", conversation_id=conversation_id)
    assert not any(m.name == "memory" for m in router.requests[1].messages)
    # A different conversation is unaffected by that setting.
    await app.ask("what is the launch code word", conversation_id="conv_other")
    assert any(m.name == "memory" for m in router.requests[2].messages)
    await app.shutdown()


@pytest.mark.asyncio
async def test_memories_used_reports_only_injected_memories(mock_settings, monkeypatch) -> None:
    """`memories_used` is what the optimizer injected, not every search hit.

    A tight budget makes ``select_memories`` drop hits the search still
    returned; the response must list only the survivors, matching the
    streaming and terminal-error paths.
    """
    app = LeoApp(mock_settings)
    await app.initialize()
    for index in range(4):
        await app.remember(
            f"Project Apollo launch detail number {index}: staging checklist item {index}"
        )
    # A small budget keeps the memory share (a quarter) too small for all four.
    monkeypatch.setattr(app, "_context_budget", lambda *a, **k: 200)
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    result = await app.ask("apollo launch checklist staging")

    hits = await app.search.search(
        "apollo launch checklist staging", limit=5, conversation_id=None
    )
    injected = [m.id for m in app.context.select_memories(hits, 200)]
    assert len(hits) > len(injected), (len(hits), len(injected))
    assert result["memories_used"] == injected
    # And the prompt only carries those injected memories, never the rest.
    prompt = _prompt_text(router.requests[0])
    dropped = [m for m in hits if m.id not in injected]
    assert dropped
    assert all(m.content not in prompt for m in dropped)
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_recall_never_leaks_memory_text_when_disabled(mock_settings, monkeypatch) -> None:
    app = LeoApp(mock_settings)
    await app.initialize()
    await app.remember("Secret project codename: nightingale")
    router = _CapturingRouter()
    monkeypatch.setattr(app, "router", router)
    await app.ask("tell me about the project", memory_recall=False)
    assert "nightingale" not in _prompt_text(router.requests[0])
    await app.shutdown()


@pytest.mark.asyncio
async def test_memory_recall_skip_is_recorded_not_said(mock_settings, monkeypatch) -> None:
    from leo import db

    app = LeoApp(mock_settings)
    await app.initialize()
    result = await app.ask("hello there", memory_recall=False)
    # Nothing about the skipped recall appears in the reply.
    assert "recall" not in result["content"].lower()
    row = await db.fetchone(
        "SELECT value FROM metrics WHERE name='leo.memory.recall_skipped' ORDER BY id DESC LIMIT 1"
    )
    assert row is not None and float(row["value"]) == 1.0
    await app.shutdown()
