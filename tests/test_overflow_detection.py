"""Context-overflow detection: narrow enough to retry safely.

A turn that overflows the window fails today. Retrying after compaction only
helps if the failure was genuinely about size, so these tests pin both sides:
the provider phrasings that must match, and the failures that must not.
"""

from __future__ import annotations

import pytest

from leo.models.overflow import is_context_overflow, overflow_detail
from leo.models.provider import ModelError


@pytest.mark.parametrize(
    "text",
    [
        "This model's maximum context length is 1048576 tokens",
        "error: context_length_exceeded",
        "The prompt is too long for the selected model",
        "input token count exceeds the maximum number of tokens allowed",
        "too many tokens in request",
        "Request too large for this endpoint",
        "reduce the length of the messages and try again",
        "input is too long",
        "context window exceeded",
        "HTTP 413 body too large",
    ],
)
def test_provider_overflow_phrasings_are_recognised(text: str) -> None:
    assert is_context_overflow(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "invalid api key",
        "HTTP 429 rate limit exceeded",
        "HTTP 401 unauthorized",
        "connection reset by peer",
        "model not found",
        "content policy violation",
        "bad request: missing field 'messages'",
        "",
    ],
)
def test_unrelated_failures_are_not_overflow(text: str) -> None:
    assert is_context_overflow(text) is False


def test_a_structured_code_is_enough() -> None:
    exc = ModelError("provider refused", code="context_length_exceeded")
    assert is_context_overflow(exc) is True


def test_the_detail_field_is_read_when_the_message_is_generic() -> None:
    exc = ModelError("provider error")
    exc.detail = "maximum context length is 128000 tokens"  # type: ignore[attr-defined]
    assert is_context_overflow(exc) is True


def test_a_none_error_is_not_overflow() -> None:
    assert is_context_overflow(None) is False


def test_the_log_record_carries_the_verdict_not_the_text() -> None:
    exc = ModelError("secret-looking detail here", code="model_error")
    record = overflow_detail(exc)

    assert record == {"context_overflow": False, "error_type": "ModelError"}
    assert "secret-looking" not in str(record)
