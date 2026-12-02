"""DSML tool calls are executed, and DSML markup never reaches the user."""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.models.dsml import contains_dsml, extract_dsml_tool_calls

SHELL_BLOCK = """<|DSML|calls>
<|DSML|invoke name="shell">
<|DSML|parameter name="command" string="true">git status --porcelain=v1</|DSML|parameter>
<|DSML|parameter name="timeout" string="false">60</|DSML|parameter>
</|DSML|invoke>
</|DSML|calls>"""


def _settings(rounds: int = 8) -> Settings:
    settings = Settings()
    settings.max_chat_tool_rounds = rounds
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


# ----------------------------------------------------------------------- parser
def test_extracts_parameters_and_strips_the_block() -> None:
    clean, calls = extract_dsml_tool_calls(f"Working on it.\n\n{SHELL_BLOCK}\n\nDone.")
    assert calls == [
        {
            "id": calls[0]["id"],
            "name": "shell",
            "arguments": {"command": "git status --porcelain=v1", "timeout": 60},
            "actor": "assistant",
        }
    ]
    assert calls[0]["id"]
    assert clean == "Working on it.\n\nDone."
    assert not contains_dsml(clean)


def test_string_parameters_keep_their_exact_text() -> None:
    text = (
        '<|DSML|calls><|DSML|invoke name="shell"><|DSML|parameter '
        'name="command" string="true"> echo \'{"a": 1}\' && true </|DSML|parameter>'
        "</|DSML|invoke></|DSML|calls>"
    )
    _clean, calls = extract_dsml_tool_calls(text)
    assert calls[0]["arguments"]["command"] == ' echo \'{"a": 1}\' && true '


def test_multiple_invokes_and_stray_invokes_both_parse() -> None:
    text = (
        "<|DSML|calls>"
        '<|DSML|invoke name="calculator"><|DSML|parameter name="expression" '
        'string="true">1+1</|DSML|parameter></|DSML|invoke>'
        "</|DSML|calls>"
        '<|DSML|invoke name="calculator"><|DSML|parameter name="expression" '
        'string="true">2+2</|DSML|parameter></|DSML|invoke>'
    )
    clean, calls = extract_dsml_tool_calls(text)
    assert [call["arguments"]["expression"] for call in calls] == ["1+1", "2+2"]
    assert clean == ""


def test_a_truncated_block_never_leaves_markup_behind() -> None:
    clean, calls = extract_dsml_tool_calls(
        'before <|DSML|calls><|DSML|invoke name="shell">oops'
    )
    assert calls == []
    assert clean == "before"
    assert not contains_dsml(clean)


def test_fullwidth_bars_are_recognized_and_stripped() -> None:
    """#139: a model re-emitted the sentinel with fullwidth bars (U+FF5C)."""
    fullwidth = SHELL_BLOCK.replace("|", "\uff5c")
    assert contains_dsml(fullwidth)
    clean, calls = extract_dsml_tool_calls(f"Working.\n\n{fullwidth}\n\nDone.")
    assert [(call["name"], call["arguments"]) for call in calls] == [
        ("shell", {"command": "git status --porcelain=v1", "timeout": 60})
    ]
    assert clean == "Working.\n\nDone."
    assert not contains_dsml(clean)


def test_mixed_ascii_and_fullwidth_bars_parse() -> None:
    mixed = (
        '<｜DSML|calls><|DSML｜invoke name="calculator">'
        '<｜DSML|parameter name="expression" string="true">21*2</|DSML｜parameter>'
        "</｜DSML|invoke></|DSML｜calls>"
    )
    clean, calls = extract_dsml_tool_calls(mixed)
    assert calls[0]["arguments"]["expression"] == "21*2"
    assert clean == ""
    assert not contains_dsml(clean)


def test_a_truncated_fullwidth_block_never_leaks() -> None:
    clean, calls = extract_dsml_tool_calls(
        "before <\uff5cDSML\uff5ccalls><\uff5cDSML\uff5cinvoke name=\"shell\">oops"
    )
    assert calls == []
    assert clean == "before"
    assert not contains_dsml(clean)


