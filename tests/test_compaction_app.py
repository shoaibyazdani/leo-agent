"""App-level compaction wiring: auto threshold, /compact command, replay view."""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse, Usage
from leo.core import LeoApp
from leo.models import compaction


class StubRouter:
    """Answers conversation turns and compaction requests with fixed text."""

    def __init__(self, summary: str = "earlier: the operator chose postgres") -> None:
        self.summary = summary
        self.requests: list[object] = []

    async def complete(self, request):
        self.requests.append(request)
        system = " ".join(
            m.content for m in request.messages if getattr(m, "role", "") == "system"
        )
        content = self.summary if "compress a conversation transcript" in system else "answer"
        return ModelResponse(
            content=content, model="stub", provider="stub", usage=Usage(estimated=True)
        )


def _settings(**compaction_kwargs) -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    for key, value in compaction_kwargs.items():
        setattr(settings.compaction, key, value)
    return settings


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_HOME", str(tmp_path / "home"))
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    instance = LeoApp(_settings())
    await instance.initialize()
    yield instance
    await instance.shutdown()


async def _history(app: LeoApp, conversation_id: str, turns: int, filler: str = "detail " * 30):
    for index in range(turns):
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at)"
            " VALUES(?,?,?,?,?)",
            (conversation_id, "user", f"question {index}: {filler}", "{}", "2026-01-01T00:00:00+00:00"),
        )
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at)"
            " VALUES(?,?,?,?,?)",
            (conversation_id, "assistant", f"answer {index}", "{}", "2026-01-01T00:00:00+00:00"),
        )


async def _conversation(app: LeoApp, conversation_id: str) -> None:
    await db.execute(
        "INSERT OR IGNORE INTO conversations(id,channel,subject,created_at,updated_at)"
        " VALUES(?,?,?,?,?)",
        (conversation_id, "cli", "t", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
    )


@pytest.mark.asyncio
async def test_compact_conversation_persists_and_replays_summary(app):
    conversation_id = "conv-app-1"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 12)
    stub = StubRouter()
    app.router = stub
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )

    data = await app.compact_conversation(conversation_id)

    assert data["ok"], data.get("reason")
    boundary = await compaction.latest(conversation_id)
    assert boundary is not None
    # Replay view starts with the durable summary, then post-boundary history.
    replay = await app._conversation_history(conversation_id)
    assert replay[0].role == "system"
    assert replay[0].name == compaction.SUMMARY_NAME
    assert "postgres" in replay[0].content


@pytest.mark.asyncio
async def test_compaction_commits_a_visible_chat_notice(app, monkeypatch):
    from types import SimpleNamespace

    from leo.contracts import TurnContext, turn_context

    sent: list[tuple] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append((channel, target, text, kwargs))
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    captured: list[dict] = []

    async def capture(event):
        captured.append(event.payload)

    app.events.subscribe("compaction.completed", capture)
    turn = TurnContext(
        principal="chat:telegram", channel="telegram", target="525083981",
        surface="telegram", source="gateway", conversation_id="conv-notice",
    )
    with turn_context(turn):
        result = SimpleNamespace(
            messages_summarized=1240, messages_kept=40,
            tokens_before=182_000, tokens_after=24_000, degraded=False,
            details={"compaction_id": 4291},
        )
        await app._announce_compaction("conv-notice", result)
        # Exactly once per compaction: a repeat call sends/queues nothing.
        await app._announce_compaction("conv-notice", result)

    assert captured[-1]["summarized"] == 1240
    assert len(sent) == 1
    channel, target, text, kwargs = sent[-1]
    assert channel == "telegram" and target == "525083981"
    assert text == (
        "🗜️ Conversation compacted. 1,240 messages summarized, last 40 kept. "
        "Context 182k → 24k tokens. Continuing seamlessly."
    )
    assert kwargs["persist_message"] is False
    assert kwargs["idempotency_key"] == "compaction:conv-notice:4291"
    rows = await db.fetchall(
        "SELECT content FROM messages WHERE conversation_id=? "
        "AND metadata LIKE '%compaction_notice%'",
        ("conv-notice",),
    )
    assert [row["content"] for row in rows] == [text]


