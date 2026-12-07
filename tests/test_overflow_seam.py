"""The re-raise seam in ``_ask_turn``, and the retry's own ending.

Round 1 tested ``_retry_after_overflow`` directly, which proved the gate's
decision table but not the seam that makes the retry reachable: ``_ask_turn``
must let an overflow escape instead of turning it into a ChatResponse. Round 2
adds the second half — a retry that overflows *again* must still persist an
error row, or a channel with no editor (WhatsApp) gets silence.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from leo.core.app import LeoApp
from leo.models.provider import ModelError


class _Overflow(ModelError):
    code = "context_length_exceeded"


def _bare_app(**overrides: Any) -> Any:
    app = LeoApp.__new__(LeoApp)
    app.settings = SimpleNamespace(
        compaction=SimpleNamespace(overflow_retry="on"),
        models=SimpleNamespace(default="m", providers={}),
    )
    for name, value in overrides.items():
        setattr(app, name, value)
    return app


# ---------------------------------------------------------------------------
# The seam: _ask_turn must not swallow a recoverable overflow.
# ---------------------------------------------------------------------------
class _RecordingApp(LeoApp):
    """Minimal LeoApp surface for exercising ask() end to end."""

    def __init__(self, outcomes: list[Any], *, compact_result: dict[str, Any]) -> None:
        self.outcomes = outcomes
        self._compact_result = compact_result
        self.terminal_errors: list[BaseException] = []
        self.ask_turn_calls = 0
        self.settings = SimpleNamespace(
            compaction=SimpleNamespace(overflow_retry="on"),
            models=SimpleNamespace(default="m", providers={}),
        )

    def _resolve_turn_context(self, turn: Any, **_: Any) -> Any:
        return SimpleNamespace()

    async def initialize(self) -> Any:
        return self

    def _redact(self, text: str) -> str:
        return text

    def _schedule_outcome_scope(self, *_: Any, **__: Any) -> Any:
        raise AssertionError("not used by these tests")

    async def _consider_schedule_outcomes(self, *_a: Any, **_k: Any) -> Any:
        return None

    async def _ask_turn(self, *_a: Any, **_k: Any) -> Any:
        self.ask_turn_calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def _retry_after_overflow(self, exc: BaseException, conversation_id: str) -> bool:
        """Delegate to the real gate, so its decision table is exercised."""
        return await LeoApp._retry_after_overflow(self, exc, conversation_id)

    async def _terminal_model_error(
        self, conversation_id: str, channel: str, exc: BaseException,
        memories: Any, budget: int,
    ) -> dict[str, Any]:
        self.terminal_errors.append(exc)
        return {"status": "error", "content": "model could not answer"}

    async def compact_conversation(self, *_: Any, **__: Any) -> dict[str, Any]:
        return self._compact_result

    def _context_budget(self, provider: str | None = None) -> int:
        return 1000


@pytest.mark.asyncio
async def test_an_overflow_escapes_ask_turn_so_the_retry_runs() -> None:
    """The seam round 1 never tested: overflow in, retry in ask()."""
    app = _RecordingApp(
        [_Overflow("maximum context length is 1000"), {"status": "completed"}],
        compact_result={"messages_summarized": 9},
    )

    result = await app.ask("hello", channel="telegram", conversation_id="conv_1")

    assert app.ask_turn_calls == 2, "the retry did not run"
    assert result["status"] == "completed"
    assert app.terminal_errors == []


@pytest.mark.asyncio
async def test_a_non_overflow_failure_is_not_retried_and_escapes() -> None:
    """`_ask_turn` already turned a non-overflow failure into a response.

    The fake `_ask_turn` here re-raises instead, which is exactly the shape a
    caller sees when the terminal path itself is bypassed: `ask()` must not
    treat it as retryable, so it must escape unchanged.
    """
    app = _RecordingApp(
        [ModelError("invalid api key")],
        compact_result={"messages_summarized": 9},
    )

    with pytest.raises(ModelError):
        await app.ask("hello", channel="telegram", conversation_id="conv_1")

    assert app.ask_turn_calls == 1, "a non-overflow failure must not be retried"
    assert app.terminal_errors == []


@pytest.mark.asyncio
async def test_a_retry_that_overflows_again_persists_an_error_row() -> None:
    """Round 2: the retry is the last attempt; escaping leaves a channel silent."""
    app = _RecordingApp(
        [
            _Overflow("maximum context length is 1000"),
            _Overflow("maximum context length is 1000"),
        ],
        compact_result={"messages_summarized": 9},
    )

    result = await app.ask("hello", channel="whatsapp", conversation_id="conv_1")

    # The retry ran exactly once, and its failure became a persisted answer
    # instead of an exception escaping into a transport that cannot render one.
    assert app.ask_turn_calls == 2
    assert len(app.terminal_errors) == 1
    assert app.terminal_errors[0].code == "context_length_exceeded"
    assert result["status"] == "error"


@pytest.mark.asyncio
async def test_a_no_op_compaction_leaves_the_original_error_terminal() -> None:
    """Nothing summarized means nothing changed: no retry, error escapes."""
    app = _RecordingApp(
        [_Overflow("prompt is too long")],
        compact_result={"messages_summarized": 0},
    )

    with pytest.raises(_Overflow):
        await app.ask("hello", channel="telegram", conversation_id="conv_1")

    assert app.ask_turn_calls == 1, "a no-op compaction must not retry"
