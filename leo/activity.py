"""Plain-English descriptions of tool calls and approval requests.

Every surface that shows LEO working — terminal UIs, the Ink frontend, the
web dashboard, editor integrations — should say what LEO is about to do, not
echo a registry identifier ("shell") or a stored approval column
("high-risk action requires explicit approval"). These helpers turn the same
data into a short human phrase plus the salient argument: the command, the
path, the URL.

An approval card is a decision surface, so the description keeps the facts a
person needs to judge it: the full target (never just a basename), the exact
command when one is stored (or an honest preview label when only the preview
is), extra request facts, and the classifier's real reason. Wording here is
mirrored by ``activity.js`` (web) and ``activity.ts`` (desktop / Ink); keep
them in step.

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

#: C0/C1 control characters: a terminal escape or a stray bell must never ride
#: a tool label into a renderer.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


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
    #: True when ``command`` is the stored preview, not the exact command.
    command_preview: bool = False
    #: Decision facts the sentence does not already carry (target, request …).
    facts: tuple[str, ...] = ()
    why: str = ""
    risk: str = ""


@dataclass(frozen=True)
class _ToolRule:
    label: str
    keys: tuple[str, ...] = ()
    separator: str = " "
    #: ``keys`` are one target split in parts (source → destination), not
    #: alternative names for the same value.
    pair: bool = False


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
    "file_copy": _ToolRule("Copy", ("source", "destination"), " → ", pair=True),
    "file_move": _ToolRule("Move", ("source", "destination"), " → ", pair=True),
    "file_diff": _ToolRule("Compare", ("left", "right"), " ↔ ", pair=True),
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
    "agent_cancel": _ToolRule("Cancel a sub-agent", ("delegation_id",)),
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
    flat = " ".join(_CONTROL.sub(" ", str(text or "")).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _humanize(name: str) -> str:
    words = re.sub(r"[._:]+", " ", str(name or "")).strip()
    return words or "tool"


def _title(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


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


def _detail(rule: _ToolRule, parsed: Mapping[str, Any]) -> str:
    values = [
        (key, _arg_text(parsed.get(key))) for key in rule.keys
    ]
    values = [(key, value) for key, value in values if value]
    if not values:
        return ""
    if rule.pair and len(values) == 2:
        return _collapse(values[0][1] + rule.separator + values[1][1])
    if rule.pair and len(values) == 1 and rule.keys and values[0][0] == rule.keys[1]:
        prefix = "to " if rule.separator.strip() == "→" else ""
        return _collapse(prefix + values[0][1])
    return _collapse(values[0][1])


def describe_tool(name: Any, arguments: Any = None) -> ToolActivity:
    """Turn a tool name + arguments into a one-line description."""
    tool_name = str(name or "").strip()
    parsed = _parse_mapping(arguments)
    rule = _TOOL_RULES.get(tool_name)
    if rule is not None:
        detail = _detail(rule, parsed)
        if detail:
            return ToolActivity(rule.label, detail)
        # A bare verb ("Run") says less than the tool's own name.
        if rule.keys:
            return ToolActivity(_title(_humanize(tool_name)))
        return ToolActivity(rule.label)
    for key in _FALLBACK_KEYS:
        value = _arg_text(parsed.get(key))
        if value:
            return ToolActivity(_title(_humanize(tool_name)), _collapse(value))
    return ToolActivity(_title(_humanize(tool_name)))


def tool_summary(name: Any, arguments: Any = None) -> str:
    """The short human phrase for a tool row, e.g. ``Run pytest -q``."""
    return describe_tool(name, arguments).text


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
    return _ActionRule(f"use {human}", _title(human))


def _normalized_action(action: Any, name: Any) -> str:
    raw_action = str(action or "").strip()
    if raw_action:
        return raw_action
    raw_name = str(name or "").strip()
    if not raw_name:
        return ""
    return raw_name if re.search(r"[:.]", raw_name) else f"tool:{raw_name}"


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
    (``name="shell"``). The target is kept whole: an approval that hides the
    real workspace or recipient cannot be judged.
    """
    rule = _action_rule(_normalized_action(action, name))
    target = _collapse(str(resource or "").strip(), 300)
    meta = _parse_mapping(metadata)

    used_target = False
    sentence = f"LEO wants to {rule.phrase}."
    if target and rule.target == "file" and rule.verb:
        sentence = f"LEO wants to {rule.verb} {target}."
        used_target = True
    elif target and rule.target == "workspace":
        sentence = f"LEO wants to {rule.phrase} in {target}."
        used_target = True
    elif target and rule.target == "channel":
        sentence = f"LEO wants to {rule.phrase} to {target}."
        used_target = True

    meta_command = _arg_text(meta.get("command"))
    meta_preview = _arg_text(meta.get("command_preview"))
    passed_command = _arg_text(command)
    shown = meta_command or meta_preview or passed_command
    preview = bool(shown) and not meta_command

    facts: list[str] = []
    if target and not used_target:
        facts.append(f"Target: {target}")
    for key, label in (
        ("action_class", "Action"),
        ("title", "Request"),
        ("content_preview", "Content"),
    ):
        value = _arg_text(meta.get(key))
        if value:
            facts.append(f"{label}: {_collapse(value, 200)}")

    why = ""
    for candidate in (meta.get("risk_reason"), reason):
        text = _collapse(_arg_text(candidate), 300)
        if text and text.lower() not in _GENERIC_REASONS:
            why = text
            break

    return ApprovalInfo(
        sentence=sentence,
        tool_label=rule.label,
        command=shown,
        command_preview=preview,
        facts=tuple(facts),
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