async def test_compaction_notice_can_be_disabled(app, monkeypatch):
    from types import SimpleNamespace

    from leo.contracts import TurnContext, turn_context

    app.settings.compaction.notice = False
    sent: list = []

    async def fake_send(*args, **kwargs):
        sent.append((args, kwargs))
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    turn = TurnContext(
        principal="chat:telegram", channel="telegram", target="525083981",
        surface="telegram", source="gateway", conversation_id="conv-notice",
    )
    with turn_context(turn):
        await app._announce_compaction(
            "conv-notice", SimpleNamespace(messages_summarized=3, degraded=False)
        )
    assert sent == []


async def test_compact_preview_does_not_commit(app):
    conversation_id = "conv-app-preview"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 10)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )

    data = await app.compact_conversation(conversation_id, preview=True)

    assert data["ok"]
    assert data.get("summary")
    assert await compaction.latest(conversation_id) is None


@pytest.mark.asyncio
async def test_compact_conversation_reports_empty_history(app):
    data = await app.compact_conversation("conv-empty")
    assert data["ok"] is False
    assert "no messages" in data["reason"]


@pytest.mark.asyncio
async def test_auto_compaction_triggers_above_threshold(app):
    conversation_id = "conv-app-auto"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.0001
    )

    messages = await app._conversation_history(conversation_id)
    result = await app._maybe_auto_compact(conversation_id, messages, budget=10_000)

    assert await compaction.latest(conversation_id) is not None
    assert result and result[0].name == compaction.SUMMARY_NAME


@pytest.mark.asyncio
async def test_auto_compaction_is_skipped_when_disabled(app):
    conversation_id = "conv-app-off"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, enabled=False
    )

    messages = await app._conversation_history(conversation_id)
    result = await app._maybe_auto_compact(conversation_id, messages, budget=10_000)

    assert await compaction.latest(conversation_id) is None
    assert result == messages


@pytest.mark.asyncio
async def test_auto_compaction_failure_does_not_break_the_turn(app):
    conversation_id = "conv-app-broken"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)

    class BrokenRouter:
        async def complete(self, request):
            raise RuntimeError("provider down")

    app.router = BrokenRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.0001, on_timeout="keep_history"
    )

    messages = await app._conversation_history(conversation_id)
    result = await app._maybe_auto_compact(conversation_id, messages, budget=10_000)

    # History is preserved verbatim and the turn still has messages to send.
    assert await compaction.latest(conversation_id) is None
    assert result == messages


@pytest.mark.asyncio
async def test_auto_compaction_does_not_read_the_span_when_far_under_threshold(app, monkeypatch):
    """The per-turn path must stay cheap on a normal conversation.

    Deciding whether to compact used to require reading the whole span; doing
    that every turn would put the full history on the hot path for every
    message, so a short conversation must be answered by the aggregate alone.
    """
    conversation_id = "conv-app-cheap-gate"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 6)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(keep_recent_tokens=50)

    async def _boom(*args, **kwargs):
        raise AssertionError("the span must not be read under the threshold")

    monkeypatch.setattr(app, "_compaction_rows", _boom)
    window = await app._conversation_history(conversation_id)

    result = await app._maybe_auto_compact(conversation_id, window, budget=1_000_000)

    assert result == window
    assert await compaction.latest(conversation_id) is None


@pytest.mark.asyncio
async def test_auto_compaction_fires_when_only_stored_history_grows(app):
    """The regression: a capped window must not hide an unbounded session.

    Replay is trimmed to CONVERSATION_HISTORY_MAX_CHARS and
    CONVERSATION_HISTORY_LIMIT, so measuring the window meant a long session
    never compacted at all: its oldest turns were silently dropped by the trim
    instead of being summarized, and the operator lost everything before the
    window with no summary and no error.
    """
    conversation_id = "conv-app-stored-growth"
    await _conversation(app, conversation_id)
    # 400 short exchanges: the durable span is far past a small budget, while a
    # tight character budget keeps the window itself tiny.
    await _history(app, conversation_id, 400)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.5
    )
    app.CONVERSATION_HISTORY_MAX_CHARS = 2_000

    window = await app._conversation_history(conversation_id)
    window_tokens = sum(
        compaction.estimate_tokens(message.content) for message in window
    )
    assert window_tokens < 10_000 * 0.5, "the window alone must stay under threshold"

    result = await app._maybe_auto_compact(conversation_id, window, budget=10_000)

    assert result and result[0].name == compaction.SUMMARY_NAME, (
        "stored history crossed the threshold, so the turn must compact"
    )
    boundary = await compaction.latest(conversation_id)
    assert boundary is not None


