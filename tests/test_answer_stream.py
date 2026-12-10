"""The shared answer-stream sanitizer and its wiring into the chat paths."""

from __future__ import annotations

from typing import Any

import pytest

from leo.config import (
    ChannelsConfig,
    ModelConfig,
    ModelProviderConfig,
    Settings,
    StreamingConfig,
)
from leo.contracts import StreamChunk, Usage
from leo.core import LeoApp
from leo.integrations.messaging import MessagingAdapter
from leo.models.answer_stream import (
    AnswerStreamSanitizer,
    sanitize_answer_text,
    sanitize_stream,
)

# Built from pieces so the source file never contains a literal tag.
_OPEN = "<" + "think" + ">"
_CLOSE = "<" + "/think" + ">"
_REASONING_OPEN = "<" + "reasoning" + ">"
_REASONING_CLOSE = "<" + "/reasoning" + ">"


def _streamed(text: str, size: int) -> str:
    sanitizer = AnswerStreamSanitizer()
    parts = [
        sanitizer.feed(text[index:index + size])
        for index in range(0, len(text), size)
    ]
    parts.append(sanitizer.flush())
    return "".join(parts)


# --- sanitizer unit behaviour ------------------------------------------------

def test_think_block_is_stripped_across_chunk_boundaries() -> None:
    text = f"before {_OPEN}private plan{_CLOSE} after"
    expected = "before  after"
    assert sanitize_answer_text(text) == expected
    for size in (1, 2, 3, 5, 13, 1000):
        assert _streamed(text, size) == expected, size


def test_chunk_split_inside_the_tags_never_leaks() -> None:
    for split in range(1, len(_OPEN)):
        sanitizer = AnswerStreamSanitizer()
        visible = sanitizer.feed("answer " + _OPEN[:split])
        visible += sanitizer.feed(_OPEN[split:] + "secret plan")
        visible += sanitizer.feed(_CLOSE + " done")
        visible += sanitizer.flush()
        assert "secret" not in visible and "think" not in visible
        assert visible == "answer  done"
    for split in range(1, len(_CLOSE)):
        sanitizer = AnswerStreamSanitizer()
        visible = sanitizer.feed("answer " + _OPEN + "secret plan" + _CLOSE[:split])
        visible += sanitizer.feed(_CLOSE[split:] + " done")
        visible += sanitizer.flush()
        assert "secret" not in visible and "think" not in visible
        assert visible == "answer  done"


def test_special_tokens_are_removed() -> None:
    assert sanitize_answer_text(
        "<|begin_of_sentence|>Hello<|end_of_sentence|>"
    ) == "Hello"
    # Same token, gateway-style spelling with spaces and fullwidth bars.
    assert sanitize_answer_text("< | begin__of__sentence | >Hi") == "Hi"
    assert sanitize_answer_text("<｜end▁of▁sentence｜>Bye") == "Bye"


def test_special_token_split_across_chunks_is_removed() -> None:
    token = "<|begin_of_sentence|>"
    for split in range(1, len(token)):
        sanitizer = AnswerStreamSanitizer()
        visible = sanitizer.feed("a" + token[:split])
        visible += sanitizer.feed(token[split:] + "b")
        visible += sanitizer.flush()
        assert visible == "ab", split


def test_lone_closer_drops_the_reasoning_before_it() -> None:
    """An opener consumed by the template still leaves the answer clean."""
    leaked = (
        "<|begin_of_sentence|>\n"
        "The command is a setting change.\n"
        f"Done{_CLOSE}Done - recall is off.\n"
    )
    assert sanitize_answer_text(leaked) == "Done - recall is off.\n"


def test_bare_marker_that_really_opens_a_block_is_kept_as_an_opener() -> None:
    text = f"answer {_OPEN}the plan{_CLOSE} done"
    assert sanitize_answer_text(text) == "answer  done"


def test_reasoning_channel_tokens_are_stripped() -> None:
    assert sanitize_answer_text("a<|think|>b<|/think|>c") == "ac"
    assert sanitize_answer_text("plan<|end_of_thought|>the answer") == "the answer"
    assert sanitize_answer_text("plan</|end▁of▁thinking|>the answer") == "the answer"


def test_unterminated_think_block_is_never_emitted() -> None:
    sanitizer = AnswerStreamSanitizer()
    assert sanitizer.feed(f"visible {_REASONING_OPEN}hidden chain") == "visible "
    assert sanitizer.feed(" more hidden") == ""
    assert sanitizer.flush() == ""


def test_html_fragment_stream_is_bounded_and_empties_are_dropped() -> None:
    fragments = ["<div>", "", ">", "", "<div", ">", ""] * 50
    sanitizer = AnswerStreamSanitizer()
    emitted: list[str] = []
    for fragment in fragments:
        visible = sanitizer.feed(fragment)
        if visible:
            emitted.append(visible)
    emitted.append(sanitizer.flush())
    # Nothing is lost and nothing empty is forwarded.
    assert "".join(emitted) == "".join(fragments)
    assert all(part for part in emitted[:-1])


@pytest.mark.asyncio
async def test_sanitize_stream_forwards_only_text_and_finishes_the_block() -> None:
    async def source():
        yield StreamChunk(kind="reasoning", text="summary")
        yield StreamChunk(kind="text", text="<|begin_of_sentence|>")
        yield StreamChunk(kind="text", text="hello ")
        yield StreamChunk(kind="text", text="")

    chunks = [chunk async for chunk in sanitize_stream(source())]
    assert chunks[0].kind == "reasoning" and chunks[0].text == "summary"
    assert "".join(chunk.text for chunk in chunks if chunk.kind == "text") == "hello "


