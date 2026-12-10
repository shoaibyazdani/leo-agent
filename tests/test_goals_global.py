"""Operator-scoped goals: migration, list/plan surfaces and continuation policy.

The existing conversation loop is covered by ``test_goals.py``; this file pins
the new scope boundary: operator goals are a global list that is never
auto-continued, while the post-turn judge/continuation loop for conversation
goals is unchanged. Everything runs offline against isolated SQLite databases
and scripted in-process providers.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from leo import db
from leo.commands import create_registry
from leo.commands.registry import CommandStatus
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import (
    GoalScope,
    GoalStatus,
    ModelResponse,
    RiskLevel,
    ToolCall,
    TurnContext,
    turn_context,
    utcnow,
)
from leo.core import LeoApp
from leo.events import EventBus
from leo.goals import GoalService
from leo.interfaces import api as api_module
from leo.security.permissions import PermissionManagerImpl
from leo.tools import ToolExecutorImpl, ToolRegistry
from leo.tools import goal_tools


def verdict(done: bool, confidence: float = 0.9, reason: str = "evidence") -> str:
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
async def env():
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


@pytest.fixture
async def api_app(mock_settings, monkeypatch):
    app = LeoApp(mock_settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


# ------------------------------------------------------------------ migration


async def test_legacy_goals_table_migrates_idempotently(tmp_path):
    legacy_path = tmp_path / "legacy.db"
    db.set_db_path(legacy_path)
    # The pre-scope shape: conversation_id is NOT NULL and there is no scope.
    await db.execute(
        """CREATE TABLE goals (
          id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, text TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'active',
          criteria TEXT NOT NULL DEFAULT '[]',
          continuation_count INTEGER NOT NULL DEFAULT 0,
          max_continuations INTEGER NOT NULL DEFAULT 0,
          token_budget INTEGER NOT NULL DEFAULT 0,
          tokens_used INTEGER NOT NULL DEFAULT 0,
          last_reason TEXT NOT NULL DEFAULT '',
          last_confidence REAL NOT NULL DEFAULT 0,
          metadata TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT
        )"""
    )
    await db.execute(
        "CREATE INDEX idx_goals_conversation "
        "ON goals(conversation_id, status, created_at)"
    )
    await db.execute(
        "CREATE UNIQUE INDEX uq_goals_one_live_per_conversation "
        "ON goals(conversation_id) WHERE status IN ('active','paused')"
    )
    stamp = utcnow()
    await db.execute(
        "INSERT INTO goals(id,conversation_id,text,status,criteria,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        ("goal_legacy", "conv-legacy", "old objective", "active", '["step"]', stamp, stamp),
    )

    await db.initialize()
    row = await db.fetchone("SELECT * FROM goals WHERE id='goal_legacy'")
    assert row["scope"] == "conversation"
    assert row["conversation_id"] == "conv-legacy"
    assert row["text"] == "old objective"
    columns = {item["name"]: item for item in await db.fetchall("PRAGMA table_info(goals)")}
    assert "scope" in columns
    assert columns["conversation_id"]["notnull"] == 0

    # A nullable link lets operator goals have no conversation at all, and the
    # live-uniqueness index only covers conversation goals.
    await db.execute(
        "INSERT INTO goals(id,text,scope,created_at,updated_at) VALUES(?,?,?,?,?)",
        ("goal_operator", "global objective", "operator", stamp, stamp),
    )
    await db.execute(
        "INSERT INTO goals(id,conversation_id,text,scope,status,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?)",
        ("goal_linked", "conv-legacy", "linked objective", "operator", "active", stamp, stamp),
    )

    # Running the migration again changes nothing and keeps every row.
    await db.initialize()
    ids = {
        item["id"]
        for item in await db.fetchall("SELECT id FROM goals ORDER BY id")
    }
    assert ids == {"goal_legacy", "goal_linked", "goal_operator"}
    tables = {
        item["name"]
        for item in await db.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('goals','goals_legacy')"
        )
    }
    assert tables == {"goals"}
    assert (await db.fetchone("SELECT scope FROM goals WHERE id='goal_linked'"))["scope"] == "operator"


# ------------------------------------------------------------ operator list


async def test_operator_goal_crud_lifecycle_and_plan_edits(env):
    service = env.service
    goal = await service.create_operator(
        "ship wave 1", criteria=["plan", "implement"], metadata={"source": "test"}
    )
    assert goal.scope is GoalScope.OPERATOR
    assert goal.conversation_id is None
    assert goal.criteria == ["plan", "implement"]

    assert [item.id for item in await service.list(scope="operator")] == [goal.id]
    assert await service.list(scope="conversation") == []
    assert (await service.get(goal.id)).text == "ship wave 1"

    paused = await service.pause_goal(goal.id)
    assert paused.status is GoalStatus.PAUSED
    with pytest.raises(ValueError):
        await service.pause_goal(goal.id)

    resumed = await service.resume_goal(goal.id)
    assert resumed.status is GoalStatus.ACTIVE

    edited = await service.update_goal(goal.id, text="ship wave 1b", criteria=["done"])
    assert edited.text == "ship wave 1b"
    assert edited.criteria == ["done"]

    completed = await service.complete_goal(goal.id)
    assert completed.status is GoalStatus.COMPLETED
    assert completed.completed_at
    with pytest.raises(ValueError):
        await service.resume_goal(goal.id)
    with pytest.raises(KeyError):
        await service.pause_goal("goal_missing")


async def test_operator_goal_does_not_hijack_a_conversations_goal(env):
    service = env.service
    chat_goal = await service.create("conv-shared", "chat objective")
    linked = await service.create_operator("operator objective", conversation_id="conv-shared")
    assert linked.conversation_id == "conv-shared"
    assert (await service.status("conv-shared")).id == chat_goal.id
    assert (await service.latest("conv-shared")).id == chat_goal.id


# ------------------------------------------------------ continuation policy


async def test_operator_judge_records_progress_without_continuing(env):
    service = env.service
    goal = await service.create_operator("finish the plan")
    service.judge.provider = ScriptedProvider([verdict(False, reason="step one done")])

    decision = await service.judge_goal(goal.id, transcript="assistant: step one done")
    assert not decision.done and not decision.continued
    stored = await service.get(goal.id)
    assert stored.status is GoalStatus.ACTIVE
    assert stored.continuation_count == 0
    assert stored.last_reason == "step one done"
    assert env.continuations == []
    audit = await db.fetchall(
        "SELECT decision FROM audit_log WHERE action='goal.judge' AND resource=?",
        (f"goal:{goal.id}",),
    )
    assert audit and audit[0]["decision"] == "progress"

    service.judge.provider = ScriptedProvider([verdict(True, 0.95, "all steps verified")])
    done = await service.judge_goal(goal.id)
    assert done.done
    final = await service.get(goal.id)
    assert final.status is GoalStatus.COMPLETED
    assert final.continuation_count == 0


async def test_operator_judge_failure_pauses_instead_of_completing(env):
    service = env.service
    goal = await service.create_operator("brittle plan")
    service.judge.provider = ScriptedProvider([RuntimeError("provider down")])
    decision = await service.judge_goal(goal.id, transcript="partial")
    assert decision.judge_failed and not decision.done
    assert (await service.get(goal.id)).status is GoalStatus.PAUSED
    assert await env.events.history("goal.paused")


async def test_conversation_judge_continuation_is_unchanged(env):
    service = env.service
    goal = await service.create("conv-loop", "keep going", max_continuations=2)
    linked = await service.create_operator("operator side", conversation_id="conv-loop")
    service.judge.provider = ScriptedProvider([verdict(False, reason="not yet")])

    decision = await service.after_turn("conv-loop", transcript="turn one", tokens_used=3)
    assert decision.continued
    assert decision.continuation == 1
    assert len(env.continuations) == 1
    continued_goal, prompt = env.continuations[0]
    assert continued_goal.id == goal.id
    assert "Continue toward the standing goal" in prompt
    assert (await service.status("conv-loop")).continuation_count == 1
    # The linked operator goal is never charged or continued by the chat loop.
    untouched = await service.get(linked.id)
    assert untouched.continuation_count == 0 and untouched.tokens_used == 0


# ------------------------------------------------------------- tool contract


async def test_goal_tool_contract_is_preserved(env):
    permissions = PermissionManagerImpl(env.settings, env.events)
    registry = ToolRegistry()
    assert goal_tools.register(registry, services={"goals": env.service}) == [
        "get_goal", "create_goal", "update_goal",
    ]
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
        assert created.success, created.error
        view = created.output["goal"]
        assert view["conversation_id"] == "conv-tools"
        assert {
            "goal_id", "conversation_id", "text", "status", "criteria",
            "continuation_count", "max_continuations", "token_budget",
            "tokens_used", "last_reason", "last_confidence", "created_at",
            "updated_at", "completed_at",
        } <= set(view)

        fetched = await executor.execute(
            ToolCall(name="get_goal", arguments={}, actor="chat:cli")
        )
        assert fetched.output["goal"]["goal_id"] == view["goal_id"]
        updated = await executor.execute(
            ToolCall(name="update_goal", arguments={"action": "pause"}, actor="chat:cli")
        )
        assert updated.output["goal"]["status"] == "paused"


# ------------------------------------------------------------------ HTTP API


async def test_goals_api_crud_plan_and_lifecycle(api_app):
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/goals", json={"text": "global plan", "criteria": ["step a"]}
        )
        assert created.status_code == 200, created.text
        goal = created.json()["goal"]
        assert goal["scope"] == "operator"
        assert goal["conversation_id"] is None
        assert goal["continuation"]["auto_continue"] is False
        goal_id = goal["id"]

        listed = await client.get("/goals")
        assert listed.status_code == 200
        body = listed.json()
        assert [item["id"] for item in body["goals"]] == [goal_id]
        assert body["continuation"]["operator"]["mode"] == "manual_progress"

        shown = await client.patch(f"/goals/{goal_id}", json={})
        assert shown.status_code == 200
        assert shown.json()["goal"]["criteria"] == ["step a"]

        edited = await client.patch(
            f"/goals/{goal_id}", json={"text": "renamed", "criteria": ["step b"]}
        )
        assert edited.status_code == 200
        assert edited.json()["goal"]["text"] == "renamed"
        assert edited.json()["goal"]["criteria"] == ["step b"]

        paused = await client.post(f"/goals/{goal_id}/pause")
        assert paused.status_code == 200
        assert paused.json()["goal"]["status"] == "paused"
        resumed = await client.post(f"/goals/{goal_id}/resume")
        assert resumed.status_code == 200
        assert resumed.json()["goal"]["status"] == "active"
        completed = await client.post(f"/goals/{goal_id}/complete")
        assert completed.status_code == 200
        assert completed.json()["goal"]["status"] == "completed"
        # A terminal goal refuses further edits with a conflict, not a 500.
        assert (await client.patch(f"/goals/{goal_id}", json={"text": "x"})).status_code == 409

        assert (await client.patch("/goals/goal_missing", json={"text": "x"})).status_code == 404
        assert (await client.post("/goals/goal_missing/pause")).status_code == 404
        assert (await client.post("/goals/goal_missing/resume")).status_code == 404
        assert (await client.post("/goals/goal_missing/complete")).status_code == 404
        assert (await client.post("/goals", json={"scope": "bogus", "text": "x"})).status_code == 400
        assert (
            await client.post("/goals", json={"scope": "conversation", "text": "x"})
        ).status_code == 400


async def test_goals_api_judge_is_progress_only(api_app):
    goal = await api_app.goals.create_operator("judge through the api")
    api_app.goals.judge.provider = ScriptedProvider([verdict(False, reason="half")])
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.patch(
            f"/goals/{goal.id}",
            json={"action": "judge", "transcript": "assistant: half done"},
        )
        assert response.status_code == 200, response.text
        decision = response.json()["decision"]
        assert decision["done"] is False and decision["continued"] is False
        stored = await api_app.goals.get(goal.id)
        assert stored.continuation_count == 0
        assert stored.last_reason == "half"
        assert stored.status is GoalStatus.ACTIVE


async def test_goals_api_requires_the_configured_token(api_app, monkeypatch):
    monkeypatch.setenv("LEO_API_TOKEN", "goals-token")
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/goals")).status_code == 401
        assert (await client.post("/goals", json={"text": "x"})).status_code == 401
        assert (
            await client.get("/goals", headers={"authorization": "Bearer wrong"})
        ).status_code == 401
        authorized = await client.get(
            "/goals", headers={"authorization": "Bearer goals-token"}
        )
        assert authorized.status_code == 200
        alternate = await client.post(
            "/goals", json={"text": "alt"}, headers={"x-leo-token": "goals-token"}
        )
        assert alternate.status_code == 200


# ------------------------------------------------------------- slash command


async def test_goals_slash_command_lists_shows_and_controls(mock_settings):
    app = LeoApp(mock_settings)
    await app.initialize()

    async def call(text: str):
        return await app.commands.dispatch(
            text, app=app, principal="chat", surface="chat", channel="cli",
            conversation_id="conv-cmd",
        )

    try:
        assert create_registry().get("goals").available
        created = await call("/goals new ship the wave")
        assert created.status is CommandStatus.OK, created.message
        goal = (await app.goals.list(scope="operator"))[0]

        listed = await call("/goals")
        assert listed.status is CommandStatus.OK
        assert "operator goals" in listed.message
        # The list prints a human handle (#1 + short id), not the full 32-char id.
        assert "#1" in listed.message and goal.id[:12] in listed.message

        shown = await call(f"/goals show {goal.id}")
        assert shown.status is CommandStatus.OK
        assert "plan:" in shown.message
        assert "continuation: manual" in shown.message

        paused = await call(f"/goals pause {goal.id}")
        assert paused.status is CommandStatus.OK
        assert (await app.goals.get(goal.id)).status is GoalStatus.PAUSED
        resumed = await call(f"/goals resume {goal.id}")
        assert resumed.status is CommandStatus.OK
        completed = await call(f"/goals complete {goal.id}")
        assert completed.status is CommandStatus.OK
        assert (await app.goals.get(goal.id)).status is GoalStatus.COMPLETED
    finally:
        await app.shutdown()


async def test_goals_list_handles_survive_a_status_filter(mock_settings):
    """#n is the position in the full list, never renumbered by --status (#239 review)."""
    app = LeoApp(mock_settings)
    await app.initialize()

    async def call(text: str):
        return await app.commands.dispatch(
            text, app=app, principal="chat", surface="chat", channel="cli",
            conversation_id="conv-cmd",
        )

    try:
        for text in ("alpha active", "beta done", "gamma active"):
            assert (await call(f"/goals new {text}")).status is CommandStatus.OK
        records = await app.goals.list(scope="operator")  # newest first
        done = await app.goals.resolve_operator(records[1].id)
        await app.goals.complete_goal(done.id)

        listed = await call("/goals list --status active")
        assert listed.status is CommandStatus.OK
        assert "#1 " in listed.message and "#3 " in listed.message
        assert "#2 " not in listed.message
    finally:
        await app.shutdown()
