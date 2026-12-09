"""Replay-time tool-output pruning: shrink the prompt, never the transcript.

Measured on the live database (issue 193): tool results were ~97% of replayed
context. Soft-trimming already happens in ``ContextOptimizer`` on the same
request, so this layer only hard-clears — which is the part the optimizer cannot
do without evicting whole message groups.
"""

from __future__ import annotations

from leo.config import Settings
from leo.contracts import ChatMessage
from leo.core import LeoApp
from leo.core.replay_pruning import (
    CLEARED_PLACEHOLDER,
    DEMOTED_TOOL_PREFIX,
    prune_tool_output,
)


def _tool(text: str, call_id: str = "c1") -> ChatMessage:
    return ChatMessage(role="tool", content=text, tool_call_id=call_id)


def _user(text: str = "do the thing") -> ChatMessage:
    return ChatMessage(role="user", content=text)


def test_clearing_replaces_old_tool_output_with_a_placeholder() -> None:
    messages = [_tool("a" * 5000, f"c{i}") for i in range(5)]

    pruned, stats = prune_tool_output(
        messages, budget=1000, clear_at_ratio=0.1, keep_recent_tools=1,
    )

    assert stats.cleared >= 1
    assert pruned[0].content == CLEARED_PLACEHOLDER
    # The call id survives, so the assistant tool_call still pairs.
    assert pruned[0].tool_call_id == "c0"


def test_clearing_starts_only_above_the_ratio() -> None:
    messages = [_tool("z" * 1000, f"c{i}") for i in range(4)]

    _, quiet = prune_tool_output(
        messages, budget=100_000, clear_at_ratio=0.5, keep_recent_tools=0,
    )
    assert quiet.cleared == 0

    _, loud = prune_tool_output(
        messages, budget=1000, clear_at_ratio=0.5, keep_recent_tools=1,
    )
    assert loud.cleared >= 1


def test_the_newest_results_are_never_cleared() -> None:
    messages = [_tool("a" * 5000, f"c{i}") for i in range(6)]
    pruned, stats = prune_tool_output(
        messages, budget=1000, clear_at_ratio=0.1, keep_recent_tools=2,
    )

    assert pruned[-1].content == "a" * 5000
    assert pruned[-2].content == "a" * 5000
    assert stats.cleared >= 1
    for message in pruned:
        if message.content == CLEARED_PLACEHOLDER:
            assert message.tool_call_id in {f"c{i}" for i in range(6)}


def test_user_text_is_never_touched() -> None:
    prompt = "x" * 50_000
    pruned, _ = prune_tool_output(
        [_user(prompt), _tool("y" * 50_000)], budget=1000, clear_at_ratio=0.0,
        keep_recent_tools=0,
    )

    assert pruned[0].content == prompt


def test_a_demoted_orphan_result_is_pruned_too() -> None:
    """A tool result whose call row fell outside the window must not escape."""
    orphan = ChatMessage(role="user", content=DEMOTED_TOOL_PREFIX + " " + "q" * 9000)
    pruned, stats = prune_tool_output(
        [_user("hello"), orphan], budget=1000, clear_at_ratio=0.1, keep_recent_tools=0,
    )

    assert pruned[1].content == CLEARED_PLACEHOLDER
    assert stats.cleared == 1


def test_input_messages_are_never_mutated() -> None:
    original = _tool("b" * 5000)
    pruned, _ = prune_tool_output(
        [original], budget=10, clear_at_ratio=0.0, keep_recent_tools=0,
    )

    assert original.content == "b" * 5000  # caller's object untouched
    assert pruned[0] is not original
    assert pruned[0].content == CLEARED_PLACEHOLDER


def test_the_message_list_shape_is_preserved() -> None:
    messages = [
        _user(),
        ChatMessage(role="assistant", content="calling", tool_calls=[{"id": "c1"}]),
        _tool("q" * 9000),
        ChatMessage(role="assistant", content="done"),
    ]
    pruned, _ = prune_tool_output(messages, budget=100, clear_at_ratio=0.0,
                                  keep_recent_tools=0)

    assert [m.role for m in pruned] == [m.role for m in messages]
    assert pruned[2].tool_call_id == "c1"
    assert pruned[3].content == "done"


def test_stats_report_the_saving_truthfully() -> None:
    messages = [_user("hello"), _tool("w" * 10_000)]
    pruned, stats = prune_tool_output(messages, budget=1_000_000,
                                      clear_at_ratio=0.0, keep_recent_tools=0)

    assert stats.chars_before == sum(len(m.content) for m in messages)
    assert stats.chars_after == sum(len(m.content) for m in pruned)
    assert stats.saved == stats.chars_before - stats.chars_after > 0
    assert stats.as_log()["budget"] == 1_000_000


def test_an_empty_history_is_a_no_op() -> None:
    pruned, stats = prune_tool_output([], budget=100)
    assert pruned == []
    assert stats.saved == 0


def test_clearing_stops_once_the_threshold_is_met() -> None:
    """Only as many old results are cleared as the threshold requires."""
    messages = [_tool("a" * 1000, f"c{i}") for i in range(10)]
    _, stats = prune_tool_output(
        messages, budget=10_000, clear_at_ratio=0.5, keep_recent_tools=0,
    )

    # 10,000 chars, threshold 5,000: five clears of ~910 each gets there.
    assert 1 <= stats.cleared <= 6
    assert stats.chars_after <= 5_000


def test_replay_cap_uses_the_context_limit_and_is_never_exceeded() -> None:
    """The replay cap follows ``context.tool_output_chars``, not storage.

    A 500-char cap with a long tool name is the worst case: the marker header
    eats most of the budget, so the cap must hold for the whole result, not
    just the body. Storage is set much higher to prove it is not consulted.
    """
    settings = Settings()
    settings.context.tool_output_chars = 500
    settings.storage.tool_content_chars = 4000
    settings.replay_pruning.keep_recent_tools = 0  # nothing is exempt
    app = LeoApp.__new__(LeoApp)
    app.settings = settings
    app.CONVERSATION_HISTORY_MAX_CHARS = 1_000_000  # do not hard-clear first

    long_name = "very_long_tool_name_" * 5
    messages = [
        _user("go"),
        ChatMessage(
            role="tool", content="z" * 5000,
            tool_call_id="c1", metadata={"name": long_name},
        ),
    ]

    pruned = app._prune_for_replay(messages)

    capped = pruned[-1].content
    assert capped.startswith("[tool output capped by retention]")
    assert len(capped) <= 500
    assert long_name in capped  # the audit header survives
