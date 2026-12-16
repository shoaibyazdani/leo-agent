"""Focused tests for the /memory recall provenance wiring.

Synthetic fixtures only, on the isolated per-test SQLite database: no
production database, private trace, live model or paid benchmark is touched.
The real command registry and composition root are driven end to end, and the
real ``MemoryStore``/``MemorySearch``/``ProvenanceResolver`` do the work.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import pytest

from leo import db
from leo.commands import create_registry
from leo.commands.registry import CommandStatus
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import MemoryCategory, MemoryKind, MemoryRecord, MemoryScope
from leo.core import LeoApp
from leo.memory.provenance import (
    STATUS_AVAILABLE,
    STATUS_MISSING,
    STATUS_UNAVAILABLE,
)

APOLLO = "conv-apollo"
ZEPHYR = "conv-zephyr"


@pytest.fixture
def registry():
    return create_registry()


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    # Same tolerant specialist loading as the other command tests: this test
    # exercises the command layer, not agent-spec grant validation.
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
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance
    await instance.shutdown()


async def call(registry, app, text: str, **overrides):
    options = dict(
        app=app, principal="local", surface="cli", channel="cli",
        conversation_id=APOLLO,
    )
    options.update(overrides)
    return await registry.dispatch(text, **options)


def fact(**overrides) -> MemoryRecord:
    values = dict(
        content="Nebula deploy key rotates monthly",
        category=MemoryCategory.PROJECT,
        kind=MemoryKind.FACT,
        scope=MemoryScope.CONVERSATION,
        conversation_id=APOLLO,
        person="alice",
        source="synthetic:project-fact",
        confidence=0.8,
    )
    values.update(overrides)
    return MemoryRecord(**values)


def _ids(result) -> set[str]:
    return {item["id"] for item in result.data["results"]}


def _assert_payload_clean(result, *private: str) -> None:
    """The command payload must not repeat what the answer refused to show."""
    payload = json.dumps(result.data, default=str)
    for item in private:
        assert item not in payload, item


async def _return_stale(monkeypatch, app, records) -> None:
    """Make recall see records the store has since hidden or dropped."""

    async def stale_search(*args, **kwargs):
        return list(records)

    monkeypatch.setattr(app.search, "search", stale_search)


# --------------------------------------------------------------- default shape
async def test_default_recall_output_and_payload_are_unchanged(registry, app):
    await app.memory.add(fact())

    result = await call(registry, app, "/memory recall Nebula deploy key")

    assert result.status is CommandStatus.OK
    assert result.message.startswith("Here is what I remember about Nebula deploy key:")
    assert "source synthetic:project-fact" not in result.message
    assert set(result.data) == {"query", "results", "answer"}
    assert result.data["answer"] == result.message


# ------------------------------------------------------------------- opt-in
async def test_provenance_opt_in_names_source_scope_timestamp_and_correction(registry, app):
    record = await app.memory.add(fact())
    corrected = await app.memory.correct(
        record.id, "Nebula deploy key rotates every two weeks"
    )

    result = await call(
        registry, app, "/memory recall Nebula deploy key --provenance"
    )

    assert result.status is CommandStatus.OK
    # The switch is not part of the topic.
    assert result.data["query"] == "Nebula deploy key"
    assert "source synthetic:project-fact" in result.message
    assert f"scope conversation from chat {APOLLO[:8]}" in result.message
    assert "corrected v2" in result.message

    [detail] = result.data["provenance"]
    assert detail["memory_id"] == record.id
    assert detail["status"] == STATUS_AVAILABLE
    assert detail["source"] == "synthetic:project-fact"
    assert detail["scope"] == MemoryScope.CONVERSATION.value
    assert detail["conversation_id"] == APOLLO
    assert detail["created_at"] and detail["updated_at"]
    assert detail["version"] == corrected.version == 2
    assert detail["correction"]["version"] == 2
    assert detail["correction"]["reason"] == "user correction"


# ----------------------------------------------------------------- stale cache
async def test_corrected_memory_is_never_served_from_a_stale_provenance_cache(registry, app):
    record = await app.memory.add(fact())

    first = await call(registry, app, "/memory recall Nebula deploy key --provenance")
    resolver = app._memory_provenance
    assert resolver.stats()["cached"] == 1
    assert first.data["provenance"][0]["version"] == 1
    assert "corrected" not in first.message

    await app.memory.correct(record.id, "Nebula deploy key rotates every two weeks")
    # The change event dropped the cached v1 attribution before it could be
    # served again.
    assert resolver.stats()["cached"] == 0
    assert resolver.stats()["invalidations"] >= 1

    second = await call(registry, app, "/memory recall Nebula deploy key --provenance")
    # The row was re-read and re-authorized; the v1 entry was not served.
    assert second.data["provenance"][0]["version"] == 2
    assert "corrected v2" in second.message
    assert resolver.stats()["cached"] == 1


async def test_corrected_record_is_rendered_from_the_re_read_row(
    registry, app, monkeypatch
):
    record = await app.memory.add(fact())
    stale = record.model_copy(deep=True)
    await app.memory.correct(record.id, "Nebula deploy key rotates every two weeks")
    # A stale result list: search saw v1, provenance re-reads v2.
    await _return_stale(monkeypatch, app, [stale])

    result = await call(registry, app, "/memory recall Nebula deploy key --provenance")

    # Fresh attribution must never be attached to the old content.
    assert "rotates every two weeks" in result.message
    assert "rotates monthly" not in result.message
    assert "corrected v2" in result.message
    [payload_record] = result.data["results"]
    assert payload_record["version"] == 2
    assert "every two weeks" in payload_record["content"]


# ------------------------------------------------------------- missing source
async def test_deleted_source_is_missing_and_carries_no_private_metadata(
    registry, app, monkeypatch
):
    record = await app.memory.add(fact())
    assert await app.memory.delete(record.id) is True
    await _return_stale(monkeypatch, app, [record])

    result = await call(registry, app, "/memory recall Nebula deploy key --provenance")

    assert result.status is CommandStatus.OK
    assert "no longer available" in result.message
    # The topic is the caller's own query; the remembered content is not
    # repeated, and neither is any private attribution.
    assert "rotates monthly" not in result.message
    for private in ("synthetic:project-fact", APOLLO):
        assert private not in result.message, private
    [detail] = result.data["provenance"]
    assert detail["status"] == STATUS_MISSING
    for field in (
        "source", "scope", "conversation_id", "person",
        "created_at", "updated_at", "version", "correction",
    ):
        assert detail[field] is None, field
    assert result.data["results"] == []
    _assert_payload_clean(
        result, "rotates monthly", "synthetic:project-fact", APOLLO
    )


# ------------------------------------------------------------- expired source
async def test_expired_source_is_missing_and_carries_no_private_metadata(
    registry, app, monkeypatch
):
    expired = await app.memory.add(
        fact(
            expires_at=(
                datetime.now(timezone.utc) - timedelta(days=1)
            ).isoformat(),
        )
    )
    # Recall excludes expired rows; a stale result list must not resurrect one.
    await _return_stale(monkeypatch, app, [expired])

    result = await call(registry, app, "/memory recall Nebula deploy key --provenance")

    assert "no longer available" in result.message
    assert "rotates monthly" not in result.message
    assert "synthetic:project-fact" not in result.message
    [detail] = result.data["provenance"]
    assert detail["status"] == STATUS_MISSING
    assert detail["source"] is None and detail["scope"] is None
    assert result.data["results"] == []
    _assert_payload_clean(
        result, "rotates monthly", "synthetic:project-fact", APOLLO
    )


# --------------------------------------------------------- unavailable source
async def test_secret_bearing_source_is_unavailable_without_metadata(
    registry, app, monkeypatch
):
    now = datetime.now(timezone.utc).isoformat()
    # A pre-blocklist row: written before the secret guard existed, so it is
    # still in the table even though recall must never surface it.
    await db.execute(
        "INSERT INTO memory_items(id,category,kind,content,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        ("mem_pre_blocklist", "semantic", "fact",
         "token=ghp_abcdefghijklmnopqrstuvwxyz", now, now),
    )
    record = await app.memory.get("mem_pre_blocklist")
    assert record is not None
    await _return_stale(monkeypatch, app, [record])

    result = await call(registry, app, "/memory recall token --provenance")

    assert "not available here" in result.message
    assert "ghp_" not in result.message
    [detail] = result.data["provenance"]
    assert detail["status"] == STATUS_UNAVAILABLE
    for field in (
        "source", "scope", "conversation_id", "person",
        "created_at", "updated_at", "version", "correction",
    ):
        assert detail[field] is None, field
    assert result.data["results"] == []
    _assert_payload_clean(result, "ghp_abcdefghijklmnopqrstuvwxyz")


# ------------------------------------------------------------ authorization
async def test_authorization_boundary_matches_scoped_recall(registry, app):
    apollo = await app.memory.add(fact())
    shared = await app.memory.add(
        fact(
            content="Alice prefers concise status updates",
            category=MemoryCategory.PERSONAL,
            scope=MemoryScope.USER,
            conversation_id=None,
            source="synthetic:alice-pref",
            confidence=0.9,
        )
    )

    own = await call(registry, app, "/memory recall deploy status --provenance")
    assert apollo.id in _ids(own) and shared.id in _ids(own)
    assert all(item["status"] == STATUS_AVAILABLE for item in own.data["provenance"])

    other = await call(
        registry, app, "/memory recall deploy status --provenance",
        conversation_id=ZEPHYR,
    )
    # Conversation-scope memory never crosses chats; user scope is shared.
    assert apollo.id not in _ids(other)
    assert shared.id in _ids(other)

    no_context = await call(
        registry, app, "/memory recall deploy status --provenance",
        conversation_id=None,
    )
    assert apollo.id not in _ids(no_context)
    assert shared.id in _ids(no_context)


async def test_stale_result_from_another_chat_is_not_attributed(
    registry, app, monkeypatch
):
    record = await app.memory.add(fact())
    await _return_stale(monkeypatch, app, [record])

    result = await call(
        registry, app, "/memory recall Nebula deploy key --provenance",
        conversation_id=ZEPHYR,
    )

    assert "not available here" in result.message
    for private in ("rotates monthly", "synthetic:project-fact", APOLLO):
        assert private not in result.message, private
    [detail] = result.data["provenance"]
    assert detail["status"] == STATUS_UNAVAILABLE
    assert detail["source"] is None and detail["conversation_id"] is None
    assert result.data["results"] == []
    _assert_payload_clean(
        result, "rotates monthly", "synthetic:project-fact", APOLLO
    )


# ------------------------------------------------------- scoped recall matrix
async def test_existing_scoped_recall_matrix_still_holds_with_provenance(registry, app):
    apollo = await app.memory.add(fact())
    zephyr = await app.memory.add(
        fact(
            content="Quasar deploy key rotates weekly",
            conversation_id=ZEPHYR,
            person="bob",
            source="synthetic:zephyr-fact",
            confidence=0.7,
        )
    )
    shared = await app.memory.add(
        fact(
            content="Deploy key owner is Alice",
            scope=MemoryScope.USER,
            conversation_id=None,
            source="synthetic:shared-fact",
        )
    )

    in_apollo = await call(registry, app, "/memory recall deploy key --provenance")
    assert {apollo.id, shared.id} <= _ids(in_apollo)
    assert zephyr.id not in _ids(in_apollo)

    in_zephyr = await call(
        registry, app, "/memory recall deploy key --provenance",
        conversation_id=ZEPHYR,
    )
    assert {zephyr.id, shared.id} <= _ids(in_zephyr)
    assert apollo.id not in _ids(in_zephyr)

    no_context = await call(
        registry, app, "/memory recall deploy key --provenance",
        conversation_id=None,
    )
    assert shared.id in _ids(no_context)
    assert {apollo.id, zephyr.id}.isdisjoint(_ids(no_context))


# ------------------------------------------------------------------ logging
async def test_recall_provenance_logs_never_carry_memory_content(
    registry, app, caplog
):
    await app.memory.add(fact())

    with caplog.at_level(logging.DEBUG, logger="leo"):
        await call(registry, app, "/memory recall Nebula deploy key --provenance")

    rendered = "\n".join(
        [row.getMessage() for row in caplog.records]
        + [repr(row.__dict__) for row in caplog.records]
    )
    for private in ("Nebula", "deploy key", "synthetic:project-fact"):
        assert private not in rendered, private
