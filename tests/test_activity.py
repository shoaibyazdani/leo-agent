"""Plain-English tool and approval descriptions shared by every surface."""

from __future__ import annotations

import json

from leo.activity import describe_approval, describe_tool, tool_summary


def test_tool_descriptions_name_the_action_and_its_target() -> None:
    shell = describe_tool("shell", '{"command": "pytest -q tests/"}')
    assert shell.label == "Run"
    assert shell.detail == "pytest -q tests/"
    assert tool_summary("shell", {"command": "pytest -q tests/"}) == "Run pytest -q tests/"

    assert tool_summary("read_file", {"path": "leo/config.py"}) == "Read leo/config.py"
    assert tool_summary("patch", {"path": "leo/config.py"}) == "Edit leo/config.py"
    assert tool_summary("web_search", {"query": "python 3.14"}) == "Search the web for python 3.14"
    assert tool_summary("git_status", {}) == "Check git status"


def test_paired_arguments_render_as_one_target_even_when_one_side_is_missing() -> None:
    assert tool_summary("file_copy", {"source": "a.txt", "destination": "b.txt"}) == "Copy a.txt → b.txt"
    assert tool_summary("file_copy", {"source": "a.txt"}) == "Copy a.txt"
    assert tool_summary("file_copy", {"destination": "b.txt"}) == "Copy to b.txt"
    assert tool_summary("file_diff", {"right": "b.txt"}) == "Compare b.txt"


def test_tool_summary_falls_back_to_the_tool_name_when_a_detail_is_missing() -> None:
    assert tool_summary("shell", None) == "Shell"
    assert tool_summary("shell", {}) == "Shell"
    assert tool_summary("mystery_tool", {"path": "leo/x.py"}) == "Mystery tool leo/x.py"
    assert tool_summary("mystery_tool", None) == "Mystery tool"


def test_tool_arguments_accept_json_text_objects_and_truncated_json() -> None:
    assert describe_tool("read_file", {"path": "a.txt"}).detail == "a.txt"
    assert describe_tool("read_file", json.dumps({"path": "b.txt"})).detail == "b.txt"
    assert describe_tool("shell", '{"command": "echo hi').detail == ""


def test_tool_labels_strip_terminal_control_characters() -> None:
    activity = describe_tool("shell", {"command": "printf '\x1b[31mboom\x07'"})
    assert "\x1b" not in activity.detail and "\x07" not in activity.detail
    assert activity.detail == "printf ' [31mboom '"


def test_approval_describes_a_shell_command_with_its_exact_command() -> None:
    info = describe_approval(
        action="tool:shell",
        risk="HIGH",
        resource="/Users/me/.local/share/leo-agent",
        reason="high-risk action requires explicit approval",
        metadata=json.dumps({
            "command": "rm -rf build",
            "risk_reason": "deletes files",
        }),
    )
    # The full workspace, never a basename: /tmp/leo-agent and ~/leo-agent
    # must not look the same.
    assert info.sentence == "LEO wants to run a shell command in /Users/me/.local/share/leo-agent."
    assert info.command == "rm -rf build"
    assert info.command_preview is False
    assert info.why == "deletes files"
    assert info.risk == "high"
    assert info.tool_label == "Shell command"


def test_approval_labels_a_preview_as_a_preview() -> None:
    info = describe_approval(
        action="tool:shell",
        metadata={"command_preview": "rm -rf build"},
    )
    assert info.command == "rm -rf build"
    assert info.command_preview is True, "a 300-char preview is never presented as exact"


def test_approval_hides_the_generic_reason_and_handles_live_events() -> None:
    live = describe_approval(name="shell", reason="approval required")
    assert live.sentence == "LEO wants to run a shell command."
    assert live.why == ""
    assert live.command == ""

    patch = describe_approval(
        action="tool:patch",
        resource="leo/config.py",
        reason="high-risk action requires explicit approval",
    )
    assert patch.sentence == "LEO wants to change leo/config.py."
    assert patch.why == ""


def test_approval_keeps_the_full_channel_recipient() -> None:
    info = describe_approval(
        action="tool:channel_send",
        resource="whatsapp:+923001234567",
    )
    assert info.sentence == "LEO wants to send a message to whatsapp:+923001234567."


def test_approval_carries_extra_facts_for_computer_and_background_requests() -> None:
    computer = describe_approval(
        action="computer_click",
        risk="high",
        resource="desktop",
        metadata={"command_preview": "click at 10,20", "risk_reason": "computer: confirmation"},
    )
    assert computer.sentence == "LEO wants to control your computer."
    assert computer.command == "click at 10,20"
    assert "Target: desktop" in computer.facts
    assert computer.risk == "high"

    learning = describe_approval(
        action="learning.note",
        metadata={"title": "Retention audit", "content_preview": "keep 30 days"},
    )
    assert learning.sentence == "LEO wants to save a durable memory note."
    assert "Request: Retention audit" in learning.facts
    assert "Content: keep 30 days" in learning.facts


def test_approval_understands_shell_run_aliases_and_event_fields() -> None:
    legacy = describe_approval(action="shell.run")
    assert legacy.sentence == "LEO wants to run a shell command."

    event = describe_approval(
        action="tool:shell",
        name="shell",
        resource="/tmp/workspace",
        command="echo hello",
        metadata={"risk_reason": "runs a command"},
    )
    assert event.command == "echo hello"
    assert event.why == "runs a command"
    assert event.sentence == "LEO wants to run a shell command in /tmp/workspace."
