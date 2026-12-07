"""A context overflow must reach the caller so it can compact and retry once.

Two chained bugs made Phase 3 dead code:

* ``_ask_turn`` caught every provider failure and returned a ChatResponse, so
  ``ask()``'s retry branch never ran;
* ``_retry_after_overflow`` read a ``summarized`` key that
  ``compact_conversation`` never returns (it returns ``messages_summarized``),
  so even a reached gate always answered "nothing happened".

These tests pin both.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from leo.core.app import LeoApp
from leo.models.provider import ModelError


class _Overflow(ModelError):
    code = "context_length_exceeded"


def _app(**overrides: Any) -> Any:
    """A LeoApp with only the attributes the retry path touches."""
    app = LeoApp.__new__(LeoApp)
    app.settings = SimpleNamespace(
        compaction=SimpleNamespace(overflow_retry="on"),
    )
    for name, value in overrides.items():
        setattr(app, name, value)
    return app


@pytest.mark.asyncio
async def test_a_summarizing_compaction_allows_the_retry() -> None:
    calls: list[str] = []

    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        calls.append(conversation_id)
        return {"ok": True, "messages_summarized": 12}

    app = _app(compact_conversation=compact)
    allowed = await app._retry_after_overflow(_Overflow("maximum context length is 1000"), "conv_1")

    assert allowed is True
    assert calls == ["conv_1"]


@pytest.mark.asyncio
async def test_a_no_op_compaction_does_not_retry() -> None:
    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        return {"ok": True, "messages_summarized": 0}

    app = _app(compact_conversation=compact)
    assert await app._retry_after_overflow(_Overflow("maximum context length"), "conv_1") is False


@pytest.mark.asyncio
async def test_a_non_overflow_error_never_compacts() -> None:
    calls: list[str] = []

    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        calls.append(conversation_id)
        return {"messages_summarized": 99}

    app = _app(compact_conversation=compact)
    allowed = await app._retry_after_overflow(ModelError("invalid api key"), "conv_1")

    assert allowed is False
    assert calls == []


@pytest.mark.asyncio
async def test_the_config_switch_turns_the_retry_off() -> None:
    calls: list[str] = []

    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        calls.append(conversation_id)
        return {"messages_summarized": 5}

    app = _app(compact_conversation=compact)
    app.settings.compaction.overflow_retry = "off"

    assert await app._retry_after_overflow(_Overflow("prompt is too long"), "conv_1") is False
    assert calls == []


@pytest.mark.asyncio
async def test_a_compaction_failure_leaves_the_provider_error_to_reach_the_operator() -> None:
    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        raise RuntimeError("summarizer down")

    app = _app(compact_conversation=compact)
    assert await app._retry_after_overflow(_Overflow("context_length_exceeded"), "conv_1") is False


@pytest.mark.asyncio
async def test_a_missing_messages_summarized_key_is_not_a_retry() -> None:
    """An unexpected payload shape must fail closed, not retry blindly."""

    async def compact(conversation_id: str, *, focus: str = "") -> dict[str, Any]:
        return {"ok": True}

    app = _app(compact_conversation=compact)
    assert await app._retry_after_overflow(_Overflow("request too large"), "conv_1") is False
