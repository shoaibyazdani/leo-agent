"""Scheduled jobs deliver on a good result instead of failing strict verification."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo.config import Settings
from leo.core import LeoApp


class _Registry:
    def __init__(self, known: set[str]) -> None:
        self.known = known

    async def get(self, agent_id):
        if agent_id in self.known:
            return SimpleNamespace(id=agent_id)
        return None


class _Execution:
    def __init__(self) -> None:
        self.outcomes: list[dict] = []

    async def prepare_agent(self, *, task, context, extra_objective=None):
        return SimpleNamespace(objective=task.objective, context={})

    async def record_outcome(self, **kwargs):
        self.outcomes.append(kwargs)


class _Agents:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def delegate(self, objective, **kwargs):
        self.calls.append((objective, kwargs))
        return SimpleNamespace(
            model_dump=lambda mode="json": {
                "agent_id": kwargs.get("agent_id") or "research",
                "success": True,
                "output": "digest",
            }
        )


class _Engine:
    def __init__(self) -> None:
        self.completed: list[dict] = []

    async def complete(self, task_id, result, evidence, *, note=""):
        self.completed.append(
            {"task_id": task_id, "result": result, "evidence": evidence, "note": note}
        )


def _app(*, verify: bool, known: set[str]) -> SimpleNamespace:
    settings = Settings()
    settings.agents.verify_scheduled = verify
    return SimpleNamespace(
        settings=settings,
        agent_registry=_Registry(known),
        schedule_execution=_Execution(),
        agent_engine=_Agents(),
    )


async def _run(app: SimpleNamespace, owner: str = "research") -> dict:
    task = SimpleNamespace(id="task-1", objective="Compile the digest", owner_agent=owner)
    engine = _Engine()
    await LeoApp._run_schedule_agent(
        app, task, engine, {}, objective="Compile the digest"
    )
    return {
        "calls": app.agent_engine.calls,
        "completed": engine.completed,
        "outcomes": app.schedule_execution.outcomes,
    }


async def test_scheduled_jobs_do_not_fail_strict_verification_by_default():
    app = _app(verify=False, known={"research"})
    result = await _run(app)
    objective, kwargs = result["calls"][0]
    assert objective == "Compile the digest"
    assert kwargs["agent_id"] == "research"
    assert kwargs["verify"] is False
    assert result["completed"][0]["task_id"] == "task-1"
    assert result["outcomes"][0]["status"] == "completed"


async def test_scheduled_verification_can_be_opted_back_in():
    app = _app(verify=True, known={"research"})
    result = await _run(app)
    assert result["calls"][0][1]["verify"] is True


async def test_retired_owner_agent_falls_back_to_objective_selection():
    app = _app(verify=False, known={"research"})
    result = await _run(app, owner="orchestrator")
    assert result["calls"][0][1]["agent_id"] is None


def test_specialists_get_more_than_twelve_tool_rounds():
    assert Settings().agents.max_tool_rounds >= 20
