"""Replay-time tool-output pruning: shrink the prompt, never the transcript.

Measured on the live database (issue 193): tool results were ~97% of replayed
context. Soft-trimming already happens in ``ContextOptimizer`` on the same
request, so this layer only hard-clears — which is the part the optimizer cannot
do without evicting whole message groups.
"""

from __future__ import annotations

import json
from typing import Any

from leo.config import Settings
from leo.contracts import ChatMessage
from leo.core import LeoApp
from leo.core.replay_pruning import (
    CLEAR_HYSTERESIS,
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


def test_clearing_continues_to_the_hysteresis_target() -> None:
    """Clearing passes the trigger and stops at the lower watermark.

    Stopping exactly at the trigger re-arms on the next tool result, so every
    turn would clear one more old result. The band clears a batch instead.
    """
    messages = [_tool("a" * 1000, f"c{i}") for i in range(10)]
    _, stats = prune_tool_output(
        messages, budget=10_000, clear_at_ratio=0.5, keep_recent_tools=0,
    )

    # Trigger 5,000; target 5,000 * CLEAR_HYSTERESIS = 2,500.
    assert stats.chars_after <= 2_500
    assert stats.chars_after < 5_000  # stricter than the old stop point
    assert stats.cleared >= 8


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


# -- matched before/after measurement on a noisy transcript -------------------


def _call(call_id: str, name: str = "shell") -> ChatMessage:
    return ChatMessage(
        role="assistant",
        content=f"calling {name}",
        tool_calls=[{
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps({"cmd": call_id})},
        }],
    )


def _noisy_transcript(rounds: int = 40) -> list[ChatMessage]:
    """A tool-heavy chat mixing big output, repeats, errors and live context.

    The shape mirrors issue 193's measurement: most replayed text is tool
    output. Errors are LEO's JSON ``ToolResult`` shape, the same rows the
    executor stores.
    """
    messages = [_user("Investigate the failing deploy and fix it.")]
    for i in range(rounds):
        call_id = f"call_{i}"
        if i % 9 == 4:
            body = json.dumps({
                "success": False,
                "error": f"step {i} failed: connection refused",
                "output": "e" * 1400,
            })
        elif i % 7 == 3:
            body = "repeated output: " + "r" * 6000
        else:
            size = [20_000, 6_000, 800, 12_000, 3_000][i % 5]
            body = f"result {i}: " + "x" * size
        messages.append(_call(call_id))
        messages.append(_tool(body, call_id))
        if i == 20:
            messages.append(_user("Important: never print the API key."))
        if i == 30:
            messages.append(ChatMessage(
                role="assistant",
                content="APPROVAL PENDING: shell rm -rf build (waiting for owner)",
            ))
    messages.append(_call("call_last"))
    messages.append(_tool("LATEST EVIDENCE: " + "z" * 25_000, "call_last"))
    return messages


def _input_chars(messages: list[Any]) -> int:
    """Characters the provider receives: content plus tool-call arguments."""
    total = 0
    for message in messages:
        total += len(message.content or "")
        for call in message.tool_calls or []:
            total += len(json.dumps(call, default=str))
    return total


def test_a_noisy_transcript_loses_at_least_a_quarter_of_its_input() -> None:
    """Matched before/after: the same transcript, pruned and unpruned.

    Budget matches a 128k-token window with the default 95% share
    (128,000 * 4 chars * 0.95 = 486,400), so this is the ordinary case, not a
    tiny pinned test budget.
    """
    messages = _noisy_transcript()
    before = _input_chars(messages)
    budget = 486_400

    pruned, stats = prune_tool_output(messages, budget=budget)

    after = _input_chars(pruned)
    assert stats.cleared > 0
    assert after <= before * 0.75, f"{before} -> {after} saves under 25%"

    # Pairing survives: every result still names a call that is still there.
    call_ids = {
        str(call.get("id"))
        for message in pruned if message.role == "assistant"
        for call in message.tool_calls or []
    }
    for message in pruned:
        if message.role == "tool":
            assert message.tool_call_id in call_ids

    # Latest evidence, the operator's instruction and the pending approval
    # are still verbatim.
    assert pruned[-1].content.startswith("LATEST EVIDENCE:")
    assert any("never print the API key" in m.content for m in pruned)
    assert any(m.content.startswith("APPROVAL PENDING:") for m in pruned)

    # Every old error survived, and only old tool rows were cleared.
    errors = [
        m for m in pruned
        if m.role == "tool" and '"success": false' in m.content
    ]
    assert len(errors) == 4  # i in {4, 13, 22, 31}
    cleared = [m for m in pruned if m.content == CLEARED_PLACEHOLDER]
    assert cleared and all(m.role == "tool" for m in cleared)

    # The caller's objects are untouched: pruning only shapes a copy.
    assert _input_chars(messages) == before


def test_a_demoted_orphan_error_or_approval_is_evidence_too() -> None:
    """The demotion prefix must not hide an error behind the JSON check."""
    error = ChatMessage(
        role="user",
        content=DEMOTED_TOOL_PREFIX + " " + json.dumps(
            {"success": False, "error": "boom"},
        ),
    )
    approval = ChatMessage(
        role="user",
        content=DEMOTED_TOOL_PREFIX + " " + json.dumps(
            {"approval_required": "a1", "reason": "destructive"},
        ),
    )
    noise = ChatMessage(
        role="user", content=DEMOTED_TOOL_PREFIX + " " + "q" * 9000,
    )

    pruned, stats = prune_tool_output(
        [error, approval, noise],
        budget=100, clear_at_ratio=0.0, keep_recent_tools=0,
    )

    assert pruned[0].content == error.content
    assert pruned[1].content == approval.content
    assert pruned[2].content == CLEARED_PLACEHOLDER
    assert stats.cleared == 1


def test_old_errors_and_pending_approvals_are_never_cleared() -> None:
    """Evidence survives even when it is the oldest thing in the window."""
    error = _tool(json.dumps({"success": False, "error": "boom"}), "e1")
    approval = _tool(
        json.dumps({"approval_required": "a1", "reason": "destructive"}), "a1",
    )
    traceback = _tool("Traceback (most recent call last):\n  ...", "t1")
    noise = _tool("x" * 5000, "n1")

    pruned, stats = prune_tool_output(
        [error, approval, traceback, noise],
        budget=100, clear_at_ratio=0.0, keep_recent_tools=0,
    )

    assert pruned[0].content == error.content
    assert pruned[1].content == approval.content
    assert pruned[2].content == traceback.content
    assert pruned[3].content == CLEARED_PLACEHOLDER  # protection is not a stop
    assert stats.cleared == 1
