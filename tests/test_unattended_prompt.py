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


@pytest.mark.asyncio
async def test_an_attended_run_is_not_warned() -> None:
    router = _CaptureRouter()
    await _run(router, {})

    prompt = _prompt(router)
    assert "No operator is attached" not in prompt
