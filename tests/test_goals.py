"""Standing goals: lifecycle, judge loop, tools, commands and isolation.

Everything runs offline against the isolated SQLite database from conftest and
a scripted in-process provider; no network or real model is involved.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from leo import db
from leo.commands import UNAVAILABLE, create_registry
from leo.commands.registry import CommandStatus
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import (
    GoalStatus,
    ModelResponse,
    RiskLevel,
    ToolCall,
    TurnContext,
    turn_context,
)
from leo.core import LeoApp
from leo.events import EventBus
from leo.goals import GoalService
from leo.security.permissions import PermissionManagerImpl
from leo.tools import ToolExecutorImpl, ToolRegistry
from leo.tools import goal_tools


def verdict(done: bool, confidence: float = 0.9, reason: str = "evidence in transcript") -> str:
    return json.dumps({"done": done, "reason": reason, "confidence": confidence})


class ScriptedProvider:
    """Minimal ModelProvider double: one scripted reply per complete()."""

    name = "scripted"

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.requests: list[object] = []

    async def complete(self, request: object) -> ModelResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return ModelResponse(content=str(reply), model="scripted-1", provider="scripted")

    async def stream(self, request: object):
        yield ""


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    events = EventBus()
    continuations: list[tuple[object, str]] = []

    async def enqueue(goal: object, prompt: str) -> None:
        continuations.append((goal, prompt))

    service = GoalService(settings, events, enqueue_continuation=enqueue)
    return SimpleNamespace(
        settings=settings, events=events, service=service, continuations=continuations
    )


@pytest.fixture
def mock_settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        fallback="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


# ----------------------------------------------------------------- lifecycle


async def test_create_status_pause_resume_clear_are_durable(env):
    service = env.service
    goal = await service.create("conv-a", "ship the feature", criteria=["tests pass"])
    assert goal.status is GoalStatus.ACTIVE
    assert (await service.status("conv-a")).id == goal.id
    assert await service.status("conv-b") is None

    paused = await service.pause("conv-a")
    assert paused.status is GoalStatus.PAUSED
    resumed = await service.resume("conv-a")
    assert resumed.status is GoalStatus.ACTIVE
    cleared = await service.clear("conv-a")
    assert cleared.status is GoalStatus.CLEARED
    assert await service.status("conv-a") is None

    row = await db.fetchone("SELECT status FROM goals WHERE id=?", (goal.id,))
    assert row["status"] == "cleared"
    topics = {event.topic for event in await env.events.history(limit=50)}
    assert {"goal.created", "goal.paused", "goal.updated"} <= topics


async def test_a_new_goal_supersedes_the_live_one(env):
    first = await env.service.create("conv-a", "first objective")
    second = await env.service.create("conv-a", "second objective")
    assert second.id != first.id
    old = await env.service.store.get(first.id)
    assert old is not None and old.status is GoalStatus.CLEARED
    live = await env.service.status("conv-a")
    assert live is not None and live.id == second.id


async def test_criteria_management(env):
    await env.service.create("conv-a", "goal")
    added = await env.service.add_criteria("conv-a", ["first", "second", "first"])
    assert added.criteria == ["first", "second"]
    removed = await env.service.remove_criteria("conv-a", 1)
    assert removed.criteria == ["second"]
    with pytest.raises(ValueError):
        await env.service.remove_criteria("conv-a", 5)
    cleared = await env.service.clear_criteria("conv-a")
    assert cleared.criteria == []


# --------------------------------------------------------------------- judge


async def test_judge_marks_done_only_on_a_valid_confident_verdict(env):
    await env.service.create("conv-a", "finish the report")
    env.service.judge.provider = ScriptedProvider([verdict(True, 0.92)])
    decision = await env.service.after_turn(
        "conv-a", transcript="assistant: report written and verified", tokens_used=10
    )
    assert decision.done and not decision.judge_failed
    goal = await env.service.latest("conv-a")
    assert goal.status is GoalStatus.COMPLETED
    assert goal.completed_at
    assert await env.events.history("goal.completed")
    audit = await db.fetchall("SELECT * FROM audit_log WHERE action='goal.judge'")
    assert audit and json.loads(audit[0]["metadata"])["done"] is True


@pytest.mark.parametrize(
    "reply",
    [
        "this is not json",
        "verdict: " + verdict(True, 0.95),
        json.dumps({"done": True, "reason": "looks good"}),
        json.dumps({"done": True, "reason": "x", "confidence": 0.9, "extra": 1}),
        json.dumps({"done": "yes", "reason": "x", "confidence": 0.9}),
        json.dumps({"done": True, "reason": "x", "confidence": 0.2}),
    ],
)
async def test_malformed_or_low_confidence_verdicts_never_complete(env, reply):
    await env.service.create("conv-a", "do the thing")
    env.service.judge.provider = ScriptedProvider([reply])
    decision = await env.service.after_turn(
        "conv-a", transcript="assistant: maybe partially done", tokens_used=1
    )
    assert not decision.done
    goal = await env.service.latest("conv-a")
    assert goal.status is not GoalStatus.COMPLETED


async def test_fenced_json_is_accepted(env):
    await env.service.create("conv-a", "goal")
    fenced = "```json\n" + verdict(True, 0.95) + "\n```"
    env.service.judge.provider = ScriptedProvider([fenced])
    decision = await env.service.after_turn("conv-a", transcript="done", tokens_used=0)
    assert decision.done


async def test_judge_failure_does_not_complete_and_pauses(env):
    await env.service.create("conv-a", "do it")
    env.service.judge.provider = ScriptedProvider([RuntimeError("provider down")])
    decision = await env.service.after_turn(
        "conv-a", transcript="assistant: partial", tokens_used=5
    )
    assert decision.judge_failed and not decision.done
    goal = await env.service.latest("conv-a")
    assert goal.status is GoalStatus.PAUSED
    assert await env.events.history("goal.paused")


async def test_no_provider_fails_closed(env):
    await env.service.create("conv-a", "do it")
    decision = await env.service.after_turn("conv-a", transcript="anything", tokens_used=0)
    assert decision.judge_failed and not decision.done
    assert (await env.service.latest("conv-a")).status is GoalStatus.PAUSED


# ------------------------------------------------------- continuation budgets


async def test_continuation_cap_pauses_and_emits_exhausted(env):
    await env.service.create("conv-a", "long job", max_continuations=2)
    env.service.judge.provider = ScriptedProvider(
        [verdict(False), verdict(False), verdict(False)]
    )
    first = await env.service.after_turn("conv-a", transcript="t1", tokens_used=1)
    assert first.continued and first.continuation == 1
    second = await env.service.after_turn("conv-a", transcript="t2", tokens_used=1)
    assert second.continued and second.continuation == 2
    third = await env.service.after_turn("conv-a", transcript="t3", tokens_used=1)
    assert third.exhausted and not third.continued

    assert len(env.continuations) == 2
    assert all(
        "Continue toward the standing goal" in prompt
        for _, prompt in env.continuations
    )
    goal = await env.service.latest("conv-a")
    assert goal.status is GoalStatus.PAUSED
    assert goal.continuation_count == 2
    exhausted = await env.events.history("goal.exhausted")
    assert exhausted and exhausted[0].payload["limit"] == "max_continuations"


async def test_token_budget_exhaustion_pauses_before_another_judge_call(env):
    await env.service.create("conv-a", "bounded", token_budget=100)
    provider = ScriptedProvider([verdict(False), verdict(False)])
    env.service.judge.provider = provider
    first = await env.service.after_turn("conv-a", transcript="t", tokens_used=60)
    assert first.continued
    second = await env.service.after_turn("conv-a", transcript="t", tokens_used=50)
    assert second.exhausted
    # The second pass refused before spending another judge call.
    assert len(provider.requests) == 1
    goal = await env.service.latest("conv-a")
    assert goal.status is GoalStatus.PAUSED and goal.tokens_used >= 100
    exhausted = await env.events.history("goal.exhausted")
    assert exhausted and exhausted[0].payload["limit"] == "token_budget"


async def test_judge_token_usage_counts_against_the_budget(env):
    await env.service.create("conv-a", "bounded", token_budget=100)

    class HeavyJudge(ScriptedProvider):
        async def complete(self, request):
            response = await super().complete(request)
            response.usage.total_tokens = 90
            return response

    env.service.judge.provider = HeavyJudge([verdict(False)])
    decision = await env.service.after_turn("conv-a", transcript="t", tokens_used=20)
    # 20 turn tokens + 90 judge tokens crosses the 100-token budget.
    assert decision.exhausted
    goal = await env.service.latest("conv-a")
    assert goal.status is GoalStatus.PAUSED and goal.tokens_used == 110


# ----------------------------------------------------------- app integration


async def test_goal_survives_a_fresh_app_instance(mock_settings):
    first = LeoApp(mock_settings)
    await first.initialize()
    created = await first.goals.create("conv-persist", "keep me", criteria=["c1"])
    await first.shutdown()

    second = LeoApp(mock_settings)
    await second.initialize()
    found = await second.goals.status("conv-persist")
    assert found is not None and found.id == created.id
    assert found.criteria == ["c1"]
    await second.shutdown()


async def test_goals_are_isolated_per_conversation(env):
    a = await env.service.create("conv-a", "goal a")
    b = await env.service.create("conv-b", "goal b")
    await env.service.pause("conv-a")
    assert (await env.service.status("conv-a")).status is GoalStatus.PAUSED
    assert (await env.service.status("conv-b")).status is GoalStatus.ACTIVE
    assert (await env.service.clear("conv-b")).id == b.id
    assert (await env.service.status("conv-a")).id == a.id
    listed = await env.service.list(conversation_id="conv-a")
    assert [item.id for item in listed] == [a.id]


async def test_app_judges_after_a_chat_turn_and_fails_closed_on_mock(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()
    try:
        await app.goals.create("conv-app", "finish the work")
        await app.ask("do the work", channel="cli", conversation_id="conv-app")
        goal = await app.goals.status("conv-app")
        # The mock provider cannot produce strict judge JSON: fail closed.
        assert goal is not None and goal.status is GoalStatus.PAUSED
        judged = await app.events.history("goal.judged")
        assert judged and judged[0].payload["judge_failed"] is True
    finally:
        await app.shutdown()


async def test_app_completes_a_goal_on_a_confident_judge(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()
    try:
        await app.goals.create("conv-done", "finish the work")
        app.goals.judge.provider = ScriptedProvider([verdict(True, 0.95)])
        await app.ask("done it", channel="cli", conversation_id="conv-done")
        goal = await app.goals.latest("conv-done")
        assert goal.status is GoalStatus.COMPLETED
    finally:
        await app.shutdown()


async def test_app_enqueues_a_continuation_turn(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()
    try:
        await app.goals.create(
            "conv-cont", "keep working", max_continuations=1, token_budget=200_000
        )
        app.goals.judge.provider = ScriptedProvider(
            [verdict(False), verdict(True, 0.99)]
        )
        await app.ask("step one", channel="cli", conversation_id="conv-cont")
        while app._goal_tasks:
            await asyncio.gather(*list(app._goal_tasks), return_exceptions=True)
        goal = await app.goals.latest("conv-cont")
        assert goal.status is GoalStatus.COMPLETED
        rows = await db.fetchall(
            "SELECT content FROM messages WHERE conversation_id=? AND role='user' ORDER BY id",
            ("conv-cont",),
        )
        assert any("Continue toward the standing goal" in row["content"] for row in rows)
    finally:
        await app.shutdown()


async def test_harness_turns_never_trigger_the_judge(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()
    try:
        await app.goals.create("conv-harness", "keep going")
        await app.ask("hello", channel="test", conversation_id="conv-harness")
        assert await app.events.history("goal.judged") == []
        goal = await app.goals.status("conv-harness")
        assert goal is not None and goal.status is GoalStatus.ACTIVE
    finally:
        await app.shutdown()


async def test_only_attended_conversation_sources_are_judged(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()
    try:
        chat = TurnContext(conversation_id="conv-x", channel="cli", surface="chat")
        scheduled = TurnContext(
            conversation_id="conv-x", channel="local", surface="chat",
            source="scheduled",
        )
        agent = TurnContext(
            conversation_id="conv-x", channel="local", surface="chat",
            source="agent",
        )
        harness = TurnContext(conversation_id="conv-x", channel="test", surface="chat")
        assert app._goal_judge_eligible(chat, "conv-x")
        assert not app._goal_judge_eligible(scheduled, "conv-x")
        assert not app._goal_judge_eligible(agent, "conv-x")
        assert not app._goal_judge_eligible(harness, "conv-x")
    finally:
        await app.shutdown()


# ----------------------------------------------------------------------- tools


async def test_goal_tools_register_and_execute_through_the_executor(env):
    permissions = PermissionManagerImpl(env.settings, env.events)
    registry = ToolRegistry()
    registered = goal_tools.register(registry, services={"goals": env.service})
    assert registered == ["get_goal", "create_goal", "update_goal"]
    specs = {spec.name: spec for spec in registry.list_specs()}
    assert specs["get_goal"].risk is RiskLevel.LOW
    assert specs["create_goal"].risk is RiskLevel.MEDIUM
    assert specs["update_goal"].risk is RiskLevel.MEDIUM
    assert specs["get_goal"].permissions == ["goals:read"]
    assert specs["update_goal"].permissions == ["goals:write"]
    assert specs["create_goal"].input_schema["required"] == ["text"]

    executor = ToolExecutorImpl(
        registry, permissions, env.events, env.settings,
        services={"goals": env.service},
    )
    turn = TurnContext(conversation_id="conv-tools", channel="cli", surface="chat")
    with turn_context(turn):
        created = await executor.execute(
            ToolCall(
                name="create_goal",
                arguments={"text": "tool goal", "criteria": ["done"]},
                actor="chat:cli",
            )
        )
        assert created.success and created.error is None, created.error
        goal_id = created.output["goal"]["goal_id"]
        assert created.output["goal"]["conversation_id"] == "conv-tools"

        fetched = await executor.execute(
            ToolCall(name="get_goal", arguments={}, actor="chat:cli")
        )
        assert fetched.output["goal"]["goal_id"] == goal_id

        updated = await executor.execute(
            ToolCall(name="update_goal", arguments={"action": "pause"}, actor="chat:cli")
        )
        assert updated.output["goal"]["status"] == "paused"

        # Declared capabilities are enforced: an explicit empty grant set
        # denies the write before the handler runs.
        denied = await executor.execute(
            ToolCall(
                name="create_goal", arguments={"text": "nope"}, actor="chat:cli"
            ),
            grants=[],
        )
        assert not denied.success and denied.decision == "permission_denied"

    recorded = await db.fetchall("SELECT tool,decision FROM tool_calls")
    assert {row["tool"] for row in recorded} >= {"create_goal", "get_goal", "update_goal"}
    audit = await db.fetchall("SELECT action FROM audit_log WHERE action='tool.execute'")
    assert audit


async def test_goal_tools_require_a_conversation(env):
    registry = ToolRegistry()
    goal_tools.register(registry, services={"goals": env.service})
    permissions = PermissionManagerImpl(env.settings, env.events)
    executor = ToolExecutorImpl(
        registry, permissions, env.events, env.settings,
        services={"goals": env.service},
    )
    result = await executor.execute(
        ToolCall(name="get_goal", arguments={}, actor="chat:cli")
    )
    assert not result.success
    assert "conversation" in str(result.error)


# -------------------------------------------------------------------- commands


async def test_goal_and_subgoal_commands_are_implemented():
    names = {name for name, *_ in UNAVAILABLE}
    assert "goal" not in names and "subgoal" not in names
    registry = create_registry()
    assert registry.get("goal").available
    assert registry.get("subgoal").available
    assert callable(registry.get("goal").handler)


async def test_goal_commands_manage_one_conversation(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()

    async def call(text: str):
        return await app.commands.dispatch(
            text, app=app, principal="chat", surface="chat", channel="cli",
            conversation_id="conv-cmd",
        )

    try:
        created = await call("/goal ship the release")
        assert created.status is CommandStatus.OK, created.message
        assert (await app.goals.status("conv-cmd")).text == "ship the release"

        added = await call("/subgoal all tests pass")
        assert added.status is CommandStatus.OK
        removed = await call("/subgoal remove 1")
        assert removed.status is CommandStatus.OK
        await call("/subgoal all tests pass")

        status = await call("/goal status")
        assert status.status is CommandStatus.OK
        assert "1 criteria" in status.message

        paused = await call("/goal pause")
        assert paused.status is CommandStatus.OK
        assert (await app.goals.status("conv-cmd")).status is GoalStatus.PAUSED

        resumed = await call("/goal resume")
        assert resumed.status is CommandStatus.OK
        assert (await app.goals.status("conv-cmd")).status is GoalStatus.ACTIVE

        cleared = await call("/goal clear")
        assert cleared.status is CommandStatus.OK
        assert await app.goals.status("conv-cmd") is None
        assert (await app.goals.latest("conv-cmd")).status is GoalStatus.CLEARED
    finally:
        await app.shutdown()
