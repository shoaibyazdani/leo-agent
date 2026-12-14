"""Delivery guard on the real ask path (issue #281).

A scripted router plays the model; the assertions are about what LEO delivers,
not about the model.
"""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.models.output_guard import DEGENERATE_NOTICE, TRUNCATED_NOTICE

INVOKE_OPEN = "<" + "invoke"
INVOKE_CLOSE = "</" + "invoke>"
PARAM_OPEN = "<" + "parameter"
PARAM_CLOSE = "</" + "parameter>"
CAP_MARKER = "[tool output capped by retention]"


class _ScriptedRouter:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        content = self.replies[min(self.calls - 1, len(self.replies) - 1)]
        return ModelResponse(
            content=content,
            model="fake",
            provider="fake",
            usage=Usage(input_tokens=5, output_tokens=2),
        )


def _settings() -> Settings:
    settings = Settings()
    settings.max_chat_tool_rounds = 4
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


async def _run(replies: list[str]) -> dict:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _ScriptedRouter(replies)
    try:
        return await app.ask("do the thing", channel="test")
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_text_form_tool_call_is_executed_not_delivered() -> None:
    reply = await _run([
        f'{INVOKE_OPEN} name="calculator">{PARAM_OPEN} name="expression">21*2{PARAM_CLOSE}{INVOKE_CLOSE}',
        "The answer is 42.",
    ])
    assert reply["content"] == "The answer is 42."
    assert INVOKE_OPEN not in reply["content"]
    assert reply["tool_results"]
    assert reply["tool_results"][0]["name"] == "calculator"


@pytest.mark.asyncio
async def test_retention_marker_is_not_delivered() -> None:
    reply = await _run([
        f"{CAP_MARKER} tool=shell original_chars=5088 digest=6fbdca292d57e0d7\n"
        "Phase 4 report: only the approved cleanups ran."
    ])
    assert CAP_MARKER not in reply["content"]
    assert "digest=" not in reply["content"]
    assert "Phase 4 report" in reply["content"]


@pytest.mark.asyncio
async def test_truncated_tool_fragment_is_not_delivered_as_an_answer() -> None:
    reply = await _run([f'efine\n{PARAM_OPEN} name="path">0'])
    assert reply["content"] == TRUNCATED_NOTICE
    assert reply["status"] == "incomplete"


@pytest.mark.asyncio
async def test_degenerated_reply_is_replaced_by_a_clean_notice() -> None:
    line = "the same long line appears again and again in this reply"
    reply = await _run(["\n".join([line] * 8)])
    assert reply["content"] == DEGENERATE_NOTICE
    assert reply["status"] == "incomplete"


@pytest.mark.asyncio
async def test_degenerated_reply_with_invokes_executes_nothing() -> None:
    line = "No, sweetheart, the OpenBot one. It stopped replying after the update."
    invoke = (
        f'{INVOKE_OPEN} name="calculator">{PARAM_OPEN} name="expression">'
        f"21*2{PARAM_CLOSE}{INVOKE_CLOSE}"
    )
    reply = await _run(["\n".join([line, invoke] * 8)])
    assert reply["content"] == DEGENERATE_NOTICE
    assert reply["status"] == "incomplete"
    assert not reply["tool_results"], "hallucinated calls must not execute"