@pytest.mark.asyncio
async def test_auto_compaction_summarizes_the_whole_span_not_the_window(app):
    """A summary of the trimmed window would drop the middle of the session.

    The summarizer must receive the durable span behind the boundary, so the
    oldest turns it is asked to replace are actually in its input.
    """
    conversation_id = "conv-app-span"
    await _conversation(app, conversation_id)
    # The marker is the OLDEST row: it is the one a window-based summary drops.
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at)"
        " VALUES(?,?,?,?,?)",
        (conversation_id, "user", "EARLIEST-MARKER remember this", "{}",
         "2026-01-01T00:00:00+00:00"),
    )
    await _history(app, conversation_id, 120, filler="detail " * 40)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.5
    )
    app.CONVERSATION_HISTORY_MAX_CHARS = 1_500

    window = await app._conversation_history(conversation_id)
    assert not any("EARLIEST-MARKER" in message.content for message in window)

    result = await app._maybe_auto_compact(conversation_id, window, budget=10_000)

    assert result and result[0].name == compaction.SUMMARY_NAME
    summarizer_input = "\n".join(
        str(message.content)
        for message in app.router.requests[-1].messages
    )
    assert "EARLIEST-MARKER" in summarizer_input


@pytest.mark.asyncio
async def test_slash_compact_command_runs_and_audits(app):
    conversation_id = "conv-app-cmd"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 12)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )

    result = await app.commands.dispatch(
        "/compact",
        app=app,
        principal="user",
        surface="cli",
        channel="cli",
        conversation_id=conversation_id,
    )

    assert result.success, result.message
    assert result.message.startswith("🗜️ Conversation compacted.")
    assert "messages summarized, last" in result.message
    assert await compaction.latest(conversation_id) is not None
    audit = await db.fetchone(
        "SELECT action FROM audit_log WHERE action='slash.compact' ORDER BY id DESC LIMIT 1"
    )
    assert audit is not None


@pytest.mark.asyncio
async def test_slash_compact_clear_drops_boundary(app):
    conversation_id = "conv-app-clear"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 12)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )
    await app.compact_conversation(conversation_id)
    assert await compaction.latest(conversation_id) is not None

    result = await app.commands.dispatch(
        "/compact --clear",
        app=app,
        principal="user",
        surface="cli",
        channel="cli",
        conversation_id=conversation_id,
    )

    assert result.success
    assert await compaction.latest(conversation_id) is None
    # The full history replays again.
    replay = await app._conversation_history(conversation_id)
    assert all(m.name != compaction.SUMMARY_NAME for m in replay)


@pytest.mark.asyncio
async def test_compact_is_listed_as_available_not_unavailable(app):
    catalog = app.commands.catalog(principal="user", surface="chat")
    entry = next(item for item in catalog if item.get("name") == "compact")
    assert entry["available"] is True
    assert "/compact" in entry["help"] or "Summarize" in entry["help"]


@pytest.mark.asyncio
async def test_auto_compaction_preserves_system_prompt_and_pending_user(app):
    from leo.contracts import ChatMessage

    conversation_id = "conv-app-system"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.0001
    )
    pending = ChatMessage(role="user", content="continue the build")
    cursor = await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at)"
        " VALUES(?,?,?,?,?)",
        (conversation_id, "user", pending.content, "{}", "2026-01-01T00:00:01+00:00"),
    )
    history = await app._conversation_history(conversation_id)
    system = ChatMessage(role="system", content="system rules")

    result = await app._maybe_auto_compact(
        conversation_id,
        [*history, system, pending],
        budget=10_000,
        pending_user=pending,
        pending_user_id=int(cursor.lastrowid),
    )

    assert result[0].name == compaction.SUMMARY_NAME
    assert sum(1 for m in result if m.role == "system" and m.content == "system rules") == 1
    assert sum(1 for m in result if m.role == "user" and m.content == pending.content) == 1


