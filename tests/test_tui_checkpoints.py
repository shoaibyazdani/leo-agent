"""Focused tests for non-destructive conversation checkpoints.

Rewinding forks a new conversation; it never truncates the source transcript.
Each test runs against a real temporary SQLite database created by
``leo.db.initialize`` and tears the global DB path down afterwards so no other
test inherits it.
"""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.tui.checkpoints import (
    MAX_LABEL_CHARS,
    Checkpoint,
    ensure_schema,
    fork_from_checkpoint,
    format_checkpoint_row,
    list_checkpoints,
    save_checkpoint,
)


@pytest.fixture
async def checkpoints_db(tmp_path):
    await db.initialize(tmp_path / "leo.db")
    yield
    await db.close_pool()
    db._db_path = None


async def _conversation(
    conversation_id: str,
    *,
    channel: str = "cli",
    subject: str | None = "owner",
    metadata: dict | None = None,
    created_at: str = "2026-01-01T00:00:00+00:00",
) -> None:
    await db.execute(
        "INSERT INTO conversations"
        "(id, channel, subject, created_at, updated_at, metadata) "
        "VALUES(?,?,?,?,?,?)",
        (
            conversation_id,
            channel,
            subject,
            created_at,
            created_at,
            json.dumps(metadata or {}),
        ),
    )


async def _seed(
    conversation_id: str,
    entries: list[tuple[str, str]],
    **conversation_kwargs,
) -> list[dict]:
    await _conversation(conversation_id, **conversation_kwargs)
    for index, (role, content) in enumerate(entries):
        await db.execute(
            "INSERT INTO messages"
            "(conversation_id, role, content, metadata, created_at) "
            "VALUES(?,?,?,?,?)",
            (
                conversation_id,
                role,
                content,
                json.dumps({"seq": index}),
                f"2026-01-01T00:00:{index:02d}+00:00",
            ),
        )
    return await _messages(conversation_id)


async def _messages(conversation_id: str) -> list[dict]:
    rows = await db.fetchall(
        "SELECT id, conversation_id, role, content, metadata, created_at "
        "FROM messages WHERE conversation_id=? ORDER BY id",
        (conversation_id,),
    )
    return [dict(row) for row in rows]


async def _conversation_row(conversation_id: str) -> dict | None:
    row = await db.fetchone(
        "SELECT id, channel, subject, created_at, updated_at, metadata "
        "FROM conversations WHERE id=?",
        (conversation_id,),
    )
    return dict(row) if row is not None else None


PAIR = [("user", "one"), ("assistant", "two"), ("user", "three")]


async def test_ensure_schema_is_idempotent(checkpoints_db) -> None:
    await ensure_schema()
    await ensure_schema()
    table = await db.fetchone(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name='conversation_checkpoints'"
    )
    index = await db.fetchone(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name='idx_conversation_checkpoints_conversation'"
    )
    assert table is not None
    assert index is not None


async def test_save_returns_none_when_conversation_has_no_messages(
    checkpoints_db,
) -> None:
    await _conversation("conv_empty")
    assert await save_checkpoint("conv_empty") is None


async def test_save_returns_none_for_unknown_conversation(checkpoints_db) -> None:
    assert await save_checkpoint("conv_missing", label="nothing here") is None


async def test_save_records_current_message_boundary(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR)
    checkpoint = await save_checkpoint("conv_src")
    assert checkpoint is not None
    assert checkpoint.conversation_id == "conv_src"
    assert checkpoint.upto_message_id == rows[-1]["id"]
    assert checkpoint.label == ""
    assert checkpoint.created_at


async def test_save_advances_with_new_messages(checkpoints_db) -> None:
    await _seed("conv_src", PAIR[:1])
    first = await save_checkpoint("conv_src", label="first")
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_src", "assistant", "later", "{}", "2026-01-01T00:01:00+00:00"),
    )
    latest = await db.fetchone(
        "SELECT MAX(id) AS boundary FROM messages WHERE conversation_id=?",
        ("conv_src",),
    )
    second = await save_checkpoint("conv_src", label="second")
    assert first is not None and second is not None
    assert first.upto_message_id < second.upto_message_id
    assert second.upto_message_id == latest["boundary"]


async def test_save_sanitizes_and_bounds_the_label(checkpoints_db) -> None:
    await _seed("conv_src", PAIR)
    raw = "\x1b[31mred\x00\nline\t" + ("x" * 200)
    checkpoint = await save_checkpoint("conv_src", label=raw)
    assert checkpoint is not None
    assert "\x1b" not in checkpoint.label
    assert "\n" not in checkpoint.label and "\t" not in checkpoint.label
    assert "red" in checkpoint.label and "line" in checkpoint.label
    assert checkpoint.label.startswith("[31mred line ")
    assert len(checkpoint.label) <= MAX_LABEL_CHARS
    listed = await list_checkpoints("conv_src")
    assert listed[0].label == checkpoint.label


async def test_list_is_newest_first_and_respects_limit(checkpoints_db) -> None:
    await _seed("conv_src", PAIR[:1])
    first = await save_checkpoint("conv_src", label="one")
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_src", "assistant", "two", "{}", "2026-01-01T00:01:00+00:00"),
    )
    second = await save_checkpoint("conv_src", label="two")
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_src", "user", "three", "{}", "2026-01-01T00:02:00+00:00"),
    )
    third = await save_checkpoint("conv_src", label="three")

    listed = await list_checkpoints("conv_src")
    assert [item.id for item in listed] == [third.id, second.id, first.id]
    assert [item.label for item in listed] == ["three", "two", "one"]
    assert len(await list_checkpoints("conv_src", limit=2)) == 2


