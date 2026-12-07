"""A scheduled run's prompt states the unattended constraint.

Regression: a weigh-in reminder tried `write_file` for a design document, was
denied by the unattended gate, and delivered the *design* as its answer.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from leo.agents.engine import AgentEngine, AgentRequest
from leo.contracts import AgentSpec


class _CaptureRouter:
    """Records the ModelRequest and returns a plain answer."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.providers: dict[str, Any] = {}

    async def complete(self, request: Any) -> Any:
        self.requests.append(request)
        return SimpleNamespace(content="Monday weigh-in: 89 kg.", tool_calls=[])


def _spec() -> AgentSpec:
    return AgentSpec(
        id="research",
        name="the research agent",
        purpose="Gather and summarize sources.",
        capabilities=["web_research"],
        tool_permissions=[],
    )


async def _async_none(*args: Any, **kwargs: Any) -> Any:
    return None


async def _async_empty(*args: Any, **kwargs: Any) -> list[Any]:
    return []


def _engine(router: Any) -> AgentEngine:
    engine = AgentEngine.__new__(AgentEngine)
    engine.router = router
    engine.tools = None  # no tool registry: the scoped view is empty
    engine.settings = SimpleNamespace(
        agents=SimpleNamespace(max_tool_rounds=4, verify_scheduled=False)
    )
    engine._shared = {}
    return engine


def _prompt(router: _CaptureRouter) -> str:
    request = router.requests[0]
    return "\n".join(str(message.content) for message in request.messages)


async def _run(router: _CaptureRouter, context: dict[str, Any]) -> None:
    engine = _engine(router)
    request = AgentRequest(objective="Monday weigh-in: note your weight", context=context)
    await engine._model_worker(_spec(), request, context)


@pytest.mark.asyncio
async def test_a_scheduled_run_is_told_it_is_unattended() -> None:
    router = _CaptureRouter()
    await _run(router, {"unattended": "scheduled"})

    prompt = _prompt(router)
    assert "No operator is attached to this run" in prompt
    # The failure mode was answering with a design instead of the deliverable.
    assert "never a plan, design or proposal" in prompt
    assert "writes, shells, outbound sends" in prompt
    # The prompt must agree with the gate. ``web_search`` is MEDIUM and is NOT
    # in _UNATTENDED_ALLOWED_TOOLS, so promising "web" would send the model into
    # a denial loop — the exact failure this constraint exists to prevent.
    assert "web search and file edits are refused" in prompt
    assert "(read/web/HTTP fetch) are allowed" not in prompt


@pytest.mark.asyncio
async def test_an_attended_run_is_not_warned() -> None:
    router = _CaptureRouter()
    await _run(router, {})

    prompt = _prompt(router)
    assert "No operator is attached" not in prompt


@pytest.mark.asyncio
async def test_a_scheduled_run_uses_the_agent_the_schedule_chose() -> None:
    """A planner re-selection created two failed children for one reminder.

    The schedule's owner must win, even when the objective reads like a task
    the keyword matcher would hand to a specialist.
    """
    engine = AgentEngine.__new__(AgentEngine)
    engine.tools = None
    engine.router = SimpleNamespace(providers={})
    engine._shared = {}

    chosen = await engine._select_agent(
        "note your weight and design a tracker", {"owner_agent": "research"}
    )
    assert chosen == "research"


@pytest.mark.asyncio
async def test_without_a_pinned_owner_the_matcher_still_runs() -> None:
    """No owner_agent: existing selection behaviour is unchanged."""
    engine = AgentEngine.__new__(AgentEngine)
    engine.tools = None
    engine.router = SimpleNamespace(providers={})
    engine._shared = {}
    engine.registry = SimpleNamespace(
        get=_async_none, list=_async_empty, loaded_specialist_ids=set()
    )

    chosen = await engine._select_agent("investigate this", {})
    assert chosen == "general"


@pytest.mark.asyncio
async def test_an_owner_less_scheduled_run_is_not_keyword_routed() -> None:
    """7 of 8 live schedules carry no owner_agent, so the pin alone is a no-op.

    Without this guard, next Monday's weigh-in prompt ("note your weight and
    design a tracker") still matches the ``design`` keyword and lands on the
    architecture agent, which needs evidence and fails.
    """
    engine = AgentEngine.__new__(AgentEngine)
    engine.tools = None
    engine.router = SimpleNamespace(providers={})
    engine._shared = {}

    chosen = await engine._select_agent(
        "note your weight and design a tracker", {"unattended": "scheduled"}
    )
    assert chosen == "general"
