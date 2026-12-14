"""Delivery guard: internal plumbing and degenerated text never reach the user.

The model's text channel is untrusted. Besides reasoning markers (handled by
:mod:`leo.models.answer_stream`) it can carry:

* tool-call markup the provider failed to turn into a structured call -
  ``<invoke name="shell"><parameter name="command">`` or the DSML dialect;
* internal bookkeeping, such as the retention cap marker and content digests;
* a degenerated reply: runaway repetition or an absurd length.

This module recovers calls where it safely can, removes the rest, and reports
degeneration so the turn can refuse to deliver it. It is pure text processing:
the caller decides whether to execute a recovered call, retry, or surface a
clean error. Nothing here echoes a credential - redaction happens before and
after this guard.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .dsml import (
    contains_dsml,
    decode_value,
    dsml_index,
    extract_dsml_tool_calls,
    parse_attributes,
)

#: A normal answer may be long (a report, a patch); beyond this it is not a reply.
DEFAULT_MAX_ANSWER_CHARS = 32_000

DEGENERATE_NOTICE = (
    "The model produced a malformed or repetitive reply, so nothing was "
    "delivered. Please retry."
)
TRUNCATED_NOTICE = (
    "The model stream ended in the middle of a tool call, so nothing was "
    "executed. Please retry."
)

_INVOKE_OPEN = "<" + "invoke"
_INVOKE_CLOSE = "</" + "invoke>"
_PARAM_OPEN = "<" + "parameter"
_PARAM_CLOSE = "</" + "parameter>"

_INVOKE = re.compile(
    _INVOKE_OPEN + r"([^>]*)>(.*?)(?:" + re.escape(_INVOKE_CLOSE) + r"|$)",
    re.DOTALL | re.IGNORECASE,
)
_PARAMETER = re.compile(
    _PARAM_OPEN + r"([^>]*)>(.*?)(?:" + re.escape(_PARAM_CLOSE) + r"|$)",
    re.DOTALL | re.IGNORECASE,
)
_TOOL_TAG = re.compile(
    r"</?(?:invoke|parameter|function_calls|function_results|tool_call|tool_result)[^>]*>",
    re.IGNORECASE,
)
_CAP_MARKER = re.compile(
    re.escape("[tool output capped by retention]")
    + r"(?: tool=\S+)?(?: original_chars=\d+)?(?: digest=[0-9a-fA-F]+)?",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"digest=[0-9a-fA-F]{8,}")


@dataclass(frozen=True)
class ToolMarkup:
    """Text with tool markup removed, plus what could be recovered from it."""

    text: str
    calls: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False


def extract_tool_markup(text: str) -> ToolMarkup:
    """Recover tool calls from text markup and remove every fragment.

    DSML blocks are handled first by :func:`extract_dsml_tool_calls`. Plain
    ``<invoke>/<parameter>`` XML is parsed next. An invoke with no closing tag
    is a dropped stream: its partial arguments are NOT executed and
    ``truncated`` is set. Any leftover tag (or a bare parameter opener whose
    invoke was cut off) is removed as well, so no markup survives.
    """
    value, calls = extract_dsml_tool_calls(str(text or ""))
    recovered = list(calls)
    truncated = False

    def take_invoke(match: re.Match[str]) -> str:
        nonlocal truncated
        whole = match.group(0)
        if not whole.rstrip().lower().endswith(_INVOKE_CLOSE):
            truncated = True
            return ""
        name = (parse_attributes(match.group(1)).get("name") or "").strip()
        arguments: dict[str, Any] = {}
        for param in _PARAMETER.finditer(match.group(2)):
            attrs = parse_attributes(param.group(1))
            pname = (attrs.get("name") or "").strip()
            if pname:
                arguments[pname] = decode_value(param.group(2), attrs.get("string"))
        if name:
            recovered.append({"name": name, "arguments": arguments})
        return ""

    value = _INVOKE.sub(take_invoke, value)
    orphan = value.find(_PARAM_OPEN)
    if orphan >= 0:
        # The opening invoke was cut off before this text began; the tail is
        # not an answer either.
        truncated = True
        value = value[:orphan]
    value = _TOOL_TAG.sub("", value)
    return ToolMarkup(text=value, calls=recovered, truncated=truncated)


def strip_internal_markers(text: str) -> str:
    """Remove retention/digest bookkeeping that must never be user-facing."""
    value = _CAP_MARKER.sub("", str(text or ""))
    return _DIGEST.sub("", value)


def degeneration_reason(
    text: str, *, max_chars: int = DEFAULT_MAX_ANSWER_CHARS
) -> str | None:
    """Why an answer looks degenerated, or None when it is plausible.

    Deliberately conservative: only absurd length, a line repeated many times,
    or the same long block repeated. A false positive would hide a real answer,
    so the thresholds sit far past normal prose.
    """
    value = str(text or "")
    if len(value) > max_chars:
        return f"length {len(value)} exceeds {max_chars}"
    lines = Counter(
        line.strip() for line in value.splitlines() if len(line.strip()) >= 24
    )
    for line, count in lines.items():
        if count >= 6:
            return f"one {len(line)}-char line repeated {count} times"
    if len(value) >= 600:
        head = value[:200]
        if head.strip() and value.count(head) >= 3:
            return "a 200-char block repeated"
    return None


@dataclass(frozen=True)
class GuardedAnswer:
    """The result of one delivery-guard pass."""

    text: str
    calls: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    degenerate: str | None = None


def guard_answer(
    text: str, *, max_chars: int = DEFAULT_MAX_ANSWER_CHARS
) -> GuardedAnswer:
    """Recover calls, strip internal markers and judge the remaining answer."""
    markup = extract_tool_markup(text)
    clean = strip_internal_markers(markup.text)
    return GuardedAnswer(
        text=clean,
        calls=markup.calls,
        truncated=markup.truncated,
        degenerate=degeneration_reason(clean, max_chars=max_chars),
    )


def contains_tool_markup(text: str | None) -> bool:
    """True when text carries tool-call markup that must be held back.

    Case-insensitive: extraction is, so the stream hold must be too, or
    ``<INVOKE`` would stream live and only be cleaned afterwards.
    """
    value = str(text or "")
    lowered = value.lower()
    return contains_dsml(value) or _INVOKE_OPEN in lowered or _PARAM_OPEN in lowered


def tool_markup_index(text: str | None) -> int:
    """Offset of the first tool-markup opener, or -1 when absent."""
    value = str(text or "")
    lowered = value.lower()
    positions = [position for position in (
        dsml_index(value), lowered.find(_INVOKE_OPEN), lowered.find(_PARAM_OPEN),
    ) if position >= 0]
    return min(positions) if positions else -1
