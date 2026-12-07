"""Detect a provider context-overflow error so a turn can compact and retry.

Providers do not share an error vocabulary: OpenAI says "maximum context length",
Anthropic says "prompt is too long", Gemini says "input token count exceeds",
DeepSeek/GLM often surface "context_length_exceeded" or a plain 400 with
"too many tokens". A turn that hits one of these currently fails and the
operator sees an error for work that would have succeeded after compaction.

This module is deliberately tiny and pure: given an exception (or a provider's
error text), say whether it is an overflow. Nothing here compacts, retries or
touches state — the caller owns that policy.

Deliberate properties:

* **Narrow.** Only phrases that name a *size* limit match. A generic 400, a 401,
  a rate limit or a transport failure returns False, because retrying those
  after a compaction would waste a model call and hide the real cause.
* **Case- and whitespace-insensitive**, so a provider's line wrapping or a JSON
  body embedded in the message does not hide the match.
* **No secrets.** It reads ``str(exc)`` only; it never logs or returns it.
"""

from __future__ import annotations

import re
from typing import Any

#: Phrases a provider uses when the *prompt* is too large. Each is specific
#: enough that a generic failure cannot match it by accident.
_OVERFLOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"maximum\s+context\s+length", re.IGNORECASE),
    re.compile(r"context[\s_-]?length[\s_-]?exceeded", re.IGNORECASE),
    re.compile(r"context\s+window\s+(?:is\s+)?(?:exceeded|too\s+small|overflow)", re.IGNORECASE),
    re.compile(r"prompt\s+is\s+too\s+long", re.IGNORECASE),
    re.compile(r"input\s+(?:is\s+)?too\s+long", re.IGNORECASE),
    re.compile(r"input\s+token\s+count\s+exceeds", re.IGNORECASE),
    re.compile(r"too\s+many\s+(?:input\s+)?tokens", re.IGNORECASE),
    re.compile(r"exceeds\s+the\s+(?:model'?s\s+)?(?:maximum\s+)?context", re.IGNORECASE),
    re.compile(r"reduce\s+(?:the\s+)?length\s+of\s+the\s+messages", re.IGNORECASE),
    re.compile(r"request\s+too\s+large", re.IGNORECASE),
    # 413 is unambiguous: the request body was refused for size.
    re.compile(r"\b413\b"),
)

#: A provider that reports the overflow as a structured code.
_OVERFLOW_CODES = frozenset(
    {
        "context_length_exceeded",
        "context_overflow",
        "prompt_too_long",
        "input_too_long",
        "request_too_large",
        "token_limit_exceeded",
    }
)


def is_context_overflow(exc: BaseException | str | None) -> bool:
    """True only when this failure says the *input* was too large.

    ``exc`` may be an exception (its ``str``, ``detail`` and ``code`` are read)
    or already-extracted text.
    """
    if exc is None:
        return False
    parts: list[str] = []
    if isinstance(exc, str):
        parts.append(exc)
    else:
        code = str(getattr(exc, "code", "") or "").strip().lower()
        if code in _OVERFLOW_CODES:
            return True
        parts.append(str(exc))
        detail = getattr(exc, "detail", None)
        if detail:
            parts.append(str(detail))

    for text in parts:
        if not text:
            continue
        for pattern in _OVERFLOW_PATTERNS:
            if pattern.search(text):
                return True
    return False


def overflow_detail(exc: BaseException | str | None) -> dict[str, Any]:
    """A log-safe record: the verdict and the exception class, never the text."""
    return {
        "context_overflow": is_context_overflow(exc),
        "error_type": type(exc).__name__ if exc is not None else "",
    }


__all__ = ["is_context_overflow", "overflow_detail"]
