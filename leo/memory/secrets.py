"""Secret detection for durable memory writes and recall answers.

Memory is a long-lived prompt input, so a token, key, password, CNIC or OTP
must never become a memory. Detection is deliberately conservative: it matches
an explicit credential shape or a labelled value, not the words "token" or
"password" on their own, so a legitimate note like "rotate the staging token"
still stores.
"""

from __future__ import annotations

import re
from typing import Final

REDACTED: Final = "[redacted secret]"

# Ordered broad -> narrow. The first match short-circuits detection.
_PATTERNS: tuple[re.Pattern[str], ...] = (
    # PEM private keys.
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    # Well-known provider key shapes.
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),
    # JWTs (header.payload.signature).
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
    # Labelled credentials: "password: hunter2", "api_key=abc123".
    re.compile(
        r"(?i)\b(?:api[_\- ]?key|access[_\- ]?key|secret[_\- ]?key|"
        r"client[_\- ]?secret|auth[_\- ]?token|access[_\- ]?token|"
        r"refresh[_\- ]?token|bearer[_\- ]?token|password|passwd|pwd|"
        r"private[_\- ]?key|seed[_\- ]?phrase|mnemonic)\b"
        r"\s*(?:[:=]|is)\s*\S{4,}"
    ),
    # CNIC / identity number. Require the dashed shape or an explicit label:
    # a bare 13-digit number is far more often an epoch-millisecond timestamp.
    re.compile(r"\b\d{5}-\d{7}-\d\b"),
    re.compile(r"(?i)\b(?:cnic|identity (?:card|number)|id card)\b"
               r"[^\d\n]{0,16}\d{5}[- ]?\d{7}[- ]?\d\b"),
    # OTP only when it is labelled; a bare 4-8 digit number is too common.
    re.compile(r"(?i)\b(?:otp|one[\- ]?time (?:code|password)|verification code)\b"
               r"[^\d\n]{0,24}\d{4,8}\b"),
)

# Google-style OAuth client secrets are long and contain a distinctive prefix.
_GOOGLE_SECRET = re.compile(r"\bGOCSPX-[A-Za-z0-9_\-]{10,}\b")


def find_secret(text: str) -> str | None:
    """Return the matched secret text, or ``None`` when the text is clean."""
    value = str(text or "")
    if not value:
        return None
    for pattern in (*_PATTERNS, _GOOGLE_SECRET):
        match = pattern.search(value)
        if match:
            return match.group(0)
    return None


def contains_secret(text: str) -> bool:
    return find_secret(text) is not None


def redact_secrets(text: str) -> str:
    """Replace every recognised secret value with a fixed marker."""
    value = str(text or "")
    for pattern in (*_PATTERNS, _GOOGLE_SECRET):
        value = pattern.sub(REDACTED, value)
    return value


def assert_memory_safe(*values: object) -> None:
    """Raise ``ValueError`` when any supplied value carries a secret.

    Callers pass the fields that become durable memory text: content, tags and
    metadata values. The error deliberately never repeats the secret itself.
    """
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                if find_secret(str(item)) is not None:
                    raise ValueError(
                        "refusing to store a secret as memory (token, key, "
                        "password, CNIC or OTP detected)"
                    )
            continue
        if isinstance(value, dict):
            for item in value.values():
                assert_memory_safe(item)
            continue
        if find_secret(str(value)) is not None:
            raise ValueError(
                "refusing to store a secret as memory (token, key, password, "
                "CNIC or OTP detected)"
            )


__all__ = [
    "REDACTED",
    "assert_memory_safe",
    "contains_secret",
    "find_secret",
    "redact_secrets",
]
