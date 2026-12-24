"""Memory change notice: one plain-text line per durable memory change.

The notice is event-driven: ``MemoryStore.emit_change`` publishes
``memory.changed`` and this subscriber renders it. The tests exercise the real
renderer and a fake adapter, so the exact chat text is proven rather than
assumed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import TurnContext, reset_turn_context, set_turn_context
from leo.events import Event
from leo.logging import JsonFormatter
from leo.memory.change_notice import MemoryChangeNotice, render


class FakeAdapter:
    channel = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.plain_text = False
        self.fail = False

    async def send(self, target: str, text: str, *, silent: bool = False,
                   plain_text: bool = False):
        if self.fail:
            raise RuntimeError("network down")
        self.sent.append((target, text, silent))
        self.plain_text = plain_text
        return {"message_id": "1"}


class FakeGateway:
    def __init__(self, adapters: dict) -> None:
        self.adapters = adapters

    def _adapter(self, channel: str):
        if channel not in self.adapters:
            raise RuntimeError("no adapter")
        return self.adapters[channel]


@pytest.fixture
def env():
    settings = Settings()
    settings.memory.notice.enabled = True
    adapter = FakeAdapter()
    notice = MemoryChangeNotice(FakeGateway({"telegram": adapter}), settings)
    return SimpleNamespace(notice=notice, adapter=adapter, settings=settings)


def _event(
    action: str,
    content: str,
    version: int = 1,
    *,
    conversation_id: str | None = None,
    top_level: bool = True,
) -> Event:
    record: dict[str, object] = {
        "id": "mem_x", "content": content, "version": version,
    }
    payload: dict[str, object] = {
        "action": action, "actor": "memory", "record": record,
    }
    if conversation_id:
        if top_level:
            payload["conversation_id"] = conversation_id
        else:
            record["conversation_id"] = conversation_id
    return Event(topic="memory.changed", source="memory", payload=payload)


async def _conversation(conversation_id: str, subject: str = "525083981") -> None:
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at)"
        " VALUES(?,?,?,?,?)",
        (conversation_id, "telegram", subject,
         "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )


def test_render_uses_the_operator_verbs() -> None:
    assert render("created", {"content": "never merge a PR"}) == 'saved — "never merge a PR"'
    assert render("deleted", {"content": "old fact"}) == 'removed — "old fact"'
    # A version above 1 is the "updated" case and says which version it is now.
    assert render("updated", {"content": "fixed", "version": 3}) == 'updated — "fixed" (v3)'
    # Housekeeping is not the operator's news.
    assert render("consolidated-duplicate", {"content": "x"}) == ""
    assert render("expired", {"content": "old fact"}) == ""
    assert render("created", {"content": "   "}) == ""


async def test_a_save_is_announced_on_the_asking_chat(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(_event("created", "never merge a PR myself")) is True
    finally:
        reset_turn_context(token)
    target, text, silent = env.adapter.sent[0]
    assert target == "525083981"
    assert text == '🧠 Memory saved — "never merge a PR myself"'
    assert silent is True
    # A record's own words must not be read as Markdown.
    assert env.adapter.plain_text is True


async def test_a_removal_is_announced_too(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(_event("deleted", "hungerg-free is a good default"))
    finally:
        reset_turn_context(token)
    assert env.adapter.sent[0][1] == (
        '🧠 Memory removed — "hungerg-free is a good default"'
    )


async def test_an_identical_line_is_held_back(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(_event("created", "same fact")) is True
        assert await env.notice.on_changed(_event("created", "same fact")) is False
    finally:
        reset_turn_context(token)
    assert len(env.adapter.sent) == 1


async def test_disabled_by_config(env) -> None:
    env.settings.memory.notice.enabled = False
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(_event("created", "quiet")) is False
    finally:
        reset_turn_context(token)
    assert env.adapter.sent == []


async def test_no_chat_configured_is_silent(env) -> None:
    # No turn context and no notify channel: nothing is guessed.
    assert await env.notice.on_changed(_event("created", "background write")) is False
    assert env.adapter.sent == []
    assert env.notice.stats()["skipped"] == 1


async def test_a_background_event_routes_from_its_conversation(env) -> None:
    """No turn context: the event's conversation id still names the chat."""
    await _conversation("conv-bg")

    assert await env.notice.on_changed(
        _event("created", "background fact", conversation_id="conv-bg")
    ) is True
    target, text, _ = env.adapter.sent[0]
    assert target == "525083981"
    assert text == '🧠 Memory saved — "background fact"'


async def test_an_older_event_routes_from_record_conversation_id(env) -> None:
    """Durable events written before the top-level field still route."""
    await _conversation("conv-old")

    assert await env.notice.on_changed(
        _event(
            "created", "old event", conversation_id="conv-old", top_level=False,
        )
    ) is True
    assert env.adapter.sent[0][0] == "525083981"


async def test_turn_context_still_wins_over_the_event_route(env) -> None:
    await _conversation("conv-bg", subject="111")
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(
            _event("created", "asking chat", conversation_id="conv-bg")
        ) is True
    finally:
        reset_turn_context(token)
    assert env.adapter.sent[0][0] == "525083981"


async def test_a_skip_logs_its_reason_in_the_sink(env, caplog) -> None:
    """The operator's JSON sink must carry the reason, not just a LogRecord."""
    caplog.set_level("INFO")
    assert await env.notice.on_changed(_event("created", "nowhere")) is False
    skipped = [
        record for record in caplog.records
        if "memory change notice skipped" in record.getMessage()
    ]
    assert skipped
    rendered = JsonFormatter().format(skipped[-1])
    assert '"reason": "no-destination"' in rendered
    assert "no-destination" in rendered


async def test_a_route_lookup_failure_is_named(env, monkeypatch, caplog) -> None:
    caplog.set_level("INFO")

    async def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr("leo.memory.change_notice.db.fetchone", boom)
    assert await env.notice.on_changed(
        _event("created", "unroutable", conversation_id="conv-x")
    ) is False
    rendered = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert "route-lookup-failed" in rendered
    assert '"conversation_id": "conv-x"' in rendered


async def test_a_failed_send_is_counted_not_raised(env) -> None:
    env.adapter.fail = True
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.on_changed(_event("created", "boom")) is False
    finally:
        reset_turn_context(token)
    assert env.notice.failed == 1


def test_compaction_flush_records_never_announce() -> None:
    """#429: no Memory-saved spam, ids or snippets from compaction flush."""
    assert render("created", {"content": "a fact", "source": "compaction"}) == ""
    assert render(
        "created",
        {"content": "Compacted conversation conv_abc123: secret snippet"},
    ) == ""
    assert render("updated", {"content": "x", "source": "compaction"}) == ""
    assert render("deleted", {"content": "x", "source": "compaction"}) == ""


async def test_compaction_event_is_not_sent(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        event = _event("created", "Compacted conversation conv_abc: snippet")
        event.payload["source"] = "compaction"
        assert await env.notice.on_changed(event) is False
    finally:
        reset_turn_context(token)
    assert env.adapter.sent == []
