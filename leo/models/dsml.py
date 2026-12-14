"""Recover tool calls that a model emitted as DSML text.

Some gateways render a structured tool call as DeepSeek-style markup inside the
assistant *message* instead of the provider's native tool-call channel::

    <|DSML|calls>
    <|DSML|invoke name="shell">
    <|DSML|parameter name="command" string="true">pwd</|DSML|parameter>
    </|DSML|invoke>
    </|DSML|calls>

Nothing in the provider adapters recognizes that shape, so without this module
the block is treated as ordinary prose and delivered to the user while the tool
never runs. :func:`extract_dsml_tool_calls` turns the block into canonical LEO
tool calls and returns the surrounding text with every DSML fragment removed.

The parser is deliberately forgiving: a truncated block, a stray ``invoke``
outside a ``calls`` wrapper, or a malformed parameter still yields whatever
calls can be recovered, and no ``<|DSML|`` markup survives in the returned
text. The sentinel's bars may be ASCII (``|``) or fullwidth (``｜``), in any
combination; models have emitted both. That makes the function safe to use as
a delivery guard as well as a recovery path.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..contracts import new_id

DSML = "<|DSML|"

# Some models emit the sentinel with fullwidth vertical bars (U+FF5C) instead of
# ASCII pipes. Normalizing the model's bytes is not an option, so every pattern
# accepts either bar; mixing them within one tag is covered too.
_BAR = r"[|\uff5c]"

_CALLS_BLOCK = re.compile(
    rf"<{_BAR}DSML{_BAR}calls\b[^>]*>(.*?)</{_BAR}DSML{_BAR}calls\s*>",
    re.DOTALL | re.IGNORECASE,
)
_INVOKE = re.compile(
    rf"<{_BAR}DSML{_BAR}invoke\b([^>]*)>(.*?)</{_BAR}DSML{_BAR}invoke>",
    re.DOTALL | re.IGNORECASE,
)
_PARAMETER = re.compile(
    rf"<{_BAR}DSML{_BAR}parameter\b([^>]*)>(.*?)</{_BAR}DSML{_BAR}parameter>",
    re.DOTALL | re.IGNORECASE,
)
_ANY_TAG = re.compile(rf"</?{_BAR}DSML{_BAR}[^>]*>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_DSML_MARKER = re.compile(rf"<{_BAR}DSML{_BAR}", re.IGNORECASE)


def contains_dsml(text: str | None) -> bool:
    """True when *text* carries DSML markup and must not be shown as prose."""
    return bool(text) and _DSML_MARKER.search(str(text)) is not None


def dsml_index(text: str | None) -> int:
    """Offset of the first DSML sentinel in *text*, or -1 when absent."""
    match = _DSML_MARKER.search(str(text or ""))
    return match.start() if match is not None else -1


def parse_attributes(raw: str) -> dict[str, str]:
    """Public wrapper: attributes of one invoke/parameter tag."""
    return _attributes(raw)


def decode_value(raw: str, string_flag: str | None) -> Any:
    """Public wrapper: decode a parameter body (see :func:`_value`)."""
    return _value(raw, string_flag)


def _attributes(raw: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for match in _ATTRIBUTE.finditer(raw or ""):
        value = match.group(2) if match.group(2) is not None else match.group(3)
        found[match.group(1).lower()] = value or ""
    return found


def _value(raw: str, string_flag: str | None) -> Any:
    """Decode a parameter body the way the DSML writer declared it.

    ``string="true"`` is literal text (commands keep their exact spacing).
    Otherwise a JSON scalar/object is decoded so ``string="false"`` carries a
    real int/bool/list instead of the string "60" or "true".
    """
    if (string_flag or "").lower() == "true":
        return raw
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        return json.loads(stripped)
    except (ValueError, TypeError):
        return stripped


def _parse_invoke(attributes: str, body: str) -> dict[str, Any] | None:
    name = _attributes(attributes).get("name", "").strip()
    if not name:
        return None
    arguments: dict[str, Any] = {}
    for parameter in _PARAMETER.finditer(body):
        attributes_text, value = parameter.group(1), parameter.group(2)
        parsed = _attributes(attributes_text)
        key = parsed.get("name", "").strip()
        if not key:
            continue
        arguments[key] = _value(value, parsed.get("string"))
    return {
        "id": new_id("call"),
        "name": name,
        "arguments": arguments,
        "actor": "assistant",
    }


def _calls_in(body: str) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for match in _INVOKE.finditer(body):
        call = _parse_invoke(match.group(1), match.group(2))
        if call is not None:
            calls.append(call)
    return calls


def extract_dsml_tool_calls(text: str | None) -> tuple[str, list[dict[str, Any]]]:
    """Split *text* into clean prose and the tool calls encoded as DSML.

    Returns ``(cleaned_text, calls)``. ``calls`` uses the canonical LEO shape
    (``id``/``name``/``arguments``/``actor``); ``cleaned_text`` never contains a
    DSML tag, even when the block was malformed.
    """
    original = str(text or "")
    if not contains_dsml(original):
        return original, []

    calls: list[dict[str, Any]] = []
    cleaned = original

    def take_block(match: re.Match[str]) -> str:
        calls.extend(_calls_in(match.group(1)))
        return ""

    cleaned = _CALLS_BLOCK.sub(take_block, cleaned)

    # A wrapped block that lost its closing tag still has parseable invokes.
    def take_invoke(match: re.Match[str]) -> str:
        call = _parse_invoke(match.group(1), match.group(2))
        if call is not None:
            calls.append(call)
        return ""

    cleaned = _INVOKE.sub(take_invoke, cleaned)

    # A sentinel still present means the block was truncated or malformed:
    # everything from it on is model plumbing, never user-visible prose.
    position = dsml_index(cleaned)
    if position >= 0:
        cleaned = cleaned[:position]
    cleaned = _ANY_TAG.sub("", cleaned)
    position = dsml_index(cleaned)
    if position >= 0:  # defensive: no markup may survive the strip
        cleaned = cleaned[:position]

    # Collapse only the whitespace runs this stripping introduced.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, calls