# --- app wiring -------------------------------------------------------------

class _ScriptedRouter:
    """Streams a fixed script and records the requests it receives."""

    def __init__(self, script: list[str]) -> None:
        self.script = script
        self.requests: list[Any] = []
        self.last_stream_provider = "scripted"
        self.last_stream_tool_calls: list[dict[str, Any]] = []
        self.last_stream_usage = Usage(estimated=True)
        self.last_stream_finish_reason = "stop"
        self.last_stream_content = ""

    async def stream_events(self, request):
        self.requests.append(request)
        for piece in self.script:
            yield StreamChunk(kind="text", text=piece)
        self.last_stream_content = "".join(self.script)


def _settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    settings.channels = ChannelsConfig(default_mode="open")
    return settings


class _FakeAdapter(MessagingAdapter):
    """The existing fake transport, standing in for the Telegram adapter."""

    channel = "telegram"
    supports_webhook = True
    supports_polling = False

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.edits: list[tuple[str, str, str]] = []

    async def send(self, target: str, text: str, **kwargs: Any) -> dict[str, Any]:
        self.sent.append((str(target), str(text)))
        return {
            "channel": self.channel, "target": str(target),
            "success": True, "message_id": f"prov-{len(self.sent)}",
        }

    async def edit_message_text(
        self, target: str, message_id: str, text: str, reply_markup=None, **kwargs: Any
    ) -> bool:
        self.edits.append((str(target), str(message_id), str(text)))
        return True


@pytest.mark.asyncio
async def test_ask_stream_never_emits_reasoning_or_special_tokens() -> None:
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _ScriptedRouter([
        "<|begin_of_sentence|>",
        _REASONING_OPEN,
        "Private plan.",
        _REASONING_CLOSE,
        "The answer.",
    ])
    try:
        events = [
            event async for event in app.ask_stream("question", channel="test")
        ]
    finally:
        await app.shutdown()

    deltas = "".join(
        event["delta"] for event in events if event.get("type") == "message.delta"
    )
    finished = [event for event in events if event.get("type") == "message.finished"]
    assert finished
    for text in (deltas, finished[-1]["content"]):
        assert "Private plan" not in text
        assert "begin_of_sentence" not in text
        assert "reasoning" not in text
        assert "The answer." in text


@pytest.mark.asyncio
async def test_orphan_closer_is_cleaned_from_the_delivered_answer() -> None:
    """The exact live shape: no opener, bare closer, answer after it."""
    app = LeoApp(_settings())
    await app.initialize()
    app.router = _ScriptedRouter([
        "<|begin_of_sentence|>\n",
        "The command is a setting change.\n",
        "Done",
        _CLOSE,
        "Done - recall is off.",
    ])
    try:
        events = [
            event async for event in app.ask_stream("question", channel="test")
        ]
    finally:
        await app.shutdown()
    finished = [event for event in events if event.get("type") == "message.finished"]
    assert finished
    answer = finished[-1]["content"]
    assert "The command is a setting change" not in answer
    assert "begin_of_sentence" not in answer
    assert "Done - recall is off." in answer


@pytest.mark.asyncio
async def test_empty_round_never_replays_the_previous_stream_content() -> None:
    """A round that streams no text must not resurrect an older answer."""
    router = _ScriptedRouter([])
    router.last_stream_content = "the previous answer"
    app = LeoApp(_settings())
    await app.initialize()
    app.router = router
    try:
        events = [
            event async for event in app.ask_stream("current question", channel="test")
        ]
    finally:
        await app.shutdown()
    finished = [event for event in events if event.get("type") == "message.finished"]
    assert finished
    assert "the previous answer" not in finished[-1]["content"]


@pytest.mark.asyncio
async def test_telegram_streaming_path_delivers_sanitized_text() -> None:
    """The live answer card and final message never carry the think block."""
    settings = _settings()
    settings.streaming = StreamingConfig(
        enabled=True, channels=["telegram"], min_chars=20,
        interval_seconds=0.5, max_live_chars=3_800,
    )
    app = LeoApp(settings)
    await app.initialize()
    adapter = _FakeAdapter()
    app.gateway.adapters["telegram"] = adapter
    app.router = _ScriptedRouter([
        "<|begin_of_sentence|>",
        _REASONING_OPEN,
        "Private plan about the last command.",
        _REASONING_CLOSE,
        "Here is the real answer to the current question, long enough to stream.",
    ])
    routed = await app.gateway.receive(_message("meri salary kitni h"))
    try:
        summary = await app.gateway.drain_outbox()
    finally:
        await app.shutdown()

    assert summary["processed"] == 1
    delivered = [text for _, text in adapter.sent] + [text for _, _, text in adapter.edits]
    assert delivered
    for text in delivered:
        assert "Private plan" not in text
        assert "begin_of_sentence" not in text
        assert "reasoning" not in text
    rows = await _assistant_rows(routed["conversation_id"])
    assert rows and "Private plan" not in rows[-1]


def _message(text: str):
    from leo.integrations.messaging import NormalizedMessage

    return NormalizedMessage(
        channel="telegram", sender="alice", sender_id="u1",
        conversation_ref="chat-1", text=text, message_id="m-1",
    )


async def _assistant_rows(conversation_id: str) -> list[str]:
    from leo import db

    rows = await db.fetchall(
        "SELECT content FROM messages WHERE conversation_id=? AND role='assistant' ORDER BY id",
        (conversation_id,),
    )
    return [str(row["content"]) for row in rows]
