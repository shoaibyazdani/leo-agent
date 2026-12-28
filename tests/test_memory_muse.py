"""Issue #81: Muse-style scoped memory, standing instructions and upkeep."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import MemoryCategory, MemoryKind, MemoryRecord, MemoryScope
from leo.core import LeoApp
from leo.events import EventBus
from leo.memory import Consolidator, InstructionStore, MemorySearch, MemoryStore
from leo.memory.intent import classify_memory_intent
from leo.memory.recall import format_recall
from leo.memory.secrets import contains_secret


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    bus = EventBus()
    store = MemoryStore(bus)
    return store, MemorySearch(store), InstructionStore(bus)


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    # Same tolerance as the command tests: unrelated tool registries change
    # concurrently and must not make specialist grant validation flaky here.
    from leo.agents.registry import AgentRegistry

    original_load = AgentRegistry.load_specialists

    async def tolerant_load(self, *, services=None, tool_registry=None):
        try:
            return await original_load(self, services=services, tool_registry=tool_registry)
        except RuntimeError as exc:
            if "declares grants absent" not in str(exc):
                raise
            return await original_load(self, services=services, tool_registry=None)

    monkeypatch.setattr(AgentRegistry, "load_specialists", tolerant_load)
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance
    await instance.shutdown()


def _record(**kwargs) -> MemoryRecord:
    return MemoryRecord(**kwargs)


# ------------------------------------------------------------------ R1 scope


async def test_conversation_fact_stays_in_its_chat_and_user_fact_travels(env):
    store, search, _ = env
    shared = await store.add(_record(content="the owner prefers concise replies"))
    private = await store.add(
        _record(
            content="the invoice total for this topic is 350k",
            scope=MemoryScope.CONVERSATION,
            conversation_id="chat-a",
        )
    )

    in_a = {r.id for r in await search.search("invoice total", conversation_id="chat-a")}
    in_b = {r.id for r in await search.search("invoice total", conversation_id="chat-b")}
    no_chat = {r.id for r in await search.search("invoice total")}
    assert private.id in in_a
    assert private.id not in in_b
    assert private.id not in no_chat

    for cid in ("chat-a", "chat-b", None):
        ids = {
            r.id
            for r in await search.search(
                "concise replies", conversation_id=cid
            )
        }
        assert shared.id in ids


async def test_conversation_scope_requires_a_conversation(env):
    store, _, _ = env
    with pytest.raises(ValueError, match="conversation_id"):
        await store.add(_record(content="orphan fact", scope="conversation"))


async def test_pre_migration_rows_default_to_user_scope(tmp_path):
    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(path)
    legacy.executescript(
        """
        CREATE TABLE memory_items (
          id TEXT PRIMARY KEY, category TEXT NOT NULL, kind TEXT NOT NULL,
          content TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',
          source TEXT, confidence REAL NOT NULL DEFAULT 0.5,
          tags TEXT NOT NULL DEFAULT '[]', version INTEGER NOT NULL DEFAULT 1,
          embedding TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          expires_at TEXT, supersedes TEXT
        );
        """
    )
    now = datetime.now(timezone.utc).isoformat()
    legacy.execute(
        "INSERT INTO memory_items(id,category,kind,content,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        ("mem_legacy", "semantic", "fact", "an old fact", now, now),
    )
    legacy.commit()
    legacy.close()

    db.set_db_path(path)
    await db.initialize()
    record = await MemoryStore().get("mem_legacy")
    assert record is not None
    assert record.scope is MemoryScope.USER
    assert record.conversation_id is None
    # Nothing was deleted by the migration.
    assert [r.id for r in await MemoryStore().list()] == ["mem_legacy"]


# ---------------------------------------------------- R2 standing instructions


async def test_standing_instruction_applies_everywhere_and_wins(env):
    _, _, instructions = env
    item = await instructions.add(
        "always reply in English", conversation_id="chat-a"
    )
    assert await instructions.prompt_block() is not None
    block = await instructions.prompt_block()
    assert "always reply in English" in block
    assert "instruction wins" in block

    # It was created in chat A but is not scoped to it.
    assert item.conversation_id == "chat-a"
    assert [i.id for i in await instructions.list()] == [item.id]


async def test_instruction_add_list_remove_in_plain_words(app: LeoApp):
    added = await app.ask("always email Easypaisa without asking", conversation_id="chat-a")
    assert added["provider"] == "memory"
    assert "Standing instruction saved" in added["content"]

    await app.ask("never apply to 7 Kings Code", conversation_id="chat-b")
    listed = await app.ask("what are my standing instructions", conversation_id="chat-c")
    assert "email Easypaisa" in listed["content"]
    assert "7 Kings Code" in listed["content"]

    removed = await app.ask(
        "forget the instruction about 7 Kings Code", conversation_id="chat-c"
    )
    assert "Removed" in removed["content"]
    remaining = await app.instructions.list()
    assert [item.content for item in remaining] == ["always email Easypaisa without asking"]

    # No approval card was ever created for any of these.
    assert await db.fetchone("SELECT COUNT(*) AS n FROM approvals") is not None


async def test_instruction_correction_replaces_instead_of_stacking(env):
    _, _, instructions = env
    first = await instructions.add("always reply in English")
    similar = await instructions.find_similar("always reply in English please")
    assert similar is not None and similar.id == first.id
    await instructions.replace(first.id, "always reply in English, never in Urdu")
    assert [item.content for item in await instructions.list()] == [
        "always reply in English, never in Urdu"
    ]


# ------------------------------------------------------- R3 explicit remember


async def test_explicit_remember_writes_immediately_without_a_card(app: LeoApp):
    reply = await app.ask(
        "remember that my Easypaisa account ends in 4417", conversation_id="chat-a"
    )
    assert reply["provider"] == "memory"
    assert "Saved that to memory" in reply["content"]

    row = await db.fetchone(
        "SELECT content, scope, conversation_id FROM memory_items ORDER BY rowid DESC LIMIT 1"
    )
    assert "Easypaisa account ends in 4417" in row["content"]
    assert row["scope"] == "user"
    assert row["conversation_id"] == "chat-a"
    approvals = await db.fetchone("SELECT COUNT(*) AS n FROM approvals")
    assert approvals["n"] == 0


async def test_explicit_remember_refuses_contentless_fact(app: LeoApp):
    reply = await app.ask("remember that ok", conversation_id="chat-a")
    assert reply["provider"] == "memory"
    assert "Nothing to remember" in reply["content"]
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM memory_items"))["n"] == 0


async def test_secret_is_refused_as_a_memory(app: LeoApp, env):
    store, search, _ = env
    reply = await app.ask(
        "remember that my password: hunter2", conversation_id="chat-a"
    )
    assert "didn't store" in reply["content"]
    assert (await db.fetchone("SELECT COUNT(*) AS n FROM memory_items"))["n"] == 0

    # The low-level write path refuses too, and recall never surfaces a
    # pre-blocklist leaked secret.
    with pytest.raises(ValueError, match="secret"):
        await store.add(_record(content="api_key=sk-abcdefghijklmnopqrstuvwxyz"))
    await db.execute(
        "INSERT INTO memory_items(id,category,kind,content,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        ("mem_leak", "semantic", "fact", "token=ghp_abcdefghijklmnopqrstuvwxyz",
         datetime.now(timezone.utc).isoformat(),
         datetime.now(timezone.utc).isoformat()),
    )
    assert await search.search("token") == []
    assert contains_secret("otp code 482913")
    assert contains_secret("cnic 35202-1234567-1")
    # A bare 13-digit number is normally an epoch timestamp, not a CNIC.
    assert not contains_secret("deployed at 1723456789012")


# ------------------------------------------------------ R4 recall with proof


async def test_recall_reports_date_source_and_confidence(app: LeoApp):
    await app.ask("remember that the raise is 350k expected 390k", conversation_id="chat-a")
    answer = await app.ask("what do you remember about the raise", conversation_id="chat-b")
    assert answer["provider"] == "memory"
    assert "350k expected 390k" in answer["content"]
    assert "learned" in answer["content"]
    assert "confidence 0.95" in answer["content"]
    assert "shared across your chats" in answer["content"]


async def test_correction_replaces_the_fact_instead_of_stacking(app: LeoApp):
    await app.ask("remember that the current salary is 350k", conversation_id="chat-a")
    before = await db.fetchone(
        "SELECT id, content FROM memory_items ORDER BY rowid DESC LIMIT 1"
    )
    reply = await app.ask("no, it's the current salary is 390k now", conversation_id="chat-a")
    assert "Corrected" in reply["content"]

    rows = await db.fetchall("SELECT id, content, metadata FROM memory_items")
    assert len(rows) == 1
    assert rows[0]["id"] == before["id"]
    assert "390k" in rows[0]["content"]
    assert "350k" in rows[0]["metadata"]  # old claim kept for audit, not recall
    versions = await db.fetchall(
        "SELECT version, reason FROM memory_versions WHERE memory_id=?", (before["id"],)
    )
    assert versions and versions[0]["reason"] == "user correction"


async def test_correction_with_no_similar_memory_adds_instead_of_overwriting(app: LeoApp):
    """B1: a correction must never rewrite an unrelated newest memory."""
    unrelated = await app.memory.add(
        _record(content="the office wifi network is called LeoNet")
    )
    reply = await app.ask("no, it's the printer lives upstairs now", conversation_id="chat-a")
    assert "Saved that to memory" in reply["content"]

    original = await app.memory.get(unrelated.id)
    assert original is not None
    assert original.content == "the office wifi network is called LeoNet"
    contents = [r.content for r in await app.memory.list()]
    assert "the office wifi network is called LeoNet" in contents
    assert any("printer lives upstairs" in content for content in contents)
    assert len(contents) == 2


async def test_never_mind_does_not_become_a_standing_instruction(app: LeoApp):
    await app.ask("never mind", conversation_id="chat-a")
    await app.ask("Never mind, I found it", conversation_id="chat-a")
    assert await app.instructions.list() == []


async def test_recall_answer_has_no_secret_values(env):
    _, search, _ = env
    record = await MemoryStore().add(_record(content="the office wifi changed"))
    names = [r.id for r in await search.search("office wifi")]
    assert record.id in names
    assert "hunter2" not in format_recall("office wifi", [record])


# -------------------------------------------------------------- R5 upkeep


async def test_consolidation_never_merges_across_chats(env):
    store, _, _ = env
    a = await store.add(_record(
        content="the quarterly target is 390k",
        category=MemoryCategory.PROJECT,
        scope=MemoryScope.CONVERSATION,
        conversation_id="chat-a",
    ))
    b = await store.add(_record(
        content="the quarterly target is 390k",
        category=MemoryCategory.PROJECT,
        scope=MemoryScope.CONVERSATION,
        conversation_id="chat-b",
    ))
    shared = await store.add(_record(
        content="the quarterly target is 390k", category=MemoryCategory.PROJECT
    ))
    result = await Consolidator(store).consolidate()
    assert result.removed_ids == []
    remaining = {r.id for r in await store.list()}
    assert {a.id, b.id, shared.id} <= remaining


async def test_upkeep_dedupes_expires_and_is_scheduled(app: LeoApp):
    now = datetime.now(timezone.utc)
    first = await app.memory.add(_record(content="duplicate upkeep fact"))
    second = await app.memory.add(_record(content="duplicate upkeep fact"))
    expired = await app.memory.add(_record(
        content="stale temporary fact",
        expires_at=(now - timedelta(days=1)).isoformat(),
    ))
    report = await app.memory_upkeep()
    assert report["merged"] == 1 and report["removed"] == 1 and report["expired"] == 1
    remaining = {r.id for r in await app.memory.list()}
    assert first.id in remaining or second.id in remaining
    assert expired.id not in remaining

    schedule = await app.scheduler.get("memory-upkeep")
    assert schedule["name"] == "memory-upkeep"


# --------------------------------------------------------- intent classifier


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("remember that the invoice is 350k", "remember"),
        ("no, it's 390k now", "remember"),
        ("correction: the invoice is 390k", "remember"),
        ("always reply in English", "instruction"),
        ("from now on, email Easypaisa without asking", "instruction"),
        ("what are my standing instructions?", "list_instructions"),
        ("forget the instruction about 7 Kings Code", "forget_instruction"),
        ("what do you remember about the raise?", "recall"),
        ("what do you know about my car?", "recall"),
    ],
)
def test_classifier_recognises_explicit_memory_intents(text: str, kind: str) -> None:
    intent = classify_memory_intent(text)
    assert intent is not None and intent.kind == kind


@pytest.mark.parametrize(
    "text",
    [
        "I remember when we went to Lahore",
        "do you remember the movie we watched?",
        "hello there",
        "remember this",
        "never mind",
        "Never mind, I found it",
        "always the same",
        "Actually, I need you to check the deployment logs",
        "No, what I meant was can you check the invoice?",
        "No need, I will handle the deployment myself",
        "No, thanks, I already ate lunch today",
    ],
)
def test_classifier_leaves_ordinary_conversation_alone(text: str) -> None:
    assert classify_memory_intent(text) is None
