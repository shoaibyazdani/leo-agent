"""Delivery guard: text-form tool calls, internal markers and degeneration."""

from __future__ import annotations

from leo.models.output_guard import (
    DEFAULT_MAX_ANSWER_CHARS,
    contains_tool_markup,
    degeneration_reason,
    extract_tool_markup,
    guard_answer,
    strip_internal_markers,
    tool_markup_index,
)

INVOKE_OPEN = "<" + "invoke"
INVOKE_CLOSE = "</" + "invoke>"
PARAM_OPEN = "<" + "parameter"
PARAM_CLOSE = "</" + "parameter>"


def _invoke(name: str, params: dict[str, str], close: bool = True) -> str:
    body = "".join(
        f'{PARAM_OPEN} name="{key}">{value}{PARAM_CLOSE}' for key, value in params.items()
    )
    tail = INVOKE_CLOSE if close else ""
    return f'{INVOKE_OPEN} name="{name}">{body}{tail}'


def test_plain_xml_invoke_is_recovered_and_removed():
    result = extract_tool_markup(
        "before " + _invoke("shell", {"command": "pwd"}) + " after"
    )
    assert result.text.strip() == "before  after"
    assert result.calls == [{"name": "shell", "arguments": {"command": "pwd"}}]
    assert result.truncated is False


def test_several_parameters_keep_their_types():
    result = extract_tool_markup(
        _invoke("memory_add", {"text": "hello", "limit": "3", 'string': "true"})
    )
    assert result.calls[0]["name"] == "memory_add"
    assert result.calls[0]["arguments"]["text"] == "hello"
    assert result.calls[0]["arguments"]["limit"] == 3


def test_truncated_invoke_is_not_executed():
    fragment = _invoke("shell", {"command": "journalctl -u x"}, close=False)
    result = extract_tool_markup("prefix " + fragment)
    assert result.calls == []
    assert result.truncated is True
    assert INVOKE_OPEN not in result.text


def test_orphan_parameter_tail_is_cut_off():
    # The opener was dropped by the provider; only the tail arrived.
    result = extract_tool_markup('efine\n' + PARAM_OPEN + ' name="path">0')
    assert result.truncated is True
    assert result.text.strip() == "efine"


def test_marker_on_the_same_line_keeps_the_report():
    text = (
        "[tool output capped by retention] tool=x original_chars=10 "
        "digest=abcdef1234567890 Report starts here"
    )
    assert strip_internal_markers(text).strip() == "Report starts here"


def test_markup_detection_is_case_insensitive():
    assert contains_tool_markup("<INVOKE name=\"x\">") is True
    assert tool_markup_index("ab <INVOKE") == 3


def test_internal_markers_never_survive():
    text = (
        "[tool output capped by retention] tool=shell original_chars=5088 "
        "digest=6fbdca292d57e0d7\nPhase 4 report."
    )
    assert strip_internal_markers(text).strip() == "Phase 4 report."


def test_normal_prose_is_not_degenerate():
    text = " ".join(
        f"Sentence {index} explains a different part of the change."
        for index in range(40)
    )
    assert degeneration_reason(text) is None


def test_repeated_line_is_degenerate():
    assert degeneration_reason(("the same long line appears again and again\n" * 7)) is not None


def test_repeated_block_is_degenerate():
    block = "x" * 200
    assert degeneration_reason(block * 4) is not None


def test_absurd_length_is_degenerate():
    text = "a" * (DEFAULT_MAX_ANSWER_CHARS + 1)
    assert "length" in (degeneration_reason(text) or "")


def test_guard_answer_combines_every_check():
    text = (
        "[tool output capped by retention] tool=x digest=abcdef1234567890\n"
        + _invoke("shell", {"command": "pwd"})
        + "keep this"
    )
    result = guard_answer(text)
    assert result.calls == [{"name": "shell", "arguments": {"command": "pwd"}}]
    assert "capped" not in result.text and "digest" not in result.text
    assert "keep this" in result.text
    assert result.degenerate is None
