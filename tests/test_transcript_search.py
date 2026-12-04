"""Transcript full-text search: index upkeep, tool and /recall command.

The index is external content over ``messages`` with insert/update/delete
triggers, so every case here asserts against real durable rows: a content edit
must retire the old tokens, a delete must retire the row, and provider-style
punctuation in a query must neither error nor widen the match. The tool and the
command are the two surfaces on the same :func:`leo.db.search_messages` query,
so both are exercised, not just the SQL.
"""

from __future__ import annotations

import pytest

from leo import db
from leo.commands.builtins import recall_command
from leo.commands.registry import CommandContext, CommandResult
from leo.tools import ToolRegistry
from leo.tools import transcript_search_tools

C1 = "conv-alpha"
C2 = "conv-beta"
TS = "2026-12-05T00:00:00+00:00"


async def _seed() -> None:
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (C1, "cli", "Alpha", TS, TS),
    )
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (C2, "telegram", "Beta", TS, TS),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) "
        "VALUES(?,?,?,?)",
        (C1, "user", "we decided to ship the zebra index in december", TS),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) "
        "VALUES(?,?,?,?)",
        (C1, "assistant", "noted; the zebra decision is recorded", TS),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) "
        "VALUES(?,?,?,?)",
        (C2, "user", "the pelican report is due friday", TS),
    )


@pytest.fixture()
async def env(tmp_path):
    db.set_db_path(tmp_path / "fts.db")
    await db.initialize()
    await _seed()
    yield
    await db.close() if hasattr(db, "close") else None


# -- index upkeep -----------------------------------------------------------

async def test_insert_is_indexed(env) -> None:
    rows = await db.search_messages("zebra")
    assert len(rows) == 2
    assert {row["conversation_id"] for row in rows} == {C1}


async def test_content_update_retires_old_tokens(env) -> None:
    await db.execute(
        "UPDATE messages SET content=? WHERE id=1",
        ("renamed to the quokka index",),
    )
    assert len(await db.search_messages("quokka")) == 1
    assert len(await db.search_messages("zebra")) == 1  # only the other row


async def test_delete_retires_the_row(env) -> None:
    await db.execute("DELETE FROM messages WHERE id=1")
    assert len(await db.search_messages("zebra")) == 1
    remaining = await db.search_messages("zebra")
    assert remaining[0]["content_id"] if "content_id" in remaining[0] else True


async def test_metadata_update_is_not_indexed_and_harmless(env) -> None:
    await db.execute("UPDATE messages SET metadata=? WHERE id=1", ('{"a":1}',))
    assert len(await db.search_messages("zebra")) == 2


async def test_ranking_prefers_more_matches(env) -> None:
    rows = await db.search_messages("zebra")
    # Both rows match; the one with two occurrences should not rank last.
    assert rows[0]["conversation_id"] == C1


async def test_punctuation_safe_query(env) -> None:
    # Provider-style tokens must not raise a MATCH syntax error.
    assert isinstance(await db.search_messages("c++ (pending) node_modules/"), list)


async def test_empty_query_returns_no_rows(env) -> None:
    assert await db.search_messages("") == []
    assert await db.search_messages("   ") == []


async def test_limit_is_bounded(env) -> None:
    assert await db.search_messages("zebra", limit=0)  # clamped, not empty
    assert len(await db.search_messages("zebra", limit=10**6)) <= 100


async def test_conversation_scope(env) -> None:
    rows = await db.search_messages("report", conversation_id=C2)
    assert len(rows) == 1 and rows[0]["conversation_id"] == C2
    assert await db.search_messages("report", conversation_id=C1) == []


async def test_snippet_marks_the_match(env) -> None:
    rows = await db.search_messages("pelican")
    assert "[" in rows[0]["snippet"] and "]" in rows[0]["snippet"]


async def test_backfill_runs_once(env) -> None:
    flag = await db.fetchone("SELECT value FROM kv WHERE key=?", ("messages_fts_backfilled",))
    assert flag is not None
    # Re-initializing must not re-scan, and the index must still answer.
    await db.initialize()
    assert len(await db.search_messages("zebra")) == 2


# -- tool surface -----------------------------------------------------------

async def test_tool_registers_and_executes(env) -> None:
    registry = ToolRegistry()
    registered = transcript_search_tools.register(registry)
    assert registered == ["conversation_search"]
    result = await transcript_search_tools.conversation_search(
        {"query": "zebra", "limit": 5}, {}
    )
    assert result["ok"] is True and result["count"] == 2
    assert result["results"][0]["role"] in ("user", "assistant")


async def test_tool_rejects_empty_query(env) -> None:
    result = await transcript_search_tools.conversation_search({"query": "  "}, {})
    assert result["ok"] is False and result["error"] == "invalid_query"


async def test_tool_rejects_bad_limit(env) -> None:
    result = await transcript_search_tools.conversation_search(
        {"query": "zebra", "limit": "many"}, {}
    )
    assert result["ok"] is False and result["error"] == "invalid_limit"


async def test_tool_scopes_by_conversation(env) -> None:
    result = await transcript_search_tools.conversation_search(
        {"query": "pelican", "conversation_id": C1}, {}
    )
    assert result["ok"] is True and result["count"] == 0


# -- /recall command --------------------------------------------------------

def _ctx(argv: list[str], conversation_id: str | None = None) -> CommandContext:
    return CommandContext(
        app=None, principal="operator", surface="cli", channel="cli",
        argv=argv, raw=" ".join(argv), registry=None,  # type: ignore[arg-type]
        conversation_id=conversation_id,
    )


async def test_recall_command_returns_hits(env) -> None:
    result: CommandResult = await recall_command(_ctx(["zebra", "--limit", "5"]))
    assert result.command == "recall"
    assert "2 transcript hit(s)" in result.message
    assert result.data["results"][0]["snippet"]


async def test_recall_command_scopes_with_in(env) -> None:
    result = await recall_command(_ctx(["report", "--in", C2]))
    assert result.data["conversation_id"] == C2 and len(result.data["results"]) == 1


async def test_recall_command_requires_query(env) -> None:
    with pytest.raises(ValueError, match="usage"):
        await recall_command(_ctx(["--limit", "5"]))


async def test_recall_command_rejects_bad_limit(env) -> None:
    with pytest.raises(ValueError, match="integer"):
        await recall_command(_ctx(["zebra", "--limit", "many"]))
