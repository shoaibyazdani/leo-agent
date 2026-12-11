"""Recent-conversation listing and the bare-number ``/resume`` picker (R26).

``/resume`` with no argument shows the operator a short list of recent
conversations and then arms a *bare number* pick (``3``, ``3.`` or ``#3``)
for the next line. This module owns both halves so the TUI renderer only has
to paint :class:`SessionRow` values and hand the next line to
:class:`ResumeArming`.

The listing is read-only SQL over the durable transcript (``conversations``
and ``messages``). A missing table is treated as an empty history rather than
an error: the prompt must still open on a brand-new database. Every value
comes from the database as data; previews are flattened to one line and
bounded so stored content cannot forge extra rows in the picker.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .safety import clean
from .strings import t as _t

_LOG = logging.getLogger(__name__)

#: A picker preview is one line and at most this many characters.
PREVIEW_CHARS = 80

#: Upper bound on the rows a single listing may read.
MAX_LIMIT = 100

#: The bare-number forms accepted while ``/resume`` is armed: ``3``, ``3.``,
#: ``#3`` and ``#3.`` with optional surrounding whitespace.
_PICK_RE = re.compile(r"\s*#?(\d+)\.?\s*\Z")


@dataclass(frozen=True)
class SessionRow:
    """One conversation as the resume picker needs to display it."""

    id: str
    channel: str = ""
    subject: str = ""
    updated_at: str = ""
    messages: int = 0
    preview: str = ""


def _db_module(db_module: Any) -> Any:
    """Resolve the database module lazily so importing this module is cheap."""
    if db_module is not None:
        return db_module
    from leo import db

    return db


def _one_line(value: Any, limit: int = PREVIEW_CHARS) -> str:
    """Flatten arbitrary stored text into one bounded, control-free line."""
    text = " ".join(clean(value).split())
    return text[:limit]


async def recent_conversations(
    limit: int = 10, *, db_module: Any = None
) -> list[SessionRow]:
    """Return the most recently updated conversations, newest first.

    Each row carries the channel/subject, the conversation's message count and
    a preview: the first :data:`PREVIEW_CHARS` characters of the newest *user*
    message, falling back to the subject when the conversation has no user
    message. The SQL is parameterized (the only bound value is the limit) and
    every subquery is scoped by the conversation id.

    A missing ``conversations``/``messages`` table or an uninitialized database
    yields ``[]`` instead of raising: the resume list must never take down the
    prompt.
    """
    try:
        requested = int(limit)
    except (TypeError, ValueError):
        requested = 10
    if requested <= 0:
        return []
    bounded = min(requested, MAX_LIMIT)

    sql = (
        "SELECT c.id AS id, "
        "COALESCE(c.channel, '') AS channel, "
        "COALESCE(c.subject, '') AS subject, "
        "COALESCE(c.updated_at, '') AS updated_at, "
        "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS messages, "
        "(SELECT substr(m2.content, 1, ?) FROM messages m2 "
        " WHERE m2.conversation_id = c.id AND m2.role = 'user' "
        " ORDER BY m2.id DESC LIMIT 1) AS newest_user "
        "FROM conversations c "
        "ORDER BY c.updated_at DESC "
        "LIMIT ?"
    )
    module = _db_module(db_module)
    try:
        rows = await module.fetchall(sql, (PREVIEW_CHARS, bounded))
    except (sqlite3.OperationalError, RuntimeError) as exc:
        _LOG.debug("recent conversations unavailable: %s", exc)
        return []

    result: list[SessionRow] = []
    for row in rows:
        subject = _one_line(row["subject"])
        preview = _one_line(row["newest_user"]) or subject
        try:
            count = int(row["messages"] or 0)
        except (TypeError, ValueError):
            count = 0
        result.append(
            SessionRow(
                id=str(row["id"]),
                channel=_one_line(row["channel"], 40),
                subject=subject,
                updated_at=str(row["updated_at"] or ""),
                messages=count,
                preview=preview,
            )
        )
    return result


def _coerce_datetime(value: Any) -> datetime | None:
    """Parse ISO strings and pass datetimes through; anything else is junk."""
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def format_when(value: Any, *, now: datetime | None = None) -> str:
    """Humanize a timestamp for the resume list.

    Returns ``"just now"``, ``"3m ago"``, ``"2h ago"``, ``"4d ago"`` or an
    ISO date for anything a week or older. Timestamps are treated as UTC when
    they carry no offset (the database stores UTC). Junk returns ``""`` so a
    corrupt row simply has no "when" column.
    """
    moment = _coerce_datetime(value)
    if moment is None:
        return ""
    current = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        seconds = (current - moment).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return ""
    if seconds < 60:
        return _t("resume.when.just_now")
    minutes = int(seconds // 60)
    if minutes < 60:
        return _t("resume.when.minutes_ago", minutes=minutes)
    hours = int(seconds // 3600)
    if hours < 24:
        return _t("resume.when.hours_ago", hours=hours)
    days = int(seconds // 86400)
    if days < 7:
        return _t("resume.when.days_ago", days=days)
    return moment.date().isoformat()


class ResumeArming:
    """The one-shot, bare-number pick that follows a bare ``/resume``.

    ``arm`` is called with the rows just shown. The next line is offered to
    ``feed``; only ``1``..``count`` (optionally ``3.`` or ``#3``) selects a
    row. Any other line cancels the pick and is returned to the caller as
    ordinary input (``None``), so a message typed after ``/resume`` is never
    swallowed.
    """

    def __init__(self) -> None:
        self._rows: list[SessionRow] = []
        self._armed = False

    def arm(self, rows: list[SessionRow]) -> None:
        """Arm the picker for exactly these rows (newest first)."""
        self._rows = list(rows)
        self._armed = bool(self._rows)

    def cancel(self) -> None:
        """Disarm and forget the rows."""
        self._rows = []
        self._armed = False

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def count(self) -> int:
        return len(self._rows)

    def rows(self) -> list[SessionRow]:
        """A copy of the armed rows (empty when not armed)."""
        return list(self._rows)

    def feed(self, text: str) -> SessionRow | None:
        """Consume one line while armed; return the selected row or ``None``.

        A successful pick disarms the picker. Invalid input, an out-of-range
        number, or anything that is not a bare number cancels it.
        """
        if not self._armed:
            return None
        match = _PICK_RE.match(text) if isinstance(text, str) else None
        if match is None:
            self.cancel()
            return None
        number = int(match.group(1))
        if number < 1 or number > len(self._rows):
            self.cancel()
            return None
        row = self._rows[number - 1]
        self.cancel()
        return row