@pytest.mark.asyncio
async def test_auto_compaction_after_a_prior_summary_keeps_ids_aligned(app):
    conversation_id = "conv-app-realigned"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.0001
    )

    first = await app._maybe_auto_compact(
        conversation_id, await app._conversation_history(conversation_id), budget=10_000
    )
    assert first and first[0].name == compaction.SUMMARY_NAME
    first_boundary = await compaction.latest(conversation_id)

    await _history(app, conversation_id, 10)
    # The replay starts with a synthetic summary row that has no durable id;
    # the engine must align rows and ids before choosing a new boundary.
    replay = await app._conversation_history(conversation_id)
    second = await app._maybe_auto_compact(conversation_id, replay, budget=10_000)

    assert second and second[0].name == compaction.SUMMARY_NAME
    second_boundary = await compaction.latest(conversation_id)
    assert second_boundary is not None and first_boundary is not None
    assert second_boundary.upto_message_id > first_boundary.upto_message_id
    row = await db.fetchone(
        "SELECT id FROM messages WHERE id=?", (second_boundary.upto_message_id,)
    )
    assert row is not None, "the stored boundary must name a real summarized row"


@pytest.mark.asyncio
async def test_compaction_notice_queues_for_non_gateway_surfaces(app):
    """Web/desktop/TUI turns get the same single notice via the queue (#429)."""
    from types import SimpleNamespace

    from leo.contracts import TurnContext, turn_context

    for surface, channel, source in (
        ("web", "dashboard", "api"),
        ("tui", "cli", "chat"),
    ):
        conversation_id = f"conv-notice-{surface}"
        turn = TurnContext(
            principal="chat", channel=channel, surface=surface, source=source,
            conversation_id=conversation_id,
        )
        result = SimpleNamespace(
            messages_summarized=10, messages_kept=3,
            tokens_before=20_000, tokens_after=4_000, degraded=False,
            details={"compaction_id": 5000 + len(surface)},
        )
        with turn_context(turn):
            await app._announce_compaction(conversation_id, result)
            await app._announce_compaction(conversation_id, result)
        notices = app._drain_compaction_notices(conversation_id)
        assert notices == [
            "🗜️ Conversation compacted. 10 messages summarized, last 3 kept. "
            "Context 20k → 4k tokens. Continuing seamlessly."
        ]
        # Drained: following messages get no repeat.
        assert app._drain_compaction_notices(conversation_id) == []


# ---------------------------------------------------------------------------
# Progress notice while compaction runs (#429 follow-up)
# ---------------------------------------------------------------------------

PROGRESS_TEXT = "🗜️ Compacting conversation…"


def test_compaction_progress_text_is_exact_everywhere():
    from leo.update.progress import STAGES, is_compact, label

    assert compaction.COMPACTION_PROGRESS_NOTICE == PROGRESS_TEXT
    assert STAGES["compacting"] == PROGRESS_TEXT
    # Exact text: no elapsed suffix on any surface.
    assert label("compacting", 42) == PROGRESS_TEXT
    assert label("compaction_failed", 42) == compaction.COMPACTION_FAILED_NOTICE
    assert is_compact("/compact")
    assert is_compact("/compact focus on dates")
    assert is_compact("/compress@leo --preview")
    assert not is_compact("/compact --clear")
    assert not is_compact("/compaction")
    assert not is_compact("compact please")


def test_every_surface_renders_compaction_progress():
    """Surface wiring pins: each renderer handles the progress event."""
    from pathlib import Path

    from leo.gateway.tui_protocol import ENGINE_EVENT_OPS

    assert ENGINE_EVENT_OPS["compaction.progress"] == "compaction.progress"
    root = Path(__file__).resolve().parents[1]
    surfaces = {
        "web": "leo/interfaces/static/ui/conversation/chat.js",
        "desktop": "leo/interfaces/desktop/src/views/chat.tsx",
        "dashboard": "leo/interfaces/dashboard_compat.py",
        "tui": "leo/interfaces/tui.py",
        "tui_interactive": "leo/interfaces/tui_interactive.py",
        "ink_tui": "ui-tui/src/app.tsx",
    }
    for surface, relative in surfaces.items():
        text = (root / relative).read_text(encoding="utf-8")
        assert "compaction.progress" in text, surface


