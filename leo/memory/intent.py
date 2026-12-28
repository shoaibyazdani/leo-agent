"""Plain-language memory intents: remember, correct, recall, instruct.

This is deliberately deterministic and local. The user's explicit memory
instructions must not depend on a model calling the right tool, so the turn
pipeline classifies them before the model runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_LEAD = re.compile(r"^(?:hey\s+leo|leo)[,:\s]+", re.IGNORECASE)
_TRAIL = re.compile(r"[\s.!?]+$")

_LIST_INSTRUCTIONS = re.compile(
    r"^(?:what\s+are|list|show|tell\s+me)(?:\s+my|\s+your)?\s+"
    r"(?:standing\s+)?(?:instructions|rules)(?:\s+please)?$",
    re.IGNORECASE,
)
_REMOVE_INSTRUCTION = re.compile(
    r"^(?:please\s+)?(?:forget|remove|drop|delete|stop\s+applying)\s+"
    r"(?:the\s+)?(?:standing\s+)?(?:instruction|rule)\s*"
    r"(?:about|for|that|on)?\s*(.*)$",
    re.IGNORECASE,
)
_RECALL = re.compile(
    r"^(?:please\s+)?(?:"
    r"what\s+(?:do|did)\s+you\s+(?:remember|know)\s+about"
    r"|what\s+have\s+you\s+remembered\s+about"
    r"|what'?s\s+in\s+your\s+memory\s+about"
    r"|recall\s+(?:what\s+you\s+know\s+about\s+)?"
    r"|remind\s+me\s+what\s+you\s+know\s+about"
    r")\s+(.+)$",
    re.IGNORECASE,
)
_INSTRUCTION_FROM_NOW = re.compile(
    r"^(?:from\s+now\s+on|for\s+all\s+future(?:\s+(?:work|chats?|tasks?))?)"
    r"[,:\s]+(.+)$",
    re.IGNORECASE,
)
_INSTRUCTION_IMPERATIVE = re.compile(r"^(always|never)\b(.*)$", re.IGNORECASE)
_INSTRUCTION_REMEMBER = re.compile(
    r"^remember(?:\s+that)?[:\s]+(?:to\s+)?(always|never)\b(.*)$", re.IGNORECASE
)
_INSTRUCTION_STOP = re.compile(
    r"^(?:stop|don'?t)\s+(?:asking|applying|using|suggesting)\b(.*)$", re.IGNORECASE
)
_REMEMBER = re.compile(
    r"^(?:please\s+)?(?:remember(?:\s+that)?|keep\s+in\s+mind(?:\s+that)?|"
    r"save\s+this)[,:\s]+(.+)$",
    re.IGNORECASE,
)
_CORRECTION = re.compile(
    r"^(?:correction[, :]+|(?:no|nope|actually)[,:\s]+"
    r"(?:it's|they're|it\s+is|we\s+use|i\s+use|use)\s+)(.+)$",
    re.IGNORECASE,
)
# "remember when ..." is reminiscing, not a durable write.
_NOT_A_MEMORY = re.compile(r"^(?:when|if|how)\b", re.IGNORECASE)
_EMPTY_DEICTIC = frozenset({"this", "that", "it", "this.", "that.", "it."})
# "never mind" and similar dismissals start with an imperative word but carry
# no rule. They must stay ordinary conversation, not become standing orders.
_NON_INSTRUCTION_RESTS = frozenset(
    {"", "again", "the same", "like this", "mind", "mind.", "mind that", "mind it"}
)


@dataclass(frozen=True, slots=True)
class MemoryIntent:
    """One classified memory action.

    ``kind`` is ``remember``, ``instruction``, ``recall``,
    ``list_instructions`` or ``forget_instruction``.
    """

    kind: str
    content: str = ""
    replace: bool = False


def _clean(text: str) -> str:
    value = _LEAD.sub("", str(text or "").strip())
    value = _TRAIL.sub("", value)
    return " ".join(value.split())


def classify_memory_intent(text: str) -> MemoryIntent | None:
    """Return the memory action the user asked for, or ``None``.

    Only explicit phrasings match. Ordinary conversation ("I remember when…")
    and questions ("do you remember…?") are left to the normal turn.
    """
    value = _clean(text)
    if not value:
        return None

    if _LIST_INSTRUCTIONS.match(value):
        return MemoryIntent("list_instructions")

    match = _REMOVE_INSTRUCTION.match(value)
    if match:
        target = match.group(1).strip()
        if target:
            return MemoryIntent("forget_instruction", target)
        return MemoryIntent("list_instructions")

    match = _RECALL.match(value)
    if match:
        topic = match.group(1).strip()
        if topic:
            return MemoryIntent("recall", topic)

    match = _INSTRUCTION_FROM_NOW.match(value)
    if match and match.group(1).strip():
        return MemoryIntent("instruction", match.group(1).strip())

    match = _INSTRUCTION_REMEMBER.match(value)
    if match:
        body = f"{match.group(1)} {match.group(2)}".strip()
        if body:
            return MemoryIntent("instruction", body)

    match = _INSTRUCTION_IMPERATIVE.match(value)
    if match:
        verb = match.group(1).strip()
        rest = " ".join(match.group(2).split())
        rest_normalized = rest.lower().strip(" .!?")
        # "never mind", "always the same" etc. are conversation, not rules.
        if rest_normalized in _NON_INSTRUCTION_RESTS or rest_normalized.startswith("mind"):
            return None
        body = f"{verb} {rest}".strip()
        if body and body.lower() not in _EMPTY_DEICTIC:
            return MemoryIntent("instruction", body)

    match = _INSTRUCTION_STOP.match(value)
    if match:
        return MemoryIntent("instruction", value)

    match = _CORRECTION.match(value)
    if match and not _NOT_A_MEMORY.match(match.group(1).strip()):
        body = match.group(1).strip()
        if body and body.lower() not in _EMPTY_DEICTIC:
            return MemoryIntent("remember", body, replace=True)

    match = _REMEMBER.match(value)
    if match:
        body = match.group(1).strip()
        if body and not _NOT_A_MEMORY.match(body) and body.lower() not in _EMPTY_DEICTIC:
            return MemoryIntent("remember", body)

    return None


__all__ = ["MemoryIntent", "classify_memory_intent"]
