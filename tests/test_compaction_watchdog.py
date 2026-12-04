"""The compaction watchdog: a hung summarizer must not hang the turn.

Automatic compaction runs inside a turn. The retry loop already handled
provider *errors* and empty responses; a provider that simply never answers
hung the whole compaction, and with it the turn. These tests drive a provider
that never returns and assert the bounded outcome: the call returns within the
configured ceiling, the reason names the timeout, and with the default
``on_timeout: deterministic`` an automatic compaction still commits a usable
boundary instead of leaving the session flooded forever.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from leo import db
from leo import db
from leo.models import compaction
from leo.models.compaction import CompactionConfig, CompactionEngine
from leo.contracts import ChatMessage


class HangingProvider:
    """A provider whose complete() never returns."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: Any) -> Any:
        self.calls += 1
        await asyncio.sleep(3600)


class HangingThenGoodProvider(HangingProvider):
    """Hangs on the first call, answers on the next — the retry path."""

    def __init__(self, good_response: Any) -> None:
        super().__init__()
        self.good_response = good_response

    async def complete(self, request: Any) -> Any:
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(3600)
        return self.good_response


class Response:
    def __init__(self, content: str) -> None:
        self.content = content


def _messages(n: int = 6) -> list[ChatMessage]:
    return [
        ChatMessage(role="user" if i % 2 == 0 else "assistant", content=f"msg {i}: detail-{i}")
        for i in range(n)
    ]


def _engine(**overrides) -> CompactionEngine:
    config = CompactionConfig(
        memory_flush=False,
        identifier_policy="off",
        summarizer_timeout_seconds=5.0,
        keep_recent_tokens=0,
        **overrides,
    )
    return CompactionEngine(config)


@pytest.fixture()
async def db_env(tmp_path):
    db.set_db_path(tmp_path / "leo.db")
    await db.initialize()
    await compaction.init_schema()
    yield


@pytest.mark.timeout(30)
async def test_hung_summarizer_returns_within_the_ceiling(db_env) -> None:
    engine = _engine()
    provider = HangingProvider()
    result = await engine.compact(
        "c-hang", _messages(), provider=provider, budget=100_000,
        message_ids=list(range(1, 7)),
    )
    # The engine retried within the ceiling, then took the deterministic path.
    assert provider.calls == engine.config.corrective_attempts + 1
    assert result.ok is True  # deterministic boundary committed
    assert result.degraded is True


@pytest.mark.timeout(30)
async def test_timeout_reason_names_the_ceiling() -> None:
    engine = _engine()
    result = await engine.compact(
        "c-hang", _messages(), provider=HangingProvider(), budget=100_000, preview=True
    )
    assert result.ok is False
    assert "timed out after 5" in (result.reason or "")


@pytest.mark.timeout(30)
async def test_keep_history_mode_reports_failure_without_a_boundary() -> None:
    engine = _engine(on_timeout="keep_history")
    result = await engine.compact(
        "c-hang", _messages(), provider=HangingProvider(), budget=100_000,
        message_ids=list(range(1, 7)),
    )
    assert result.ok is False
    assert "timed out" in (result.reason or "")


@pytest.mark.timeout(30)
async def test_retry_after_a_timeout_can_still_succeed() -> None:
    good = Response("a fine summary mentioning detail-0")
    engine = _engine()
    provider = HangingThenGoodProvider(good)
    result = await engine.compact(
        "c-retry", _messages(), provider=provider, budget=100_000, preview=True
    )
    assert provider.calls == 2
    assert result.ok is True and not result.degraded


async def test_config_rejects_an_unbounded_timeout() -> None:
    with pytest.raises(ValueError, match="summarizer_timeout_seconds"):
        CompactionConfig(summarizer_timeout_seconds=0.5)
    with pytest.raises(ValueError, match="summarizer_timeout_seconds"):
        CompactionConfig(summarizer_timeout_seconds=7200.0)


async def test_config_default_is_bounded() -> None:
    assert CompactionConfig().summarizer_timeout_seconds == 120.0
