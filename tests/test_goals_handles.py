"""Operator goal handles: address a goal by list number, prefix or text.

Issue #234 found that every ``/goals`` action needed the full 32-char id.
The resolver keeps the durable id as the only key but accepts the handles a
person can actually type, and refuses ambiguity instead of guessing.
"""

from __future__ import annotations

import pytest

from leo.config import Settings
from leo.events import EventBus
from leo.goals import GoalService


@pytest.fixture
async def goals() -> GoalService:
    return GoalService(Settings(), EventBus())


async def _seed(service: GoalService):
    await service.create_operator("Plan the Lahore QA role hunt")
    await service.create_operator("Fix the budget report")
    await service.create_operator("Review the budget dashboard")


async def test_position_prefix_and_exact_id_resolve(goals: GoalService) -> None:
    await _seed(goals)
    records = await goals.list(scope="operator")
    assert len(records) == 3

    # 1-based position in the same newest-first order /goals list prints.
    assert (await goals.resolve_operator("2")).id == records[1].id
    assert (await goals.resolve_operator("#2")).id == records[1].id
    # Unique id prefix and the exact id.
    assert (await goals.resolve_operator(records[0].id[:10])).id == records[0].id
    assert (await goals.resolve_operator(records[0].id)).id == records[0].id


async def test_text_match_and_ambiguity(goals: GoalService) -> None:
    await _seed(goals)
    assert "Lahore" in (await goals.resolve_operator("lahore")).text
    with pytest.raises(ValueError, match="ambiguous"):
        await goals.resolve_operator("budget")


async def test_unknown_and_out_of_range_are_errors(goals: GoalService) -> None:
    await _seed(goals)
    with pytest.raises(ValueError, match="not in the latest list"):
        await goals.resolve_operator("99")
    with pytest.raises(ValueError, match="unknown goal"):
        await goals.resolve_operator("no-such-goal")


async def test_no_operator_goals_is_reported(goals: GoalService) -> None:
    with pytest.raises(ValueError, match="no operator goals"):
        await goals.resolve_operator("1")


async def test_continuation_prompt_states_tool_availability(goals: GoalService) -> None:
    """A goal continuation is an ordinary turn; the prompt says so explicitly.

    Issue #234: a web-dependent goal stalled because the model assumed it had
    no tools in a continuation. Nothing removes tools from that turn, so the
    prompt now states the invariant instead of leaving it to be guessed.
    """
    goal = await goals.create("conv-tools", "Find three QA roles in Lahore")
    prompt = goals.continuation_prompt(goal)
    assert "same tools as any other turn" in prompt
    assert "web search" in prompt
