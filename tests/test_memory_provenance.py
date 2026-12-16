"""Authorized memory provenance over existing version and change records.

Synthetic fixtures only, on the isolated per-test SQLite database: no
production database, private trace, live model or paid benchmark is touched.
These tests drive the real ``MemoryStore``, ``MemorySearch``,
``ProvenanceResolver`` and recall renderer.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from leo import db
from leo.contracts import MemoryCategory, MemoryKind, MemoryRecord, MemoryScope
from leo.memory import MemorySearch, MemoryStore
from leo.memory.provenance import (
    REFERENCE_AVAILABLE,
    REFERENCE_MISSING,
    STATUS_AVAILABLE,
    STATUS_MISSING,
    STATUS_UNAVAILABLE,
    ProvenanceResolver,
)
from leo.memory.recall import format_recall, provenance_line

ALICE = "alice"
BOB = "bob"
APOLLO = "conv-apollo"
ZEPHYR = "conv-zephyr"


async def _seed() -> tuple[MemoryStore, MemoryRecord, MemoryRecord, MemoryRecord]:
    """Two users, two project chats, one shared preference (the #294 shape)."""
    store = MemoryStore()
    apollo = await store.add(
        MemoryRecord(
            content="Nebula deploy key rotates monthly",
            category=MemoryCategory.PROJECT,
            kind=MemoryKind.FACT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=APOLLO,
            person=ALICE,
            source="synthetic:project-fact",
            confidence=0.8,
        )
    )
    alice_pref = await store.add(
        MemoryRecord(
            content="Alice prefers concise status updates",
            category=MemoryCategory.PERSONAL,
            kind=MemoryKind.FACT,
            person=ALICE,
            source="synthetic:alice-pref",
            confidence=0.9,
        )
    )
    zephyr = await store.add(
        MemoryRecord(
            content="Quasar deploy key rotates weekly",
            category=MemoryCategory.PROJECT,
            kind=MemoryKind.FACT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=ZEPHYR,
            person=BOB,
            source="synthetic:zephyr-fact",
            confidence=0.7,
        )
    )
    return store, apollo, alice_pref, zephyr


# ---------------------------------------------------------------- attribution
async def test_authorized_provenance_names_source_scope_timestamp_and_correction() -> None:
    store, apollo, _, _ = await _seed()
    resolver = ProvenanceResolver(store)

    before = await resolver.resolve(apollo.id, conversation_id=APOLLO)
    assert before.status == STATUS_AVAILABLE
    assert before.available is True
    assert before.source == "synthetic:project-fact"
    assert before.scope == MemoryScope.CONVERSATION.value
    assert before.conversation_id == APOLLO
    assert before.person == ALICE
    assert before.created_at and before.updated_at
    assert before.version == 1
    assert before.correction is None
    # The provenance line is attribution only: never the memory's content.
    assert "Nebula" not in before.line()
    assert "deploy key" not in before.line()

    corrected = await store.correct(
        apollo.id, "Nebula deploy key rotates every two weeks"
    )
    after = await resolver.resolve(apollo.id, conversation_id=APOLLO)

    assert after.version == corrected.version == 2
    assert after.source == "synthetic:project-fact"
    assert after.correction is not None
    assert after.correction.version == 2
    assert after.correction.reason == "user correction"
    assert after.correction.changed_at
    assert "corrected v2" in after.line()
    assert "Nebula" not in after.line()


# ------------------------------------------------------------ missing/deleted
async def test_deleted_source_reports_missing_without_cached_metadata() -> None:
    store, apollo, _, _ = await _seed()
    resolver = ProvenanceResolver(store)

    cached = await resolver.resolve(apollo.id, conversation_id=APOLLO)
    assert cached.available is True
    assert resolver.stats()["cached"] == 1

    assert await store.delete(apollo.id) is True
    gone = await resolver.resolve(apollo.id, conversation_id=APOLLO)

    assert gone.status == STATUS_MISSING
    for field in (
        "source",
        "scope",
        "conversation_id",
        "person",
        "created_at",
        "updated_at",
        "version",
        "correction",
        "supersedes",
    ):
        assert getattr(gone, field) is None, field
    assert "Nebula" not in gone.line()
    assert "synthetic:project-fact" not in gone.line()
    assert APOLLO not in gone.line()
    # The stale entry was dropped, not served.
    assert resolver.stats()["cached"] == 0


# ----------------------------------------------------------- change records
async def test_correction_and_forget_invalidate_attached_recall_cache() -> None:
    store, apollo, _, _ = await _seed()
    resolver = ProvenanceResolver(store)
    handler = await resolver.attach(store.bus)
    try:
        first = await resolver.resolve(apollo.id, conversation_id=APOLLO)
        assert first.version == 1
        await resolver.resolve(apollo.id, conversation_id=APOLLO)
        assert resolver.stats()["hits"] == 1

        await store.correct(
            apollo.id, "Nebula deploy key rotates every two weeks"
        )
        assert resolver.stats()["cached"] == 0
        assert resolver.stats()["invalidations"] >= 1
        second = await resolver.resolve(apollo.id, conversation_id=APOLLO)
        assert second.version == 2
        assert second.correction is not None

        await store.delete(apollo.id)
        assert resolver.stats()["cached"] == 0
        after = await resolver.resolve(apollo.id, conversation_id=APOLLO)
        assert after.status == STATUS_MISSING
    finally:
        resolver.detach(store.bus, handler)


# ------------------------------------------------------------ authorization
async def test_provenance_authorization_boundaries_match_scoped_recall() -> None:
    store, apollo, alice_pref, _ = await _seed()
    resolver = ProvenanceResolver(store)

    # Prime the cache from an authorized context first: the same id must not
    # later be answered from that cache for another chat or for no chat.
    assert (await resolver.resolve(apollo.id, conversation_id=APOLLO)).available
    for other in (ZEPHYR, None):
        hidden = await resolver.resolve(apollo.id, conversation_id=other)
        assert hidden.status == STATUS_UNAVAILABLE
        assert hidden.source is None
        assert hidden.scope is None
        assert hidden.conversation_id is None
        assert hidden.person is None
        assert hidden.created_at is None
        assert hidden.version is None
        assert "synthetic:project-fact" not in hidden.line()

    # User scope is shared; person narrows only when the caller asks for it.
    assert (await resolver.resolve(alice_pref.id)).available
    assert (await resolver.resolve(alice_pref.id, person=ALICE)).available
    hidden_person = await resolver.resolve(alice_pref.id, person=BOB)
    assert hidden_person.status == STATUS_UNAVAILABLE
    assert hidden_person.source is None
    assert hidden_person.person is None


# ------------------------------------------------------ existing recall matrix
async def test_existing_scoped_recall_matrix_still_holds_with_provenance() -> None:
    store, apollo, alice_pref, zephyr = await _seed()
    search = MemorySearch(store)
    resolver = ProvenanceResolver(store)

    apollo_hits = await search.search(
        "Nebula deploy key rotation", limit=5, conversation_id=APOLLO
    )
    assert apollo.id in {record.id for record in apollo_hits}
    assert zephyr.id not in {record.id for record in apollo_hits}

    authorized = await resolver.resolve_many(
        apollo_hits, conversation_id=APOLLO
    )
    assert all(item.status == STATUS_AVAILABLE for item in authorized)

    cross_chat = {
        item.memory_id: item
        for item in await resolver.resolve_many(
            apollo_hits, conversation_id=ZEPHYR
        )
    }
    assert cross_chat[apollo.id].status == STATUS_UNAVAILABLE

    # No chat context recalls only user-scope memory, and its provenance is
    # available there; conversation-scope project facts are not recallable.
    no_context = await search.search("deploy key rotation", limit=10)
    assert {apollo.id, zephyr.id}.isdisjoint({record.id for record in no_context})
    assert alice_pref.id in {
        record.id for record in await search.search("status updates", limit=5)
    }


# ------------------------------------------------------------- supersedes link
async def test_superseded_source_status_is_accurate_and_never_leaks_metadata() -> None:
    store = MemoryStore()
    old = await store.add(
        MemoryRecord(content="Old private claim", source="synthetic:old-source")
    )
    new = await store.add(
        MemoryRecord(content="Current claim", source="synthetic:new-source")
    )
    await store.update(new.id, supersedes=[old.id])
    resolver = ProvenanceResolver(store)

    current = await resolver.resolve(new.id)
    assert current.supersedes == old.id
    assert current.supersedes_status == REFERENCE_AVAILABLE
    # Cross-record provenance is re-resolved, never cached.
    assert resolver.stats()["cached"] == 0

    await store.delete(old.id)
    after = await resolver.resolve(new.id)
    assert after.supersedes == old.id
    assert after.supersedes_status == REFERENCE_MISSING
    assert "Old private claim" not in after.line()
    assert "synthetic:old-source" not in after.line()


# ------------------------------------------------------------------ logging
async def test_new_provenance_logs_never_carry_memory_content(
    caplog,
) -> None:
    store, apollo, _, _ = await _seed()
    resolver = ProvenanceResolver(store)
    handler = await resolver.attach(store.bus)
    try:
        with caplog.at_level(logging.INFO, logger="leo.memory.provenance"):
            await resolver.resolve(apollo.id, conversation_id=APOLLO)
            await store.correct(
                apollo.id, "Nebula deploy key rotates every two weeks"
            )
            await resolver.resolve(apollo.id, conversation_id=APOLLO)
            await store.delete(apollo.id)

        mine = [
            row for row in caplog.records
            if row.name == "leo.memory.provenance"
        ]
        assert mine, "invalidation should have been logged"
        rendered = "\n".join(
            [row.getMessage() for row in mine] + [repr(row.__dict__) for row in mine]
        )
        for private in (
            "Nebula",
            "deploy key",
            "synthetic:project-fact",
            APOLLO,
        ):
            assert private not in rendered, private
    finally:
        resolver.detach(store.bus, handler)


# ------------------------------------------------------ recall exclusions
async def test_expired_memory_is_reported_missing_without_metadata() -> None:
    store = MemoryStore()
    expired = await store.add(
        MemoryRecord(
            content="Stale temporary fact",
            source="synthetic:expired",
            scope=MemoryScope.CONVERSATION,
            conversation_id=APOLLO,
            person=ALICE,
            expires_at=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        )
    )
    resolver = ProvenanceResolver(store)

    provenance = await resolver.resolve(expired.id, conversation_id=APOLLO)
    assert provenance.status == STATUS_MISSING
    for field in ("source", "scope", "conversation_id", "person", "version", "correction"):
        assert getattr(provenance, field) is None, field
    assert "Stale" not in provenance.line()
    assert "synthetic:expired" not in provenance.line()


async def test_secret_bearing_row_is_unavailable_without_metadata() -> None:
    now = datetime.now(timezone.utc).isoformat()
    # A pre-blocklist row: written before the secret guard existed, so it is
    # still in the table even though recall must never surface it.
    await db.execute(
        "INSERT INTO memory_items(id,category,kind,content,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?)",
        ("mem_pre_blocklist", "semantic", "fact",
         "token=ghp_abcdefghijklmnopqrstuvwxyz", now, now),
    )
    store = MemoryStore()
    assert await store.get("mem_pre_blocklist") is not None

    provenance = await ProvenanceResolver(store).resolve("mem_pre_blocklist")
    assert provenance.status == STATUS_UNAVAILABLE
    for field in ("source", "scope", "conversation_id", "person", "version", "correction"):
        assert getattr(provenance, field) is None, field
    assert "ghp_" not in provenance.line()


# -------------------------------------------------------------- reason hygiene
async def test_correction_reason_is_redacted_and_bounded() -> None:
    store, apollo, _, _ = await _seed()
    token = "ghp_abcdefghijklmnopqrstuvwxyz"
    await store.correct(
        apollo.id,
        "Nebula deploy key rotates every two weeks",
        reason=f"corrected {token} " + "x" * 300,
    )
    provenance = await ProvenanceResolver(store).resolve(
        apollo.id, conversation_id=APOLLO
    )
    assert provenance.correction is not None
    assert token not in provenance.correction.reason
    assert "[redacted secret]" in provenance.correction.reason
    assert len(provenance.correction.reason) <= 160
    assert token not in provenance.attributes()


# ------------------------------------------------------------- recall render
async def test_recall_output_is_unchanged_by_default_and_richer_on_request() -> None:
    store, apollo, _, _ = await _seed()
    resolver = ProvenanceResolver(store)
    learned = datetime.fromisoformat(apollo.created_at).date().isoformat()

    default = format_recall("deploy key", [apollo])
    assert default == (
        "Here is what I remember about deploy key:\n"
        f"- Nebula deploy key rotates monthly (learned {learned}; "
        "from chat conv-apo; confidence 0.80)"
    )
    assert provenance_line(apollo) == default.split("\n", 1)[1]

    detail = await resolver.resolve(apollo.id, conversation_id=APOLLO)
    rich = format_recall("deploy key", [apollo], details={apollo.id: detail})
    assert "source synthetic:project-fact" in rich
    assert "scope conversation from chat conv-apo" in rich

    await store.delete(apollo.id)
    gone = await resolver.resolve(apollo.id, conversation_id=APOLLO)
    stale = format_recall("deploy key", [apollo], details={apollo.id: gone})
    assert "no longer available" in stale
    assert "Nebula" not in stale