# ------------------------------------------------------------------- blocking
class _DsmlThenAnswerRouter:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content=(
                    "Running it.\n\n"
                    '<|DSML|calls><|DSML|invoke name="shell">'
                    '<|DSML|parameter name="command" string="true">echo dsml-executed</|DSML|parameter>'
                    '<|DSML|parameter name="timeout" string="false">30</|DSML|parameter>'
                    "</|DSML|invoke></|DSML|calls>"
                ),
                model="fake-tools",
                provider="fake",
                usage=Usage(input_tokens=10, output_tokens=2),
            )
        assert any(message.role == "tool" and "dsml-executed" in message.content
                   for message in request.messages)
        return ModelResponse(
            content="The shell call ran.",
            model="fake-tools",
            provider="fake",
            usage=Usage(input_tokens=20, output_tokens=5),
        )


@pytest.mark.asyncio
async def test_blocking_turn_executes_a_dsml_shell_call_and_hides_the_markup() -> None:
    from leo import db

    app = LeoApp(_settings())
    await app.initialize()
    app.router = _DsmlThenAnswerRouter()
    try:
        response = await app.ask("run the check", channel="test")
    finally:
        await app.shutdown()

    assert response["content"] == "The shell call ran."
    assert response["tool_results"][0]["name"] == "shell"
    assert "dsml-executed" in response["tool_results"][0]["result"]
    rows = await db.fetchall("SELECT content FROM messages")
    assert not any("<|DSML|" in str(row["content"]) for row in rows)


class _MalformedDsmlRouter:
    async def complete(self, request) -> ModelResponse:
        return ModelResponse(
            content='<|DSML|calls><|DSML|invoke name="shell">\nrm -rf /',
            model="fake-tools",
            provider="fake",
            usage=Usage(input_tokens=1, output_tokens=1),
        )


@pytest.mark.asyncio
async def test_blocking_turn_never_delivers_malformed_dsml() -> None:
    from leo import db

    app = LeoApp(_settings())
    await app.initialize()
    app.router = _MalformedDsmlRouter()
    try:
        response = await app.ask("do it", channel="test")
    finally:
        await app.shutdown()

    assert "DSML" not in response["content"]
    assert "rm -rf" not in response["content"]
    rows = await db.fetchall("SELECT content FROM messages")
    assert not any("<|DSML|" in str(row["content"]) for row in rows)


# ------------------------------------------------------------------ streaming
class _DsmlStreamRouter:
    providers: dict = {}

    def __init__(self) -> None:
        self.calls = 0
        self.last_stream_provider = "fake"
        self.last_stream_content = ""
        self.last_stream_tool_calls: list[dict] = []
        self.last_stream_usage = Usage()

    async def complete(self, request) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                content=(
                    "Working.\n"
                    '<|DSML|calls><|DSML|invoke name="calculator">'
                    '<|DSML|parameter name="expression" string="true">21*2</|DSML|parameter>'
                    "</|DSML|invoke></|DSML|calls>\nFinished."
                ),
                model="fake-tools",
                provider="fake",
                usage=Usage(),
            )
        return ModelResponse(
            content="The answer is 42.",
            model="fake-tools",
            provider="fake",
            usage=Usage(),
        )

    async def stream(self, request):
        response = await self.complete(request)
        self.last_stream_content = response.content
        self.last_stream_tool_calls = response.tool_calls
        self.last_stream_usage = response.usage
        for index in range(0, len(response.content), 9):
            piece = response.content[index:index + 9]
            if piece:
                yield piece


@pytest.mark.asyncio
async def test_streaming_turn_suppresses_dsml_deltas_and_runs_the_tool() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _DsmlStreamRouter()
    try:
        events = [event async for event in app.ask_stream("What is 21 times 2?")]
    finally:
        await app.shutdown()

    deltas = "".join(
        str(event.get("delta") or "")
        for event in events
        if event["type"] == "message.delta"
    )
    assert "DSML" not in deltas
    assert "|DSML|" not in deltas
    finished = next(event for event in events if event["type"] == "tool.finished")
    assert finished["name"] == "calculator"
    assert finished["success"] is True
    final = next(event for event in events if event["type"] == "message.finished")
    assert "DSML" not in final["content"]
    assert final["content"] == "The answer is 42."
