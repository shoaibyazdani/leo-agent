"""Deterministic task discipline for one chat turn.

The turn loop used to accept any tool-free model reply as the answer. A model
could abandon the asked-for action for a more interesting thread and describe
an intention ("I have a corrected version") as if it were a result. This module
adds three local checks, with no extra model call:

* build an "assigned task" prompt block from the owner's own message;
* classify an explicit action request and the tool that must run to satisfy it;
* report honestly when the action never happened instead of letting the reply
  claim success.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

SHELL_TOOLS = frozenset({"shell", "terminal"})
FILE_TOOLS = frozenset({"write_file", "patch", "file_move", "file_copy"})
MESSAGE_TOOLS = frozenset({"channel_send", "send_message", "gateway.send"})
SCHEDULE_TOOLS = frozenset({
    "schedule_create", "schedule_update", "schedule_pause", "schedule_resume",
    "schedule_delete", "schedule_run_now", "schedule_cancel",
})
TASK_TOOLS = frozenset({"task_create", "task_cancel", "task_progress"})
MEMORY_TOOLS = frozenset({"memory_add", "memory_forget"})
ALL_ACTION_TOOLS = (
    SHELL_TOOLS | FILE_TOOLS | MESSAGE_TOOLS | SCHEDULE_TOOLS
    | TASK_TOOLS | MEMORY_TOOLS
)

_APPROVAL_REF = re.compile(r"\bapr_[A-Za-z0-9]{8,}\b")
_TOKEN = re.compile(r"[A-Za-z0-9_./:-]{3,}")
_COMMAND_STOPWORDS = frozenset({
    "python", "python3", "cd", "echo", "bash", "sh", "zsh", "run", "with",
    "from", "select", "where", "and", "the", "for", "this", "that", "import",
    "heredoc", "null", "true", "false", "tmp", "rm", "cat", "printf", "sqlite3",
    "command", "corrected", "version", "please",
})


def meaningful_tokens(text: str) -> set[str]:
    """Tokens that identify what a command actually operates on."""
    return {
        token.lower() for token in _TOKEN.findall(str(text or ""))
        if token.lower() not in _COMMAND_STOPWORDS and not token.isdigit()
    }
_IMPERATIVE = re.compile(
    r"^(?:please\s+|kindly\s+|leo[,\s]+)*"
    r"(?:(?:can|could|would)\s+you\s+)?"
    r"(?P<verb>re-?run|rerun|run|execute|send|resend|re-send|fix|update|change|"
    r"delete|remove|create|write|install|restart|deploy|apply|add|set|move|"
    r"copy|rename|commit|push|start|stop|schedule|remind|remember|forget|"
    r"cancel|pause|resume)\b",
    re.IGNORECASE,
)
# Explanations are not requests, even when they name an action verb.
_EXPLANATORY = re.compile(
    r"^(?:how\s+(?:do|can|should|would)\s+(?:i|you|we)|what\s+(?:is|does|would)|"
    r"why\s+(?:is|did|does)|where\s+(?:is|are)|who\s+(?:is|can)|"
    r"tell\s+me\s+about|explain)\b",
    re.IGNORECASE,
)
_SHELL_VERBS = frozenset({
    "run", "rerun", "re-run", "execute", "restart", "deploy", "install",
    "start", "stop", "commit", "push",
})
_MESSAGE_VERBS = frozenset({"send", "resend", "re-send"})
_FILE_VERBS = frozenset({
    "fix", "update", "change", "delete", "remove", "create", "write", "apply",
    "add", "set", "move", "copy", "rename",
})
_SCHEDULE_VERBS = frozenset({
    "schedule", "remind", "cancel", "pause", "resume", "update", "delete",
    "remove", "create", "add", "set",
})
_TASK_VERBS = frozenset({
    "cancel", "pause", "resume", "update", "delete", "remove", "create", "add",
    "run",
})
_MEMORY_VERBS = frozenset({
    "remember", "add", "update", "delete", "remove", "forget", "create", "set",
})
_COMPLETION_CLAIM = re.compile(
    r"(?i)\b(?:"
    r"i\s+(?:have\s+)?(?:already\s+)?(?:re-?ran|ran|sent|resent|fixed|updated|"
    r"created|deleted|removed|restarted|deployed|installed|applied|moved|"
    r"renamed|committed|pushed|issued)"
    r"|(?:the\s+)?(?:fix|change|update|card|command|query)\s+(?:is|was)\s+"
    r"(?:live|written|applied|done|issued|sent|re-?run)"
    r")\b"
)
# An intention is not a result either: the 1 Dec case said "I already have a
# corrected version" and never ran it.
_PENDING_ACTION = re.compile(
    r"(?i)\b(?:"
    r"i\s+(?:already\s+)?(?:have|'ve)\s+(?:a\s+|the\s+)?"
    r"(?:corrected|fixed|updated|new|better)\s+"
    r"(?:version|copy|command|query|fix|card)"
    r"|i(?:'ll|\s+will)\s+(?:re-?run|run|send|resend|fix|update|apply|issue)"
    r"|let\s+me\s+(?:re-?run|run|send|resend|fix|update|apply|issue)"
    r")\b"
)


@dataclass(frozen=True, slots=True)
class ActionRequest:
    """An explicit action the owner asked for in this turn."""

    kind: str
    label: str
    tools: frozenset[str]
    reference_id: str = ""
    reference: str = ""
    reference_tokens: frozenset[str] = frozenset()

    def satisfied(self, executed: set[str] | frozenset[str]) -> bool:
        return bool(self.tools & set(executed))

    def satisfied_by(self, executed: list[tuple[str, dict]]) -> bool:
        """Check the executed calls, not only their names.

        For an approval re-run the command itself matters: a cleanup command
        run instead of the requested query is not the assigned task.
        """
        names = {name for name, _ in executed}
        if not (self.tools & names):
            return False
        if self.kind != "approval_rerun" or not self.reference_tokens:
            return True
        for name, arguments in executed:
            if name not in SHELL_TOOLS:
                continue
            command = str((arguments or {}).get("command") or "")
            if self.reference_tokens & meaningful_tokens(command):
                return True
        return False

    def with_reference(self, command: str) -> "ActionRequest":
        from dataclasses import replace

        return replace(
            self,
            reference=command,
            reference_tokens=frozenset(meaningful_tokens(command)),
        )

    def nudge(self) -> str:
        names = ", ".join(sorted(self.tools)) or "an action tool"
        return (
            "TASK DISCIPLINE CHECK: the owner asked you to "
            f"{self.label}, but no matching tool has run in this turn "
            f"({names}). Do it now with a real tool call. If the original "
            "request cannot be done as stated, say so in one sentence and then "
            "perform the corrected version immediately. Do not describe a "
            "corrected version or say the work is done unless the tool actually "
            "ran and returned a result. Do not switch to another issue or "
            "investigation."
        )

    def failure_note(self, *, claimed: bool = False) -> str:
        prefix = (
            "I did not complete the requested action, even though the reply "
            "above suggested it was done: "
            if claimed
            else "I did not complete the requested action: "
        )
        return (
            f"{prefix}no matching tool ran to {self.label} in this turn. "
            "Tell me to retry, or confirm that you want the result only as an "
            "explanation rather than an action."
        )


def _kind_for(verb: str, text: str) -> ActionRequest | None:
    lowered = verb.lower()
    approval = _APPROVAL_REF.search(text)
    reference_id = approval.group(0) if approval else ""
    if reference_id and lowered in _SHELL_VERBS | {"send", "resend", "re-send"}:
        if lowered in _MESSAGE_VERBS:
            return ActionRequest(
                "approval_resend", "re-send the approval card", MESSAGE_TOOLS,
                reference_id=reference_id,
            )
        return ActionRequest(
            "approval_rerun", "re-run the command behind the approval", SHELL_TOOLS,
            reference_id=reference_id,
        )
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    if lowered in {"schedule", "remind"} or (
        lowered in _SCHEDULE_VERBS
        and words & {"schedule", "schedules", "reminder", "reminders"}
    ):
        return ActionRequest("schedule", "create or change the schedule", SCHEDULE_TOOLS)
    if lowered in _TASK_VERBS and words & {"task", "tasks", "job", "jobs"}:
        return ActionRequest("task", "create or change the task", TASK_TOOLS)
    if lowered in _MEMORY_VERBS and (
        lowered == "remember" or "memory" in words or "memories" in words
    ):
        return ActionRequest("memory", "store the requested memory", MEMORY_TOOLS)
    if lowered in _SHELL_VERBS:
        return ActionRequest("shell", "run the requested command", SHELL_TOOLS)
    if lowered in _MESSAGE_VERBS:
        return ActionRequest("message", "send the requested message", MESSAGE_TOOLS)
    if lowered in _FILE_VERBS:
        return ActionRequest("file", "make the requested file change", FILE_TOOLS)
    return None


def assess_action_request(text: str) -> ActionRequest | None:
    """Return the action this message asks for, or ``None``.

    Only an imperative request counts. A question, an explanation request or a
    plain conversation turn returns ``None`` so normal replies are unaffected.
    """
    value = " ".join(str(text or "").split())
    if not value or _EXPLANATORY.match(value):
        return None
    match = _IMPERATIVE.match(value)
    if not match:
        return None
    return _kind_for(match.group("verb"), value)


def claims_completed_action(text: str) -> bool:
    """True when a reply claims an action result."""
    return bool(_COMPLETION_CLAIM.search(str(text or "")))


def describes_pending_action(text: str) -> bool:
    """True when a reply offers an action ("I have a corrected version")."""
    return bool(_PENDING_ACTION.search(str(text or "")))


def reports_action_state(text: str) -> bool:
    """True when a reply talks about the action as done or about to be done."""
    return claims_completed_action(text) or describes_pending_action(text)


def assigned_task_block(text: str, request: ActionRequest | None = None) -> str:
    """System-prompt block that pins this turn to the owner's request."""
    excerpt = " ".join(str(text or "").split())[:600]
    lines = [
        "ASSIGNED TASK (this turn):",
        f"- The owner asked: {json.dumps(excerpt, ensure_ascii=True)}",
        "- Do exactly this. Do not switch to another issue, task or investigation; "
        "adjacent work is not the answer to this request.",
        "- If the requested action cannot be done as stated, say so in one "
        "sentence, then do the corrected version in this same turn.",
        "- Never report an intention as a result. \"I have a corrected version\" "
        "is not done; running it is.",
        "- Before saying an action is done, verify the tool actually ran and "
        "returned a result. Report only the asked-for outcome.",
    ]
    if request is not None:
        names = ", ".join(sorted(request.tools))
        lines.append(
            f"- Required evidence for this turn: a tool from [{names}] must run "
            f"before you report that you {request.label}."
        )
    return "\n".join(lines)


__all__ = [
    "ALL_ACTION_TOOLS",
    "ActionRequest",
    "FILE_TOOLS",
    "MEMORY_TOOLS",
    "MESSAGE_TOOLS",
    "SCHEDULE_TOOLS",
    "SHELL_TOOLS",
    "TASK_TOOLS",
    "assess_action_request",
    "assigned_task_block",
    "claims_completed_action",
    "describes_pending_action",
    "meaningful_tokens",
    "reports_action_state",
]
