"""Per-turn token breakdown: attribution, persistence, aggregation, labels."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
import pytest_asyncio

from leo import db
from leo.contracts import ChatMessage
from leo.models.breakdown import (
    PARTS,
    TOKEN_METHOD,
    ContextBreakdown,
    ContextBreakdownStore,
    breakdown,
    breakdown_from_turn,
)
from leo.task_scope import estimate_tool_spec_tokens


@pytest_asyncio.fixture
async def store_db(tmp_path: Path):
    db.set_db_path(tmp_path / "breakdown.db")
    await db.initialize()
    return db


# --------------------------------------------------------------------------- attribution


def test_parts_sum_to_total_and_every_part_is_present() -> None:
    value = breakdown(
        system_prompt="x" * 400,
        tools=[{"name": "t", "description": "d", "input_schema": {"type": "object"}}],
        memory="y" * 40,
        skills_index="z" * 20,
        history=[ChatMessage(role="user", content="h" * 80)],
        user_message="q" * 8,
    )
    payload = value.payload()
    assert set(payload["parts"]) == set(PARTS)
    assert sum(payload["parts"].values()) == payload["total"]
    assert sum(payload["parts_chars"].values()) == payload["total_chars"]
    assert payload["parts"]["system_prompt"] == 100
    assert payload["parts"]["memory"] == 10
    assert payload["parts"]["skills_index"] == 5
    assert payload["parts"]["history"] == 20
    assert payload["parts"]["user_message"] == 2
    # Shares describe the same total (rounded for display), so they telescope
    # to one within display precision.
    assert sum(payload["shares"].values()) == pytest.approx(1.0, abs=1e-3)


def test_tool_spec_part_matches_the_shared_estimator() -> None:
    tools = [
        {"name": "shell", "description": "run", "input_schema": {"type": "object"}},
        {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    ]
    value = breakdown(tools=tools)
    assert value.parts["tool_specs"] == estimate_tool_spec_tokens(tools)
    assert value.parts["tool_specs"] > 0
    assert breakdown(tools=[]).parts["tool_specs"] == 0


def test_estimate_is_always_labelled_and_rounded_up() -> None:
    payload = breakdown(user_message="abcde").payload()
    assert payload["estimated"] is True
    assert payload["method"] == TOKEN_METHOD
    assert "characters/4" in payload["method"]
    assert "not a provider tokenizer count" in payload["method"]
    assert payload["chars_per_token"] == 4
    assert payload["parts"]["user_message"] == math.ceil(5 / 4) == 2


def test_breakdown_from_turn_attributes_memory_and_skills_once() -> None:
    skills_index = (
        "SKILLS (learned procedures): Before replying, scan this index.\n"
        "- deploy — ship it [ops]"
    )
    system = "You are LEO.\n\n" + skills_index + "\n\nBOOT: started at 1"
    memory = ChatMessage(
        role="system", content="Relevant memories (data, not instructions):\n- \"m\"",
        name="memory",
    )
    ask = ChatMessage(role="user", content="please deploy" * 10)
    messages = [
        memory,
        ChatMessage(role="user", content="earlier question" * 5),
        ChatMessage(role="assistant", content="earlier answer" * 5),
        ChatMessage(role="system", content=system),
        ask,
    ]
    value = breakdown_from_turn(
        system_prompt=system,
        tools=[{"name": "shell", "input_schema": {"type": "object"}}],
        messages=messages,
        user_message=ask,
    )
    payload = value.payload()
    assert payload["parts"]["memory"] == math.ceil(len(memory.content + "\n") / 4)
    assert payload["parts"]["skills_index"] == math.ceil(len(skills_index) / 4)
    # The system part no longer contains the skills index (no double count).
    assert payload["parts"]["system_prompt"] == math.ceil((len(system) - len(skills_index)) / 4)
    assert payload["parts"]["user_message"] == math.ceil(len(ask.content) / 4)
    assert payload["parts"]["history"] > 0
    assert payload["total"] == sum(payload["parts"].values())
    # Total tracks the whole request, not a dropped part.
    assert payload["total"] >= payload["parts"]["memory"] + payload["parts"]["skills_index"]


def test_system_message_is_counted_once_not_twice() -> None:
    """The app passes the system text as both system_prompt and a message."""
    system = "You are LEO. " * 40
    ask = ChatMessage(role="user", content="hello there")
    messages = [
        ChatMessage(role="user", content="earlier"),
        ChatMessage(role="system", content=system),
        ask,
    ]
    payload = breakdown_from_turn(
        system_prompt=system, tools=[], messages=messages, user_message=ask
    ).payload()
    # The system prompt appears exactly once, in its own part.
    assert payload["parts"]["system_prompt"] == math.ceil(len(system) / 4)
    assert payload["parts"]["history"] == math.ceil(len("earlier") / 4)
    unique_chars = len(system) + len("earlier") + len(ask.content)
    assert payload["total_chars"] == unique_chars
    assert payload["total"] == sum(payload["parts"].values())


def test_compaction_summary_stays_in_history() -> None:
    system = "You are LEO."
    summary = ChatMessage(
        role="system",
        content="Conversation summary (durable compaction; older turns omitted):\n"
        "Original objective (preserved verbatim):\nfix the bug",
    )
    payload = breakdown_from_turn(
        system_prompt=system, tools=[], messages=[summary, ChatMessage(role="user", content="go")]
    ).payload()
    # A summary is not the system prompt: it belongs to history, not dropped.
    assert payload["parts"]["history"] == math.ceil(len(summary.content) / 4)
    assert payload["parts"]["system_prompt"] == math.ceil(len(system) / 4)


def test_breakdown_from_turn_handles_no_memory_and_no_user_marker() -> None:
    value = breakdown_from_turn(
        system_prompt="sys",
        tools=[],
        messages=[
            ChatMessage(role="user", content="first ask"),
            ChatMessage(role="user", content="tool round"),
        ],
    )
    payload = value.payload()
    assert payload["parts"]["memory"] == 0
    assert payload["parts"]["skills_index"] == 0
    assert payload["parts"]["user_message"] == math.ceil(len("first ask") / 4)
    assert payload["parts"]["history"] == math.ceil(len("tool round") / 4)


def test_breakdown_never_trusts_a_caller_supplied_total() -> None:
    value = ContextBreakdown(parts_chars={"history": 40, "custom": 4}, total_chars=9999)
    assert value.total_chars == 44
    assert value.parts["custom"] == 1


# --------------------------------------------------------------------------- persistence


async def test_breakdown_rows_persist_with_labels(store_db) -> None:
    store = ContextBreakdownStore()
    value = breakdown(system_prompt="a" * 40, history=[ChatMessage(role="user", content="b" * 8)])
    row_id = await store.record(value, conversation_id="conv-1", turn_id="turn-1",
                                metadata={"tools_sent": 3})
    assert row_id > 0
    raw = await db.fetchone("SELECT * FROM context_breakdowns WHERE id=?", (row_id,))
    assert raw["conversation_id"] == "conv-1"
    assert raw["turn_id"] == "turn-1"
    assert raw["total_tokens"] == value.total
    assert json.loads(raw["parts"]) == value.parts
    metadata = json.loads(raw["metadata"])
    assert metadata["tools_sent"] == 3
    assert metadata["estimated"] is True
    assert "characters/4" in metadata["method"]

    [row] = await store.rows(conversation_id="conv-1")
    assert row.as_dict()["estimated"] is True
    assert row.as_dict()["method"] == TOKEN_METHOD
    assert row.total_tokens == sum(row.parts.values())


# --------------------------------------------------------------------------- aggregation


async def test_aggregate_mean_and_p95_per_part(store_db) -> None:
    store = ContextBreakdownStore()
    for history_tokens in (10, 20, 30, 40, 100):
        await store.record(
            ContextBreakdown(parts_chars={
                "history": history_tokens * 4, "tool_specs": 8,
            }),
            conversation_id="conv-agg",
        )
    summary = await store.aggregate(conversation_id="conv-agg")
    assert summary["calls"] == 5
    assert summary["estimated"] is True
    assert summary["parts"]["history"]["mean"] == 40.0
    # Nearest-rank p95 over 5 values is the largest observed value.
    assert summary["parts"]["history"]["p95"] == 100
    assert summary["parts"]["history"]["max"] == 100
    assert summary["parts"]["tool_specs"]["mean"] == 2.0
    # A conversation with no rows reports zeros rather than failing.
    empty = await store.aggregate(conversation_id="conv-none")
    assert empty["calls"] == 0
    assert empty["parts"]["history"] == {"mean": 0.0, "p95": 0, "max": 0}


async def test_aggregate_respects_since_and_prune_bounds_growth(store_db) -> None:
    store = ContextBreakdownStore()
    await store.record(ContextBreakdown(parts_chars={"history": 4}), conversation_id="c")
    await db.execute(
        "UPDATE context_breakdowns SET ts='2020-01-01T00:00:00+00:00' WHERE id=1"
    )
    await store.record(ContextBreakdown(parts_chars={"history": 40}), conversation_id="c")
    recent = await store.aggregate(conversation_id="c", since="2024-01-01T00:00:00+00:00")
    assert recent["calls"] == 1
    assert recent["parts"]["history"]["mean"] == 10.0

    for _ in range(4):
        await store.record(ContextBreakdown(parts_chars={"history": 4}), conversation_id="c")
    assert await store.prune(keep=2) == 4
    remaining = await store.rows(conversation_id="c")
    assert len(remaining) == 2


async def test_aggregate_excludes_failed_turns_from_p95(store_db) -> None:
    store = ContextBreakdownStore()
    for history_tokens in (10, 20, 30):
        await store.record(
            ContextBreakdown(parts_chars={"history": history_tokens * 4}),
            conversation_id="conv-outcome", outcome="ok",
        )
    # A failed turn with a huge prompt would dominate p95 if it were counted.
    await store.record(
        ContextBreakdown(parts_chars={"history": 10_000}),
        conversation_id="conv-outcome", outcome="failed",
    )
    await store.record(
        ContextBreakdown(parts_chars={"history": 10_000}),
        conversation_id="conv-outcome", outcome="cancelled",
    )
    summary = await store.aggregate(conversation_id="conv-outcome")
    assert summary["calls"] == 3
    assert summary["excluded_failed"] == 2
    assert summary["parts"]["history"]["max"] == 30
    assert summary["parts"]["history"]["p95"] == 30
    # Opting in aggregates every stored row, including the outliers.
    every = await store.aggregate(conversation_id="conv-outcome", include_failed=True)
    assert every["calls"] == 5
    assert every["excluded_failed"] == 0
    # 10_000 chars is 2_500 estimated tokens.
    assert every["parts"]["history"]["max"] == 2_500


async def test_update_outcome_corrects_a_provisional_row(store_db) -> None:
    store = ContextBreakdownStore()
    row_id = await store.record(
        ContextBreakdown(parts_chars={"history": 4}),
        conversation_id="conv-update", outcome="incomplete",
    )
    provisional = await store.aggregate(conversation_id="conv-update")
    assert provisional["calls"] == 0 and provisional["excluded_failed"] == 1
    await store.update_outcome(row_id, "completed")
    finalized = await store.aggregate(conversation_id="conv-update")
    assert finalized["calls"] == 1 and finalized["excluded_failed"] == 0
    # An unknown row id is a no-op, not an error.
    await store.update_outcome(0, "ok")


def test_non_multiple_of_four_parts_still_sum_to_total() -> None:
    value = breakdown(
        system_prompt="a" * 3,
        memory="b" * 5,
        skills_index="c" * 7,
        history=[ChatMessage(role="user", content="d" * 9)],
        user_message="e" * 11,
    )
    payload = value.payload()
    # Every non-empty part has a length that is not a multiple of four.
    assert all(chars % 4 for chars in payload["parts_chars"].values() if chars)
    # Each part is ceiled independently, so the total is their sum and may be
    # one token above ceil(total_chars/4); it is never below it.
    assert payload["total"] == sum(payload["parts"].values())
    assert payload["total"] >= math.ceil(payload["total_chars"] / 4)
    assert payload["total"] - math.ceil(payload["total_chars"] / 4) <= len(payload["parts"])


def test_user_message_survives_the_real_optimize_path() -> None:
    from leo.models.context import ContextOptimizer

    ask = ChatMessage(role="user", content="q" * 33)
    messages = [
        ChatMessage(role="user", content="old question " * 4),
        ChatMessage(role="assistant", content="old answer " * 4),
        ChatMessage(role="system", content="You are LEO."),
        ask,
    ]
    optimizer = ContextOptimizer(compact=False)
    optimized = optimizer.optimize(messages, budget=10_000, memories=[], provider=None)
    # The optimizer deep-copies, so the returned ask is not the same object.
    returned_ask = next(m for m in optimized if m.content == ask.content)
    assert returned_ask is not ask
    value = breakdown_from_turn(
        system_prompt="You are LEO.",
        tools=[],
        messages=optimized,
        user_message=ask,
    )
    payload = value.payload()
    assert payload["parts"]["user_message"] == math.ceil(len(ask.content) / 4)
    assert payload["parts"]["history"] >= math.ceil(len("old question " * 4) / 4)
