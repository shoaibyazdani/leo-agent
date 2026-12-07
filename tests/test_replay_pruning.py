"""Replay-time tool-output pruning: shrink the prompt, never the transcript.

Measured on the live database (issue 193): tool results were ~97% of replayed
context, so a turn sent hundreds of thousands of characters of stale output back
to the model. These tests pin the behaviour that matters: bounded output, no
orphaned tool calls, and no stored row touched.
"""

from __future__ import annotations

from leo.contracts import ChatMessage
from leo.core.replay_pruning import (
    CLEARED_PLACEHOLDER,
    omitted_marker,
    prune_tool_output,
    soft_trim,
)


def _tool(text: str, call_id: str = "c1") -> ChatMessage:
    return ChatMessage(role="tool", content=text, tool_call_id=call_id)


def _user(text: str = "do the thing") -> ChatMessage:
    return ChatMessage(role="user", content=text)


def test_a_large_result_keeps_its_head_and_tail_with_a_marker() -> None:
    text = "A" * 3000 + "MIDDLE" + "Z" * 3000
    trimmed = soft_trim(text, trim_chars=4000, head=1500, tail=1500)

    assert trimmed is not None
    assert trimmed.startswith("A" * 1500)
    assert trimmed.endswith("Z" * 1500)
    assert "MIDDLE" not in trimmed
    # The marker names what happened; a model must not read it as content.
    assert "characters omitted from replay" in trimmed
    assert "full text stored" in trimmed


def test_a_small_result_is_left_alone() -> None:
    assert soft_trim("short", trim_chars=4000, head=1500, tail=1500) is None


def test_a_head_and_tail_wider_than_the_text_saves_nothing() -> None:
    assert soft_trim("abc", trim_chars=1, head=10, tail=10) is None


def test_user_text_is_never_touched() -> None:
    prompt = "x" * 50_000
    pruned, stats = prune_tool_output(
        [_user(prompt), _tool("y" * 50_000)], budget=1000, trim_chars=100,
        keep_head=10, keep_tail=10, clear_at_ratio=0.0, keep_recent_tools=0,
    )

    assert pruned[0].content == prompt
    assert stats.trimmed == 1 and stats.cleared == 1


def test_clearing_starts_only_above_the_ratio() -> None:
    messages = [_tool("z" * 1000, f"c{i}") for i in range(4)]

    # Under the ratio nothing is cleared (trimming disabled to isolate it).
    _, quiet = prune_tool_output(
        messages, budget=100_000, trim_chars=0, clear_at_ratio=0.5,
        keep_recent_tools=0,
    )
    assert quiet.cleared == 0

    # Over it, the oldest are replaced with the explicit placeholder.
    _, loud = prune_tool_output(
        messages, budget=1000, trim_chars=0, clear_at_ratio=0.5,
        keep_recent_tools=1,
    )
    assert loud.cleared >= 1


def test_the_newest_results_are_kept_whole() -> None:
    messages = [_tool("a" * 5000, f"c{i}") for i in range(6)]
    pruned, stats = prune_tool_output(
        messages, budget=1000, trim_chars=0, clear_at_ratio=0.1,
        keep_recent_tools=2,
    )

    assert pruned[-1].content == "a" * 5000
    assert pruned[-2].content == "a" * 5000
    assert stats.cleared >= 1
    # Every cleared row is the placeholder, and the call id is preserved so the
    # assistant tool_call pairing still matches.
    for message in pruned:
        if message.content == CLEARED_PLACEHOLDER:
            assert message.tool_call_id in {f"c{i}" for i in range(6)}


def test_the_message_list_shape_is_preserved() -> None:
    messages = [
        _user(),
        ChatMessage(role="assistant", content="calling", tool_calls=[{"id": "c1"}]),
        _tool("q" * 9000),
        ChatMessage(role="assistant", content="done"),
    ]
    pruned, _ = prune_tool_output(messages, budget=100_000, trim_chars=1000,
                                  keep_head=100, keep_tail=100)

    assert [m.role for m in pruned] == [m.role for m in messages]
    assert pruned[2].tool_call_id == "c1"
    assert pruned[3].content == "done"


def test_stats_report_the_saving_truthfully() -> None:
    messages = [_user("hello"), _tool("w" * 10_000)]
    pruned, stats = prune_tool_output(
        messages, budget=1_000_000, trim_chars=1000, keep_head=100, keep_tail=100,
    )

    assert stats.chars_before == sum(len(m.content) for m in messages)
    assert stats.chars_after == sum(len(m.content) for m in pruned)
    assert stats.saved == stats.chars_before - stats.chars_after > 0
    assert stats.as_log()["budget"] == 1_000_000


def test_an_empty_history_is_a_no_op() -> None:
    pruned, stats = prune_tool_output([], budget=100)
    assert pruned == []
    assert stats.saved == 0
