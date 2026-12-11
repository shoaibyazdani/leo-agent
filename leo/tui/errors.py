"""Plain-language turn errors (R33), with raw detail kept in the log.

The operator sees *what happened and what to do* — never a traceback, an RPC
payload or a credential. :func:`plain_error` composes that sentence from the
``error.*`` catalog only; the diagnostic text goes through
:func:`loggable_detail` and belongs in the log file alone.

:func:`classify` is deliberately conservative: it inspects an HTTP status,
a structured ``code``/``message``, the exception type and the exception text,
and only claims a category when a distinctive signal is present. A guess that
is wrong would send the operator to the wrong fix, so unrecognized errors
stay ``unknown``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from leo.tui.strings import t

#: Categories returned by :func:`classify`.
CATEGORIES: tuple[str, ...] = (
    "rate_limit",
    "auth",
    "network",
    "timeout",
    "no_provider",
    "context",
    "tool_failed",
    "unknown",
)

#: Catalog key per category.
_KEYS: dict[str, str] = {
    "rate_limit": "error.rate_limit",
    "auth": "error.auth",
    "network": "error.network",
    "timeout": "error.timeout",
    "no_provider": "error.no_provider",
    "context": "error.context",
    "tool_failed": "error.tool_failed",
    "unknown": "error.unknown",
}

#: A provider name is interpolated into a user sentence, so only a short
#: identifier-shaped value is allowed through; anything else becomes the
#: generic label.
_PROVIDER_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
_GENERIC_PROVIDER = "the provider"

_DETAIL_LIMIT = 2_000


def _has(text: str, *needles: str) -> bool:
    return any(needle in text for needle in needles)


def _status_code(error: Any) -> int | None:
    """Read an HTTP-ish status from the error or its response, if present."""
    candidates = [error]
    response = getattr(error, "response", None)
    if response is not None:
        candidates.append(response)
    if isinstance(error, Mapping):
        for key in ("status_code", "status", "code"):
            value = error.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
    for candidate in candidates:
        for attr in ("status_code", "status", "code"):
            value = getattr(candidate, attr, None)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().isdigit():
                return int(value.strip())
    return None


def _text_of(error: Any) -> str:
    """All the cheap textual signals, lower-cased, in one bounded string."""
    parts: list[str] = [type(error).__name__]
    if isinstance(error, Mapping):
        try:
            parts.append(json.dumps(dict(error), default=str, ensure_ascii=False))
        except (TypeError, ValueError):
            parts.append(str(error))
        for key in ("code", "status", "type", "message", "error", "detail"):
            if key in error:
                parts.append(str(error[key]))
    else:
        parts.append(str(error))
        for attr in ("code", "status", "status_code", "type", "message", "detail"):
            value = getattr(error, attr, None)
            if value is not None and value is not error:
                parts.append(str(value))
    return " ".join(parts).lower()[:8_000]


def classify(error: Any) -> str:
    """Map an error to one of :data:`CATEGORIES`, conservatively.

    Explicit status codes win (429/401/403/408/413/504). Otherwise a few
    distinctive phrases or exception type names are matched, in an order that
    keeps a "connection timed out" a timeout rather than a network error.
    Nothing recognized means ``unknown``.
    """
    status = _status_code(error)
    text = _text_of(error)

    if _has(
        text,
        "no provider",
        "no_provider",
        "provider is not configured",
        "provider not configured",
        "no model configured",
        "no model provider",
    ):
        return "no_provider"
    if status == 429 or _has(
        text,
        "rate limit",
        "rate_limit",
        "rate-limit",
        "too many requests",
        "overloaded",
    ):
        return "rate_limit"
    if status in (401, 403) or _has(
        text,
        "unauthorized",
        "forbidden",
        "invalid api key",
        "invalid_api_key",
        "authentication failed",
        "authenticationerror",
        "permissiondenied",
        "permission denied",
        "credentials rejected",
    ):
        return "auth"
    if status in (408, 504) or _has(
        text, "timeout", "timed out", "timeouterror", "deadline exceeded"
    ):
        return "timeout"
    if status in (502, 503) or _has(
        text,
        "connection error",
        "connectionerror",
        "connection refused",
        "connecterror",
        "getaddrinfo",
        "name or service not known",
        "network is unreachable",
        "network unreachable",
        "server disconnected",
    ):
        return "network"
    if status == 413 or _has(
        text,
        "context length",
        "context_length",
        "context window",
        "maximum context",
        "prompt is too long",
        "input is too long",
        "too many tokens",
        "token limit exceeded",
    ):
        return "context"
    if _has(text, "toolerror", "toolcallerror", "toolfailed") or (
        "tool" in text and _has(text, "failed", "error", "exception")
    ):
        return "tool_failed"
    return "unknown"


def _provider_label(provider: str | None) -> str:
    value = provider.strip() if isinstance(provider, str) else ""
    if value and _PROVIDER_RE.match(value):
        return value
    return _GENERIC_PROVIDER


def plain_error(
    error: Any, *, provider: str | None = None, has_tools: bool = False
) -> str:
    """A plain "what happened + what to do" sentence from the catalog.

    The error object is inspected only to choose the category; none of its
    text is echoed, so a traceback, an RPC payload or a secret cannot reach
    the operator through this function. ``has_tools`` keeps a tool-shaped
    error from being blamed on tools when the turn has none registered.
    """
    kind = classify(error)
    if kind == "tool_failed" and not has_tools:
        kind = "unknown"
    key = _KEYS.get(kind, "error.unknown")
    if kind == "auth":
        return t(key, provider=_provider_label(provider))
    return t(key)


def _escape_controls(text: str) -> str:
    """Escape newlines and control characters so a log entry stays one line."""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\x{code:02x}")
        elif 0x80 <= code <= 0x9F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


def loggable_detail(error: Any) -> str:
    """Raw diagnostic text for the log: one line, at most 2000 characters.

    This is the *only* place raw error text should go. Newlines and controls
    are escaped (log-injection safe) and the result is truncated with an
    ellipsis. ``None`` has no detail and returns an empty string.
    """
    if error is None:
        return ""
    if isinstance(error, BaseException):
        text = f"{type(error).__name__}: {error}"
    elif isinstance(error, Mapping):
        try:
            text = json.dumps(dict(error), default=str, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = repr(error)
    else:
        text = str(error)
    text = _escape_controls(text)
    if len(text) > _DETAIL_LIMIT:
        text = text[: _DETAIL_LIMIT - 3] + "..."
    return text
