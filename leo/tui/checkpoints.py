"""Non-destructive conversation checkpoints for the terminal UI.

R29 asks the TUI for ``/checkpoints``, ``/rewind`` and ``/rollback``. LEO has no
destructive transcript primitive, and this module deliberately does not add
one. A checkpoint records a *message boundary* of a conversation: the highest
``messages.id`` that existed when the operator saved it.

Rewinding is a **fork**, not a truncation:

* ``/checkpoints`` lists the saved boundaries newest first.
* ``/rewind N`` calls :func:`fork_from_checkpoint` and the REPL switches to the
  returned conversation id.
* ``/rollback`` is an alias of ``/rewind`` in the REPL.

The source conversation and every one of its messages are left untouched — the
fork creates a *new* conversation containing a copy of the transcript up to the
boundary. That makes rewind honest and safe: history is never deleted, and an
operator who changes their mind can switch back to the original conversation.

The ``conversation_checkpoints`` table is created lazily by
:func:`ensure_schema`, so this module neither edits ``leo/db.py`` nor requires a
schema migration. All user-supplied values reach SQLite as bound parameters.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from leo import db
from leo.contracts import new_id, utcnow
from leo.tui.strings import t

#: Longest label kept on a checkpoint. Labels are display text, not data.
MAX_LABEL_CHARS = 120

#: Hard ceiling on a single listing request; the REPL only ever asks for a page.
MAX_LIST_LIMIT = 200

#: A checkpoint is saved before every turn, so the table is capped per
#: conversation. The oldest boundaries are the ones no one rewinds to; keeping
#: the newest 50 bounds growth without a maintenance pass of its own.
MAX_PER_CONVERSATION = 50

#: C0/C1 control characters (including newlines and tabs) are folded to a
#: single space: a label must never smuggle terminal escape sequences or line
#: breaks into a one-line list row.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS conversation_checkpoints (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      conversation_id TEXT NOT NULL,
      upto_message_id INTEGER NOT NULL,
      label TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_checkpoints_conversation
      ON conversation_checkpoints(conversation_id, id)
    """,
)


@dataclass(frozen=True)
class Checkpoint:
    """A saved message boundary in one conversation."""

    id: int
    conversation_id: str
    upto_message_id: int
    label: str
    created_at: str


def _clean_label(label: object) -> str:
    """Fold a label to one bounded, control-free display line."""
    text = _CONTROL_CHARS.sub(" ", str(label or ""))
    text = " ".join(text.split())
    return text[:MAX_LABEL_CHARS].strip()


def _parse_metadata(value: object) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _row_to_checkpoint(row) -> Checkpoint:
    return Checkpoint(
        id=int(row["id"]),
        conversation_id=str(row["conversation_id"]),
        upto_message_id=int(row["upto_message_id"]),
        label=str(row["label"] or ""),
        created_at=str(row["created_at"]),
    )


async def ensure_schema() -> None:
    """Create the checkpoint table and index if they are not there yet.

    Every public entry point calls this first, exactly like the other modules
    that own a table. The statements are ``IF NOT EXISTS`` so repeated calls
    (and concurrent callers) are harmless.
    """
    for statement in _SCHEMA_STATEMENTS:
        await db.execute(statement)


async def save_checkpoint(
    conversation_id: str, *, label: str = ""
) -> Checkpoint | None:
    """Remember the conversation's current message boundary.

    Returns ``None`` when the conversation has no messages yet: there is no
    transcript to point at, so there is nothing to remember. The boundary is
    read and the row written in one transaction, so a concurrent appender
    cannot make the stored boundary disagree with what was observed.
    """
    await ensure_schema()
    cleaned = _clean_label(label)
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT MAX(id) AS boundary FROM messages WHERE conversation_id=?",
            (conversation_id,),
        )
        row = await cursor.fetchone()
        boundary = row["boundary"] if row is not None else None
        if boundary is None:
            return None
        boundary = int(boundary)
        created_at = utcnow()
        cursor = await conn.execute(
            "INSERT INTO conversation_checkpoints"
            "(conversation_id, upto_message_id, label, created_at) "
            "VALUES(?,?,?,?)",
            (conversation_id, boundary, cleaned, created_at),
        )
        checkpoint_id = int(cursor.lastrowid)
        # Bound the table here rather than waiting for a maintenance pass: the
        # REPL snapshots every turn, and the oldest boundaries are the least
        # useful. This never touches messages, only checkpoint rows.
        await conn.execute(
            "DELETE FROM conversation_checkpoints WHERE conversation_id=? AND id NOT IN ("
            "  SELECT id FROM conversation_checkpoints WHERE conversation_id=? "
            "  ORDER BY id DESC LIMIT ?"
            ")",
            (conversation_id, conversation_id, MAX_PER_CONVERSATION),
        )
    return Checkpoint(
        id=checkpoint_id,
        conversation_id=conversation_id,
        upto_message_id=boundary,
        label=cleaned,
        created_at=created_at,
    )


