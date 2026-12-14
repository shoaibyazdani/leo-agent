"""M04 / #294: scoped recall over a synthetic two-user, two-project matrix.

Owned path: ``tests/test_modern_recall.py`` only. These tests drive the real
``MemoryStore``, ``MemorySearch``, ``MemoryEvaluation`` and ``RecallState``
against an isolated temporary SQLite database. No production database, private
trace, live model or paid benchmark is touched.

Terminology mapping (the schema has no tenant or project columns):

* **user** -> ``MemoryRecord.person`` (``alice`` / ``bob``), the only per-person
  field in memory.
* **project** -> ``MemoryRecord.conversation_id`` plus ``metadata["project"]``.
  Project-private facts are written at ``conversation`` scope, which is the only
  hard recall boundary in ``MemorySearch``.

Source attribution that *is* available: the record's id/content/source,
confidence, created/updated timestamps, scope, conversation id, person,
metadata (including ``corrected_from``), version rows and ``memory.changed``
events.

Provenance gaps recorded, not fixed here (this assignment changes no memory
code):

1. ``person`` is advisory. ``MemorySearch`` applies it only when the caller
   passes it, and automatic recall (``LeoApp._recall_memories``) does not.
   User-scope records about different people are therefore shared unless the
   caller filters by person.
2. User-scope memory is global by design; only conversation scope is a hard
   boundary. A project fact stored at user scope would surface in every chat.
3. There is no project entity or project column. ``metadata["project"]`` is a
   filter, not an isolation boundary; the conversation id is the boundary.
4. ``leo.memory.recall.provenance_line`` renders the fact, learned date,
   chat-vs-shared origin and confidence only. It does not render source, tags,
   person, project or correction history.
5. No approved redacted production trace was supplied for this assignment, so
   every fixture here is synthetic and the production-evidence gap remains.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import (
    MemoryCategory,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    TurnContext,
)
from leo.core import LeoApp
from leo.memory import MemoryEvaluation, MemorySearch, MemoryStore
from leo.memory.recall import provenance_line
from leo.memory.recall_state import RecallState

ALICE = "alice"
BOB = "bob"
APOLLO = "conv-apollo"
ZEPHYR = "conv-zephyr"


@dataclass(frozen=True)
class Seed:
    """The synthetic two-user, two-project fixture."""

    store: MemoryStore
    search: MemorySearch
    alice_pref: MemoryRecord
    bob_pref: MemoryRecord
    apollo_fact: MemoryRecord
    zephyr_fact: MemoryRecord


@pytest.fixture
async def seed(tmp_path) -> Seed:
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    store = MemoryStore()
    search = MemorySearch(store)

    alice_pref = await store.add(
        MemoryRecord(
            content="Alice prefers concise status updates",
            category=MemoryCategory.PERSONAL,
            kind=MemoryKind.FACT,
            person=ALICE,
            metadata={"project": "apollo"},
            source="synthetic:alice-pref",
            confidence=0.9,
        )
    )
    bob_pref = await store.add(
        MemoryRecord(
            content="Bob prefers detailed status updates",
            category=MemoryCategory.PERSONAL,
            kind=MemoryKind.FACT,
            person=BOB,
            metadata={"project": "zephyr"},
            source="synthetic:bob-pref",
            confidence=0.9,
        )
    )
    apollo_fact = await store.add(
        MemoryRecord(
            content="Nebula deploy key rotates monthly",
            category=MemoryCategory.PROJECT,
            kind=MemoryKind.FACT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=APOLLO,
            person=ALICE,
            metadata={"project": "apollo"},
            source="synthetic:project-fact",
            confidence=0.8,
        )
    )
    zephyr_fact = await store.add(
        MemoryRecord(
            content="Quasar deploy key rotates weekly",
            category=MemoryCategory.PROJECT,
            kind=MemoryKind.FACT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=ZEPHYR,
            person=BOB,
            metadata={"project": "zephyr"},
            source="synthetic:project-fact",
            confidence=0.8,
        )
    )
    return Seed(store, search, alice_pref, bob_pref, apollo_fact, zephyr_fact)


def _ids(records) -> set[str]:
    return {record.id for record in records}


def _assert_no_leak(records, forbidden: set[str], boundary: str) -> None:
    """Fail with a minimal reproduction instead of a bare set difference."""
    leaked = [record for record in records if record.id in forbidden]
    assert not leaked, f"{boundary} leak: " + "; ".join(
        f"{record.id} scope={record.scope.value} "
        f"conversation={record.conversation_id} person={record.person} "
        f"content={record.content!r}"
        for record in leaked
    )


# --------------------------------------------------------------- isolation
async def test_scoped_recall_matrix_never_crosses_user_or_project(seed: Seed) -> None:
    # person is an advisory filter, not an implicit boundary: with no person
    # the caller sees both users' user-scope records (provenance gap 1).
    unfiltered = await seed.search.search("status updates", limit=5)
    assert {seed.alice_pref.id, seed.bob_pref.id} <= _ids(unfiltered)

    alice_hits = await seed.search.search("status updates", limit=5, person=ALICE)
    assert seed.alice_pref.id in _ids(alice_hits)
    _assert_no_leak(alice_hits, {seed.bob_pref.id}, "cross-user")

    bob_hits = await seed.search.search("status updates", limit=5, person=BOB)
    assert seed.bob_pref.id in _ids(bob_hits)
    _assert_no_leak(bob_hits, {seed.alice_pref.id}, "cross-user")

    apollo_hits = await seed.search.search(
        "Nebula deploy key rotation", limit=5, conversation_id=APOLLO
    )
    assert seed.apollo_fact.id in _ids(apollo_hits)
    _assert_no_leak(apollo_hits, {seed.zephyr_fact.id}, "cross-project")

    zephyr_hits = await seed.search.search(
        "Quasar deploy key rotation", limit=5, conversation_id=ZEPHYR
    )
    assert seed.zephyr_fact.id in _ids(zephyr_hits)
    _assert_no_leak(zephyr_hits, {seed.apollo_fact.id}, "cross-project")

    # With no chat context only user-scope records are recallable.
    no_chat = await seed.search.search("deploy key rotation", limit=5)
    _assert_no_leak(no_chat, {seed.apollo_fact.id, seed.zephyr_fact.id}, "no-context")

    # The project filter narrows within the already-scoped chat.
    filtered = await seed.search.search(
        "deploy key rotation",
        limit=5,
        conversation_id=APOLLO,
        metadata={"project": "apollo"},
    )
    assert seed.apollo_fact.id in _ids(filtered)
    _assert_no_leak(filtered, {seed.zephyr_fact.id}, "project-filter")


# -------------------------------------------------------------- correction
async def test_corrected_fact_wins_and_old_wording_is_never_recalled(seed: Seed) -> None:
    old_content = seed.alice_pref.content
    corrected = await seed.store.correct(
        seed.alice_pref.id, "Alice prefers weekly status digests"
    )

    assert corrected.id == seed.alice_pref.id
    assert corrected.version == 2
    assert corrected.metadata["corrected_from"] == old_content
    assert corrected.metadata["project"] == "apollo"
    # Source attribution survives the correction when the caller omits one.
    assert corrected.source == seed.alice_pref.source

    hits = await seed.search.search("status updates", limit=5, person=ALICE)
    assert hits[0].id == corrected.id
    assert hits[0].content == "Alice prefers weekly status digests"
    assert all(record.content != old_content for record in hits)

    # Querying the old wording may still rank the (single) corrected record by
    # semantic overlap, but the old claim itself must never be surfaced.
    old_hits = await seed.search.search(
        "concise status updates", limit=5, person=ALICE
    )
    assert all(record.content != old_content for record in old_hits)
    _assert_no_leak(old_hits, {seed.bob_pref.id}, "cross-user-after-correction")

    versions = await seed.store.versions(corrected.id)
    assert [row["version"] for row in versions] == [2]
    assert versions[0]["content"] == "Alice prefers weekly status digests"
    assert versions[0]["reason"] == "user correction"


# ---------------------------------------------------------- deletion/restart
async def test_forgotten_item_stays_absent_after_restart(seed: Seed) -> None:
    await RecallState().set(APOLLO, False)
    assert await seed.store.delete(seed.zephyr_fact.id) is True

    # Simulate a process restart: drop pooled connections and reopen the same
    # database file, then build fresh store/search/recall objects.
    await db.close_pool()
    await db.initialize()
    restarted = MemoryStore()
    search = MemorySearch(restarted)

    assert await restarted.get(seed.zephyr_fact.id) is None
    assert seed.zephyr_fact.id not in _ids(
        await restarted.list(include_expired=True)
    )
    recalled = await search.search(
        "Quasar deploy key rotation", limit=10, conversation_id=ZEPHYR
    )
    _assert_no_leak(recalled, {seed.zephyr_fact.id}, "forgotten-after-restart")
    assert await restarted.versions(seed.zephyr_fact.id) == []

    # The other project's record is untouched.
    assert seed.apollo_fact.id in _ids(
        await search.search(
            "Nebula deploy key rotation", limit=10, conversation_id=APOLLO
        )
    )
    # The per-conversation recall setting is durable too.
    assert await RecallState().get(APOLLO) is False
    assert await RecallState().get(ZEPHYR) is None


# ---------------------------------------------------------- measured recall
async def test_top_five_recall_on_labelled_synthetic_queries(seed: Seed) -> None:
    evaluation = MemoryEvaluation(seed.search)
    report = await evaluation.evaluate_many(
        [
            {
                "query": "status digest preference",
                "relevant_ids": [seed.alice_pref.id],
                "k": 5,
                "filters": {"person": ALICE},
            },
            {
                "query": "status updates preference",
                "relevant_ids": [seed.bob_pref.id],
                "k": 5,
                "filters": {"person": BOB},
            },
            {
                "query": "Nebula deploy key rotation",
                "relevant_ids": [seed.apollo_fact.id],
                "k": 5,
                "filters": {"conversation_id": APOLLO},
            },
            {
                "query": "Quasar deploy key rotation",
                "relevant_ids": [seed.zephyr_fact.id],
                "k": 5,
                "filters": {"conversation_id": ZEPHYR},
            },
        ]
    )

    assert report.total_queries == 4
    assert report.total_hits == 4
    assert report.mean_recall_at_k == 1.0
    assert report.mean_reciprocal_rank == 1.0
    for case in report.cases:
        assert case.k == 5
        assert len(case.retrieved_ids) <= 5
        assert case.recall_at_k == 1.0, case.to_dict()
        assert case.reciprocal_rank == 1.0, case.to_dict()
        assert case.missing_ids == []
        assert case.retrieved_ids[0] == case.relevant_ids[0]

    # The project-labelled cases never pull the other project's fact.
    project_cases = report.cases[2:]
    assert {case.relevant_ids[0] for case in project_cases} == {
        seed.apollo_fact.id,
        seed.zephyr_fact.id,
    }
    for case in project_cases:
        forbidden = {seed.apollo_fact.id, seed.zephyr_fact.id} - set(
            case.relevant_ids
        )
        assert forbidden.isdisjoint(case.retrieved_ids)


# --------------------------------------------------------------- recall off
class _ExplodingSearch:
    """A search that must not be called while recall is off."""

    async def search(self, *args, **kwargs):  # noqa: ARG002
        raise AssertionError("recall-off still queried memory")


def _mock_settings() -> Settings:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        fallback="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    return settings


async def test_recall_off_injects_nothing_and_other_project_still_recalls() -> None:
    app = LeoApp(_mock_settings())
    await app.initialize()
    try:
        apollo = await app.remember(
            "Pulsar deploy key rotates monthly",
            category=MemoryCategory.PROJECT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=APOLLO,
        )
        zephyr = await app.remember(
            "Quasar deploy key rotates weekly",
            category=MemoryCategory.PROJECT,
            scope=MemoryScope.CONVERSATION,
            conversation_id=ZEPHYR,
        )
        await app.recall_state.set(APOLLO, False)

        real_search = app.search
        app.search = _ExplodingSearch()
        try:
            memories, decision = await app._recall_memories(
                "Pulsar deploy key rotation", APOLLO, None
            )
        finally:
            app.search = real_search

        assert decision["enabled"] is False
        assert decision["source"] == "conversation"
        assert memories == []
        assert decision["selected_ids"] == []

        # Another project is unaffected by Apollo's setting.
        memories, decision = await app._recall_memories(
            "Quasar deploy key rotation", ZEPHYR, None
        )
        assert decision["enabled"] is True
        assert [memory.id for memory in memories] == [zephyr.id]
        assert decision["selected_ids"] == [zephyr.id]

        # A per-request opt-in overrides the conversation setting for this
        # call only; the stored setting is unchanged afterwards.
        memories, decision = await app._recall_memories(
            "Pulsar deploy key rotation", APOLLO, TurnContext(memory_recall=True)
        )
        assert decision["enabled"] is True
        assert decision["source"] == "request"
        assert [memory.id for memory in memories] == [apollo.id]
        assert decision["selected_ids"] == [apollo.id]
        assert await app.recall_state.get(APOLLO) is False
    finally:
        await app.shutdown()


# -------------------------------------------------------------- provenance
async def test_provenance_reports_available_attribution(seed: Seed) -> None:
    conversation_line = provenance_line(seed.apollo_fact)
    assert "Nebula deploy key rotates monthly" in conversation_line
    assert "from chat conv-apo" in conversation_line
    assert "confidence 0.80" in conversation_line
    assert "learned" in conversation_line

    user_line = provenance_line(seed.alice_pref)
    assert "Alice prefers concise status updates" in user_line
    assert "from shared across your chats" in user_line
    assert "confidence 0.90" in user_line

    # Stored attribution exists even where provenance_line does not render it
    # (provenance gap 4): source, project metadata and person are on the record.
    assert seed.apollo_fact.source == "synthetic:project-fact"
    assert seed.apollo_fact.metadata["project"] == "apollo"
    assert seed.apollo_fact.person == ALICE
