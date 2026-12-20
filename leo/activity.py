"""Plain-English descriptions of tool calls and approval requests.

Every surface that shows LEO working — terminal UIs, the Ink frontend, the
web dashboard, editor integrations — should say what LEO is about to do, not
echo a registry identifier ("shell") or a stored approval column
("high-risk action requires explicit approval"). These helpers turn the same
data into a short human phrase plus the salient argument: the command, the
path, the URL.

Pure functions: no I/O, no events, safe to call from any renderer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

_GENERIC_REASONS = frozenset({
    "high-risk action requires explicit approval",
    "approval required",
})


@dataclass(frozen=True)
class ToolActivity:
    """One tool call in plain words: a short label and its salient detail."""

    label: str
    detail: str = ""

    @property
    def text(self) -> str:
        return f"{self.label} {self.detail}".strip() if self.detail else self.label


@dataclass(frozen=True)
class ApprovalInfo:
    """One approval request in plain words, with the evidence beneath."""

    sentence: str
    tool_label: str
    command: str = ""
    why: str = ""
    risk: str = ""


@dataclass(frozen=True)
class _ToolRule:
    label: str
    keys: tuple[str, ...] = ()
    separator: str = " "


@dataclass(frozen=True)
class _ActionRule:
    phrase: str
    label: str
    target: str = ""  # "file" | "workspace" | "channel" | ""
    verb: str = ""


_TOOL_RULES: dict[str, _ToolRule] = {
    "shell": _ToolRule("Run", ("command",)),
    "terminal": _ToolRule("Run", ("command",)),
    "read_file": _ToolRule("Read", ("path",)),
    "write_file": _ToolRule("Write", ("path",)),
    "patch": _ToolRule("Edit", ("path",)),
    "file_copy": _ToolRule("Copy", ("source", "destination"), " → "),
    "file_move": _ToolRule("Move", ("source", "destination"), " → "),
    "file_diff": _ToolRule("Compare", ("left", "right"), " ↔ "),
    "file_hash": _ToolRule("Hash", ("path",)),
    "list_files": _ToolRule("List files", ("path",)),
    "dir_tree": _ToolRule("Show folder tree", ("path",)),
    "search_files": _ToolRule("Search files for", ("pattern",)),
    "search_all": _ToolRule("Search for", ("query",)),
    "web_search": _ToolRule("Search the web for", ("query",)),
    "http_get": _ToolRule("Fetch", ("url",)),
    "http_json": _ToolRule("Fetch JSON from", ("url",)),
    "http_json_paths": _ToolRule("Fetch JSON from", ("url",)),
    "git_status": _ToolRule("Check git status"),
    "git_diff": _ToolRule("Show git diff"),
    "git_log": _ToolRule("Show git history"),
    "git_show": _ToolRule("Show commit", ("ref",)),
    "memory_add": _ToolRule("Save a memory", ("content",)),
    "memory_search": _ToolRule("Search memory for", ("query",)),
    "memory_list": _ToolRule("List memories"),
    "memory_forget": _ToolRule("Delete a memory", ("id",)),
    "browser_navigate": _ToolRule("Open page", ("url",)),
    "browser_click": _ToolRule("Click", ("selector",)),
    "browser_fill": _ToolRule("Fill in", ("selector",)),
    "browser_extract_text": _ToolRule("Read page text", ("selector",)),
    "browser_screenshot": _ToolRule("Screenshot page", ("path",)),
    "computer_screenshot": _ToolRule("Take a screenshot", ("path",)),
    "computer_notify": _ToolRule("Show a notification", ("message",)),
    "computer_clipboard_read": _ToolRule("Read the clipboard"),
    "computer_clipboard_write": _ToolRule("Write to the clipboard", ("text",)),
    "process_start": _ToolRule("Start process", ("command",)),
    "process_stop": _ToolRule("Stop process", ("id",)),
    "process_status": _ToolRule("Check process", ("id",)),
    "process_log": _ToolRule("Read process log", ("id",)),
    "ask_operator": _ToolRule("Ask you", ("question",)),
    "agent_delegate": _ToolRule("Delegate a task", ("objective",)),
    "agent_status": _ToolRule("Check a sub-agent", ("agent_id",)),
    "agent_result": _ToolRule("Read sub-agent result", ("agent_id",)),
    "agent_list": _ToolRule("List sub-agents"),
    "channel_send": _ToolRule("Send a message to", ("channel",)),
    "send_message": _ToolRule("Send a message to", ("channel",)),
    "schedule_create": _ToolRule("Schedule a job", ("name",)),
    "schedule_update": _ToolRule("Change a schedule", ("name",)),
    "schedule_list": _ToolRule("List schedules"),
    "task_create": _ToolRule("Create a task", ("objective",)),
    "task_list": _ToolRule("List tasks"),
    "task_status": _ToolRule("Check a task", ("task_id", "id")),
    "task_result": _ToolRule("Read a task result", ("task_id", "id")),
    "task_cancel": _ToolRule("Cancel a task", ("task_id", "id")),
    "service_status": _ToolRule("Check service status"),
    "service_restart": _ToolRule("Restart the service"),
    "service_logs": _ToolRule("Read service logs"),
    "skill_invoke": _ToolRule("Use skill", ("name",)),
    "skill_list": _ToolRule("List skills"),
    "skill_search": _ToolRule("Search skills for", ("query",)),
    "vision_analyze": _ToolRule("Look at image", ("path", "attachment_id")),
    "artifact_save": _ToolRule("Save artifact", ("path", "filename")),
    "create_goal": _ToolRule("Set a goal", ("text",)),
    "update_goal": _ToolRule("Update a goal", ("text",)),
    "idea_add": _ToolRule("Save an idea", ("title",)),
    "idea_list": _ToolRule("List ideas"),
    "webhook_verify": _ToolRule("Verify webhooks"),
    "webhook_routes": _ToolRule("List webhook routes"),
    "webhook_deliveries": _ToolRule("Read webhook deliveries"),
}

_FALLBACK_KEYS = (
    "command", "path", "url", "query", "pattern", "objective",
    "question", "text", "message", "name", "selector",
)

_ACTION_RULES: dict[str, _ActionRule] = {
    "tool:shell": _ActionRule("run a shell command", "Shell command", "workspace"),
    "tool:terminal": _ActionRule("run a shell command", "Shell command", "workspace"),
    "shell.run": _ActionRule("run a shell command", "Shell command", "workspace"),
    "shell.execute": _ActionRule("run a shell command", "Shell command", "workspace"),
    "tool:read_file": _ActionRule("read a file", "Read file", "file", "read"),
    "tool:write_file": _ActionRule("change a file", "File change", "file", "change"),
    "tool:patch": _ActionRule("change a file", "File change", "file", "change"),
    "tool:file_move": _ActionRule("move a file", "Move file", "file", "move"),
    "tool:file_copy": _ActionRule("copy a file", "Copy file", "file", "copy"),
    "tool:file_diff": _ActionRule("compare files", "Compare files", "file", "compare"),
    "tool:memory_forget": _ActionRule("delete a stored memory", "Memory"),
    "tool:skill_manage": _ActionRule("change a skill", "Skill"),
    "tool:channel_send": _ActionRule("send a message", "Message", "channel"),
    "tool:gateway.send": _ActionRule("send a message", "Message", "channel"),
    "tool:send_message": _ActionRule("send a message", "Message", "channel"),
    "gateway.send": _ActionRule("send a message", "Message", "channel"),
    "learning.note": _ActionRule("save a durable memory note", "Memory"),
    "tool:computer.exec": _ActionRule("control your computer", "Computer"),
    "computer.exec": _ActionRule("control your computer", "Computer"),
}


def _arg_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _collapse(text: str, limit: int = 300) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _humanize(name: str) -> str:
    words = re.sub(r"[._:]+", " ", str(name or "")).strip()
    return words or "tool"


def _parse_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def describe_tool(name: Any, arguments: Any = None) -> ToolActivity:
    """Turn a tool name + arguments into a one-line description."""
    tool_name = str(name or "").strip()
    parsed = _parse_mapping(arguments)
    rule = _TOOL_RULES.get(tool_name)
    if rule is not None:
        detail = ""
        if rule.keys:
            values = [_arg_text(parsed.get(key)) for key in rule.keys]
            values = [value for value in values if value]
            if values:
                detail = _collapse(rule.separator.join(values))
        return ToolActivity(rule.label, detail)
    for key in _FALLBACK_KEYS:
        value = _arg_text(parsed.get(key))
        if value:
            human = _humanize(tool_name)
            return ToolActivity(human[:1].upper() + human[1:], _collapse(value))
    human = _humanize(tool_name)
    return ToolActivity(human[:1].upper() + human[1:])


def tool_summary(name: Any, arguments: Any = None) -> str:
    """The short human phrase for a tool row, e.g. ``Run pytest -q``.

    A tool that needs a detail but was given none keeps its own name
    ("shell") so the row is still identifiable; self-describing tools
    ("Check git status") stand on their own.
    """
    activity = describe_tool(name, arguments)
    if activity.detail:
        return f"{activity.label} {activity.detail}"
    tool_name = str(name or "").strip()
    rule = _TOOL_RULES.get(tool_name)
    if rule is not None and rule.keys:
        return tool_name or "tool"
    return activity.label


def _action_rule(action: str) -> _ActionRule:
    if action in _ACTION_RULES:
        return _ACTION_RULES[action]
    bare = action[5:] if action.startswith("tool:") else action
    if f"tool:{bare}" in _ACTION_RULES:
        return _ACTION_RULES[f"tool:{bare}"]
    if bare.startswith("computer_"):
        return _ActionRule("control your computer", "Computer")
    if bare.startswith("browser_"):
        return _ActionRule("use the browser", "Browser")
    if bare.startswith("schedule_"):
        return _ActionRule("change a schedule", "Schedule")
    human = _humanize(bare)
    return _ActionRule(f"use {human}", human[:1].upper() + human[1:])


def _base_name(path: str) -> str:
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    return parts[-1] if parts else path


def describe_approval(
    *,
    action: Any = "",
    name: Any = "",
    risk: Any = "",
    reason: Any = "",
    resource: Any = "",
    metadata: Any = None,
    command: Any = "",
) -> ApprovalInfo:
    """Describe an approval request in plain English.

    Accepts an approvals row (``action="tool:shell"``) or a live stream event
    (``name="shell"``). Metadata carries the exact command and the
    classifier's risk reason, which are what a person needs to judge the ask.
    """
    raw_action = str(action or "").strip()
    raw_name = str(name or "").strip()
    if raw_action:
        normalized = raw_action
    elif raw_name:
        normalized = raw_name if ":" in raw_name or "." in raw_name else f"tool:{raw_name}"
    else:
        normalized = ""
    rule = _action_rule(normalized)
    target = str(resource or "").strip()
    meta = _parse_mapping(metadata)

    sentence = f"LEO wants to {rule.phrase}."
    if target and rule.target == "file" and rule.verb:
        sentence = f"LEO wants to {rule.verb} {target}."
    elif target and rule.target == "workspace":
        sentence = f"LEO wants to {rule.phrase} in {_base_name(target)}."
    elif target and rule.target == "channel":
        channel = target.split(":", 1)[0].strip()
        if channel:
            sentence = f"LEO wants to {rule.phrase} to {channel}."

    shown = (
        _arg_text(meta.get("command"))
        or _arg_text(meta.get("command_preview"))
        or _arg_text(command)
    )
    if len(shown) > 500:
        shown = shown[:499].rstrip() + "…"

    why = ""
    for candidate in (meta.get("risk_reason"), reason):
        text = _collapse(_arg_text(candidate))
        if text and text.lower() not in _GENERIC_REASONS:
            why = text
            break

    return ApprovalInfo(
        sentence=sentence,
        tool_label=rule.label,
        command=shown,
        why=why,
        risk=str(risk or "").strip().lower(),
    )


__all__ = [
    "ApprovalInfo",
    "ToolActivity",
    "describe_approval",
    "describe_tool",
    "tool_summary",
]