async def test_list_is_scoped_to_one_conversation(checkpoints_db) -> None:
    await _seed("conv_a", PAIR)
    await _seed("conv_b", PAIR)
    mine = await save_checkpoint("conv_a", label="a")
    await save_checkpoint("conv_b", label="b")
    assert [item.id for item in await list_checkpoints("conv_a")] == [mine.id]
    assert [item.label for item in await list_checkpoints("conv_b")] == ["b"]
    assert await list_checkpoints("conv_unknown") == []


async def test_fork_returns_none_for_unknown_conversation(checkpoints_db) -> None:
    assert await fork_from_checkpoint("conv_missing", 1) is None


async def test_fork_returns_none_for_unknown_boundary(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR)
    await _seed("conv_other", [("user", "other")])
    other = (await _messages("conv_other"))[0]
    assert await fork_from_checkpoint("conv_src", rows[-1]["id"] + 100) is None
    assert await fork_from_checkpoint("conv_src", other["id"]) is None
    assert await fork_from_checkpoint("conv_src", 0) is None
    assert await fork_from_checkpoint("conv_src", -3) is None


async def test_fork_copies_only_messages_up_to_the_boundary(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR + [("assistant", "four"), ("user", "five")])
    new_id = await fork_from_checkpoint("conv_src", rows[2]["id"])
    assert new_id is not None and new_id != "conv_src"
    forked = await _messages(new_id)
    assert [item["content"] for item in forked] == ["one", "two", "three"]


async def test_fork_at_the_full_boundary_copies_everything(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR)
    new_id = await fork_from_checkpoint("conv_src", rows[-1]["id"])
    assert new_id is not None
    assert len(await _messages(new_id)) == len(rows)


async def test_fork_preserves_role_content_metadata_and_order(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR)
    new_id = await fork_from_checkpoint("conv_src", rows[-1]["id"])
    assert new_id is not None
    forked = await _messages(new_id)
    assert [
        (item["role"], item["content"], item["metadata"], item["created_at"])
        for item in forked
    ] == [
        (item["role"], item["content"], item["metadata"], item["created_at"])
        for item in rows
    ]


async def test_fork_never_mutates_the_source_conversation(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR, metadata={"origin": "cli"})
    checkpoint = await save_checkpoint("conv_src", label="keep me")
    new_id = await fork_from_checkpoint("conv_src", rows[1]["id"])
    assert new_id is not None
    assert await _messages("conv_src") == rows
    source = await _conversation_row("conv_src")
    assert source is not None
    assert json.loads(source["metadata"]) == {"origin": "cli"}
    assert [item.id for item in await list_checkpoints("conv_src")] == [checkpoint.id]


async def test_fork_inherits_channel_subject_and_annotates_metadata(
    checkpoints_db,
) -> None:
    rows = await _seed(
        "conv_src",
        PAIR,
        channel="telegram",
        subject="owner-42",
        metadata={"origin": "cli", "topic": "deploy"},
    )
    new_id = await fork_from_checkpoint("conv_src", rows[1]["id"])
    assert new_id is not None
    forked = await _conversation_row(new_id)
    assert forked is not None
    assert forked["channel"] == "telegram"
    assert forked["subject"] == "owner-42"
    metadata = json.loads(forked["metadata"])
    assert metadata["origin"] == "cli"
    assert metadata["topic"] == "deploy"
    assert metadata["forked_from"] == "conv_src"
    assert metadata["forked_at"] == rows[1]["id"]


async def test_fork_label_is_sanitized_and_recorded(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR)
    new_id = await fork_from_checkpoint(
        "conv_src", rows[0]["id"], label="before\x00 refactor\n"
    )
    assert new_id is not None
    forked = await _conversation_row(new_id)
    assert forked is not None
    assert json.loads(forked["metadata"])["fork_label"] == "before refactor"


async def test_fork_from_a_saved_checkpoint_boundary(checkpoints_db) -> None:
    rows = await _seed("conv_src", PAIR[:1])
    checkpoint = await save_checkpoint("conv_src", label="after one")
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_src", "assistant", "two", "{}", "2026-01-01T00:01:00+00:00"),
    )
    assert checkpoint is not None
    new_id = await fork_from_checkpoint("conv_src", checkpoint.upto_message_id)
    assert new_id is not None
    forked = await _messages(new_id)
    assert [item["content"] for item in forked] == ["one"]
    assert forked[0]["id"] != rows[0]["id"]  # copied, not moved


def test_format_checkpoint_row_uses_supplied_relative_age() -> None:
    checkpoint = Checkpoint(
        id=7,
        conversation_id="conv_src",
        upto_message_id=12,
        label="before refactor",
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert format_checkpoint_row(checkpoint, 3, when="2m ago") == (
        "3. 2m ago  before refactor"
    )


def test_format_checkpoint_row_falls_back_to_the_timestamp() -> None:
    checkpoint = Checkpoint(
        id=7,
        conversation_id="conv_src",
        upto_message_id=12,
        label="",
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert format_checkpoint_row(checkpoint, 1) == (
        "1. 2026-01-01T00:00:00+00:00  "
    )


@pytest.mark.asyncio
async def test_the_per_conversation_cap_keeps_the_newest_boundaries(checkpoints_db) -> None:
    await _seed("conv_cap", [("user", "hello")])
    for _ in range(55):
        await save_checkpoint("conv_cap", label="turn")
    rows = await list_checkpoints("conv_cap", limit=200)
    assert len(rows) == 50
    assert rows[0].id > rows[-1].id