async def list_checkpoints(
    conversation_id: str, *, limit: int = 20
) -> list[Checkpoint]:
    """Return this conversation's checkpoints, newest first.

    ``limit`` is clamped to a sane positive range. Stable 1..N numbering for
    display is the REPL's job; the dataclass ``id`` is a durable row id and must
    not be shown as the rewind number.
    """
    await ensure_schema()
    bounded = max(1, min(int(limit), MAX_LIST_LIMIT))
    rows = await db.fetchall(
        "SELECT id, conversation_id, upto_message_id, label, created_at "
        "FROM conversation_checkpoints WHERE conversation_id=? "
        "ORDER BY id DESC LIMIT ?",
        (conversation_id, bounded),
    )
    return [_row_to_checkpoint(row) for row in rows]


async def fork_from_checkpoint(
    conversation_id: str, boundary: int, *, label: str | None = None
) -> str | None:
    """Fork a new conversation containing messages up to ``boundary``.

    The source conversation is never modified. The fork inherits the source's
    ``channel``/``subject``/``metadata`` (annotated with ``forked_from`` and
    ``forked_at``) and gets a fresh conversation id. Messages with
    ``id <= boundary`` are copied in transcript order, preserving role,
    content, metadata and ``created_at``.

    Returns the new conversation id, or ``None`` when the conversation is
    unknown or ``boundary`` is not one of its message ids. The whole operation
    is one write transaction, so a fork never exposes a half-copied transcript.
    """
    try:
        boundary = int(boundary)
    except (TypeError, ValueError):
        return None
    if boundary <= 0:
        return None

    await ensure_schema()
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT channel, subject, metadata FROM conversations WHERE id=?",
            (conversation_id,),
        )
        source = await cursor.fetchone()
        if source is None:
            return None

        # The boundary must be a real message of *this* conversation; a row id
        # from elsewhere is not a checkpoint of this transcript.
        cursor = await conn.execute(
            "SELECT 1 FROM messages WHERE conversation_id=? AND id=? LIMIT 1",
            (conversation_id, boundary),
        )
        if await cursor.fetchone() is None:
            return None

        metadata = _parse_metadata(source["metadata"])
        metadata["forked_from"] = conversation_id
        metadata["forked_at"] = boundary
        if label is not None:
            metadata["fork_label"] = _clean_label(label)

        new_conversation_id = new_id("conv")
        now = utcnow()
        await conn.execute(
            "INSERT INTO conversations"
            "(id, channel, subject, created_at, updated_at, metadata) "
            "VALUES(?,?,?,?,?,?)",
            (
                new_conversation_id,
                source["channel"],
                source["subject"],
                now,
                now,
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
        await conn.execute(
            "INSERT INTO messages"
            "(conversation_id, role, content, metadata, created_at) "
            "SELECT ?, role, content, metadata, created_at FROM messages "
            "WHERE conversation_id=? AND id<=? ORDER BY id",
            (new_conversation_id, conversation_id, boundary),
        )
    return new_conversation_id


def format_checkpoint_row(
    checkpoint: Checkpoint, index: int, *, when: str = ""
) -> str:
    """One list row: ``"3. 2m ago  label"``.

    ``when`` is an already-formatted relative age supplied by the REPL. When it
    is empty the checkpoint's stored timestamp is shown instead.
    """
    return t(
        "checkpoint.row",
        index=int(index),
        when=when or checkpoint.created_at,
        label=checkpoint.label,
    )