async def test_manual_compact_stream_shows_progress_before_completion(app):
    """Web/desktop/TUI stream: exact progress, then one completion notice."""
    conversation_id = "conv-progress-manual-stream"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 12)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )

    events = [
        event
        async for event in app.ask_stream(
            "/compact", channel="web", subject="owner",
            conversation_id=conversation_id,
        )
    ]
    progress = [e for e in events if e["type"] == "command.progress"]
    assert [e["message"] for e in progress] == [PROGRESS_TEXT]
    types = [e["type"] for e in events]
    assert types.index("command.progress") < types.index("command.result")
    result = next(e for e in events if e["type"] == "command.result")
    assert result["content"].startswith("🗜️ Conversation compacted.")
    assert "messages summarized" in result["content"]
    assert all("Working on your command" not in str(e) for e in events)


async def test_manual_compact_gateway_card_shows_progress_not_generic(app):
    """Telegram/WhatsApp slash path: one exact progress stage, no generic."""
    from leo.update.progress import ChannelCard, follow

    conversation_id = "conv-progress-manual-gateway"
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 12)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False
    )

    sent: list[str] = []
    edited: list[str] = []

    class Adapter:
        supports_threaded_text = False

        async def send(self, target, text, **kwargs):
            sent.append(text)
            return {"success": True, "message_id": "7"}

        async def edit_message_text(self, target, message_id, text, *args):
            edited.append(text)
            return True

    card = ChannelCard(Adapter(), "chat-1")
    async with follow("/compact", card.publish, channel="telegram"):
        data = await app.compact_conversation(conversation_id)

    assert data["ok"], data.get("reason")
    assert sent == [PROGRESS_TEXT]
    assert all("Working on your command" not in text for text in sent + edited)


async def test_compact_progress_stage_does_not_heartbeat_repeat(monkeypatch):
    """WhatsApp has no edits: the exact line must not repeat every tick."""
    import asyncio

    from leo.update import progress

    monkeypatch.setattr(progress, "HEARTBEAT", 0.01)
    seen: list[str] = []

    async def send(name, elapsed):
        seen.append(name)

    async with progress.follow("/compact", send, channel="whatsapp"):
        await asyncio.sleep(0.05)
    assert seen == ["compacting"]


def _gateway_turn(conversation_id, channel="telegram"):
    from leo.contracts import TurnContext

    return TurnContext(
        principal=f"chat:{channel}", channel=channel, target="525083981",
        surface=channel, source="gateway", conversation_id=conversation_id,
    )


async def _auto_compact_setup(app, conversation_id, **config_kwargs):
    await _conversation(app, conversation_id)
    await _history(app, conversation_id, 20)
    app.router = StubRouter()
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=50, memory_flush=False, threshold=0.0001,
        **config_kwargs,
    )
    return await app._conversation_history(conversation_id)


async def test_auto_compaction_gateway_progress_then_single_completion(
    app, monkeypatch
):
    """Telegram/WhatsApp auto path: progress message, then one completion."""
    from leo.contracts import turn_context

    conversation_id = "conv-progress-auto-gateway"
    messages = await _auto_compact_setup(app, conversation_id)
    sent: list[tuple] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append((channel, target, text, kwargs))
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    app.gateway.adapters["telegram"] = object()
    with turn_context(_gateway_turn(conversation_id)):
        result = await app._maybe_auto_compact(
            conversation_id, messages, budget=10_000
        )

    assert result and result[0].name == compaction.SUMMARY_NAME
    assert [text for _c, _t, text, _k in sent][0] == PROGRESS_TEXT
    completions = [s for s in sent if s[2].startswith("🗜️ Conversation compacted.")]
    assert len(sent) == 2
    assert len(completions) == 1
    assert "messages summarized" in completions[0][2]
    assert all(kwargs["persist_message"] is False for *_x, kwargs in sent)
    assert all("Working on your command" not in s[2] for s in sent)


async def test_auto_compaction_stream_progress_is_live(app):
    """Web/desktop/TUI stream: progress arrives while summarizer still runs."""
    import asyncio

    conversation_id = "conv-progress-auto-stream"
    await _auto_compact_setup(app, conversation_id)
    release = asyncio.Event()

    class BlockingRouter(StubRouter):
        async def complete(self, request):
            system = " ".join(
                m.content for m in request.messages
                if getattr(m, "role", "") == "system"
            )
            if "compress a conversation transcript" in system:
                await release.wait()
            return await super().complete(request)

        async def stream(self, request):
            response = await self.complete(request)
            self.last_stream_provider = "stub"
            self.last_stream_content = response.content
            self.last_stream_tool_calls = []
            self.last_stream_usage = Usage(estimated=True)
            yield response.content

    app.router = BlockingRouter()
    events: list[dict] = []

    async def collect():
        async for event in app.ask_stream(
            "hello again", channel="web", subject="owner",
            conversation_id=conversation_id,
        ):
            events.append(event)

    task = asyncio.create_task(collect())
    try:
        for _ in range(200):
            if any(e["type"] == "compaction.progress" for e in events):
                break
            await asyncio.sleep(0.01)
        progress = [e for e in events if e["type"] == "compaction.progress"]
        assert [e["message"] for e in progress] == [PROGRESS_TEXT]
        # Still running: no completion notice may exist yet.
        assert not any(e["type"] == "compaction.notice" for e in events)
    finally:
        release.set()
    await asyncio.wait_for(task, timeout=30)

    types = [e["type"] for e in events]
    assert types.index("compaction.progress") < types.index("compaction.notice"), events
    assert "message.finished" in types, [e for e in events if e["type"] == "error"]
    assert types.index("compaction.notice") < types.index("message.finished")
    notices = [e for e in events if e["type"] == "compaction.notice"]
    assert len(notices) == 1
    assert "messages summarized" in notices[0]["message"]
    assert all("Working on your command" not in str(e) for e in events)


async def test_auto_compaction_failure_resolves_progress(app, monkeypatch):
    """A shown progress notice is resolved, with no completion notice."""
    from leo.contracts import turn_context

    conversation_id = "conv-progress-auto-fail"
    messages = await _auto_compact_setup(
        app, conversation_id, on_timeout="keep_history", corrective_attempts=0
    )

    class FailingRouter(StubRouter):
        async def complete(self, request):
            raise RuntimeError("provider down")

    app.router = FailingRouter()
    sent: list[str] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append(text)
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    app.gateway.adapters["telegram"] = object()
    with turn_context(_gateway_turn(conversation_id)):
        result = await app._maybe_auto_compact(
            conversation_id, messages, budget=10_000
        )

    assert result is messages
    assert await compaction.latest(conversation_id) is None
    assert sent == [PROGRESS_TEXT, compaction.COMPACTION_FAILED_NOTICE]


async def test_auto_compaction_decline_before_start_shows_no_progress(
    app, monkeypatch
):
    """Cheap declines never claim compaction is running."""
    from leo.contracts import turn_context

    conversation_id = "conv-progress-auto-decline"
    messages = await _auto_compact_setup(app, conversation_id)
    app.compaction.config = compaction.CompactionConfig(
        keep_recent_tokens=100_000, memory_flush=False, threshold=0.0001
    )
    sent: list[str] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append(text)
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    app.gateway.adapters["telegram"] = object()
    with turn_context(_gateway_turn(conversation_id)):
        result = await app._maybe_auto_compact(
            conversation_id, messages, budget=10_000
        )

    assert result is messages
    assert sent == []
    assert await compaction.latest(conversation_id) is None


async def test_compaction_progress_respects_notice_opt_out(app, monkeypatch):
    from leo.contracts import turn_context

    conversation_id = "conv-progress-opt-out"
    messages = await _auto_compact_setup(app, conversation_id)
    app.settings.compaction.notice = False
    sent: list[str] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append(text)
        return {"success": True}

    monkeypatch.setattr(app.gateway, "send", fake_send)
    app.gateway.adapters["telegram"] = object()
    with turn_context(_gateway_turn(conversation_id)):
        result = await app._maybe_auto_compact(
            conversation_id, messages, budget=10_000
        )

    assert result and result[0].name == compaction.SUMMARY_NAME
    assert sent == []
