"""Durable identity for one inbound platform update.

Every ingress path (the single-process :class:`~leo.integrations.gateway.Gateway`,
the split :class:`~leo.gateway.store.GatewayStore`, and the WhatsApp Web serve
loop) records the same ``(channel, chat, platform message id)`` key in the
``inbound_updates`` table *before* it writes a message row or starts a turn.
The table's primary key makes that claim atomic in SQLite, so a redelivery, a
provider retry, a double poll or a process restart can never execute one update
twice.

The platform id is authoritative. A chat id is part of the key because message
ids are only unique per chat (Telegram numbers them per chat), so the same id in
two chats is two different updates, not a duplicate. The update kind is part of
it too: an edit carries the original message id but is new content.

When a platform supplies no message id the identity falls back to a digest of
the stable fields. The timestamp is deliberately excluded: a redelivery is
normalized at a different instant, and including "now" made every retry look
like a new message. The cost is that an exact repeat of the same text in the
same chat - with no platform id to tell them apart - is treated as a
redelivery. Every shipped adapter supplies a message id.

Admission paths (Gateway, GatewayStore) settle the identity in the same
transaction that writes the durable message/outbox/admission row, so the outbox
owns retries. The WhatsApp Web loop has no such queue: it claims as
``processing`` before running the turn, marks the claim ``done`` afterwards and
releases it on failure, so a redelivery retries a failed message instead of
losing it. A claim left ``processing`` by a crash is taken over after
``DEFAULT_STALE_SECONDS``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .. import db
from ..contracts import utcnow

# Marks a content-derived id so it can never collide with a platform id.
AUTO_PREFIX = "auto:"
STATUS_DONE = "done"
STATUS_PROCESSING = "processing"
STATUS_RETRY = "retry"
# A WhatsApp Web turn that has not settled after this long is presumed dead
# (process crash between claim and completion) and may be taken over. It is
# above a turn's own 30-minute cap, so a slow-but-live turn is never doubled.
DEFAULT_STALE_SECONDS = 2400.0


@dataclass(frozen=True)
class InboundIdentity:
    """The idempotency key of one platform update."""

    channel: str
    chat_id: str
    message_id: str

    def as_key(self) -> tuple[str, str, str]:
        return (self.channel, self.chat_id, self.message_id)


@dataclass(frozen=True)
class InboundClaim:
    """Who owns an identity row: this delivery, or an earlier one."""

    created: bool
    admission_id: str | None = None
    outbox_id: str | None = None
    message_row_id: int | None = None


def identity(
    *,
    channel: str,
    message_id: str | None,
    chat_id: str | None = None,
    sender_id: str | None = None,
    text: str = "",
    reply_ref: str | None = None,
    attachments: Iterable[Mapping[str, Any] | str] | None = None,
    update_kind: str | None = None,
) -> InboundIdentity:
    """Build the stable identity of one inbound update.

    ``chat_id`` is the provider chat/channel id (not the mutable display name);
    ``message_id`` is the provider's own message/update id; ``update_kind``
    distinguishes a new message from an edit that reuses the same id.
    """
    surface = str(channel or "unknown")
    chat = str(chat_id or "")
    kind = str(update_kind or "").strip()
    explicit = str(message_id or "").strip()
    if explicit:
        # Telegram's edited_message keeps the original message id: without the
        # kind an edit would hit the first delivery's claim and vanish.
        keyed = f"{kind}:{explicit}" if kind else explicit
        return InboundIdentity(surface, chat, keyed)
    basis = {
        "channel": surface,
        "chat": chat,
        "sender": str(sender_id or ""),
        "text": str(text or ""),
        "reply": str(reply_ref or ""),
        "kind": kind,
        "attachments": [
            dict(item) if isinstance(item, Mapping) else {"id": str(item)}
            for item in (attachments or [])
        ],
    }
    encoded = json.dumps(basis, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]
    return InboundIdentity(surface, chat, AUTO_PREFIX + digest)


def admission_identity(
    *,
    channel: str,
    request_id: str,
    subject: str,
    payload: Mapping[str, Any] | None = None,
) -> InboundIdentity | None:
    """Identity of a split-gateway admission, or None without a platform id.

    ``request_id`` is the platform message id the transport admitted with;
    without one the payload digest remains the only identity, handled by the
    caller.
    """
    if not str(request_id or "").strip():
        return None
    body = payload if isinstance(payload, Mapping) else {}
    chat = (
        body.get("conversation_ref")
        or body.get("thread")
        or subject
        or body.get("sender_id")
        or ""
    )
    return identity(
        channel=channel,
        message_id=request_id,
        chat_id=str(chat),
        sender_id=str(body.get("sender_id") or ""),
        text=str(body.get("text") or ""),
        reply_ref=str(body.get("reply_ref") or "") or None,
        attachments=body.get("attachments") if isinstance(body.get("attachments"), list) else None,
        update_kind=str(body.get("update_kind") or "") or None,
    )


def _age_seconds(stamp: Any, *, now: datetime) -> float:
    try:
        seen = datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return float("inf")  # a corrupt stamp must not block retries forever
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    return (now - seen).total_seconds()


async def claim(
    conn: Any,
    ident: InboundIdentity,
    *,
    processing: bool = False,
    stale_after: float | None = None,
) -> InboundClaim:
    """Atomically claim ``ident`` inside an open transaction.

    Returns ``created=True`` only for the delivery that owns the row. A
    conflicting delivery gets the owner recorded by the first one, so the
    caller can point at the turn that already exists instead of starting
    another.

    ``processing=True`` is for an ingress with no durable queue behind it: the
    row is owned until it is completed or released, and a stale ``processing``
    row (a crashed run) may be taken over after ``stale_after`` seconds.
    """
    now = utcnow()
    moment = datetime.now(timezone.utc)
    key = ident.as_key()
    status = STATUS_PROCESSING if processing else STATUS_DONE
    cursor = await conn.execute(
        "INSERT INTO inbound_updates(channel,chat_id,message_id,status,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?) ON CONFLICT(channel,chat_id,message_id) DO NOTHING",
        (*key, status, now, now),
    )
    if int(getattr(cursor, "rowcount", 0) or 0) == 1:
        return InboundClaim(created=True)
    row = await (
        await conn.execute(
            "SELECT admission_id,outbox_id,message_row_id,status,updated_at "
            "FROM inbound_updates WHERE channel=? AND chat_id=? AND message_id=?",
            key,
        )
    ).fetchone()
    if row is None:  # pragma: no cover - the row was just reported as present
        return InboundClaim(created=False)
    owner = InboundClaim(
        created=False,
        admission_id=str(row[0]) if row[0] else None,
        outbox_id=str(row[1]) if row[1] else None,
        message_row_id=int(row[2]) if row[2] is not None else None,
    )
    if not processing or str(row[3] or STATUS_DONE) == STATUS_DONE:
        return owner
    if (
        str(row[3]) == STATUS_PROCESSING
        and stale_after is not None
        and _age_seconds(row[4], now=moment) < max(0.0, float(stale_after))
    ):
        return owner
    # A failed run (retry) or a stale processing claim: this delivery takes it.
    await conn.execute(
        "UPDATE inbound_updates SET status=?, updated_at=? "
        "WHERE channel=? AND chat_id=? AND message_id=?",
        (STATUS_PROCESSING, now, *key),
    )
    return InboundClaim(created=True)


async def record(
    conn: Any,
    ident: InboundIdentity,
    *,
    admission_id: str | None = None,
    outbox_id: str | None = None,
    message_row_id: int | str | None = None,
) -> None:
    """Attach the durable owner (admission/outbox/message row) to an identity."""
    fields: list[str] = []
    values: list[Any] = []
    if admission_id is not None:
        fields.append("admission_id=?")
        values.append(str(admission_id))
    if outbox_id is not None:
        fields.append("outbox_id=?")
        values.append(str(outbox_id))
    if message_row_id is not None:
        fields.append("message_row_id=?")
        values.append(int(message_row_id))
    if not fields:
        return
    values.extend((utcnow(), *ident.as_key()))
    await conn.execute(
        "UPDATE inbound_updates SET " + ", ".join([*fields, "updated_at=?"]) +
        " WHERE channel=? AND chat_id=? AND message_id=?",
        tuple(values),
    )


async def settle(conn: Any, ident: InboundIdentity, *, ok: bool) -> None:
    """Finish a ``processing`` claim: done on success, retryable on failure."""
    await conn.execute(
        "UPDATE inbound_updates SET status=?, updated_at=? "
        "WHERE channel=? AND chat_id=? AND message_id=? AND status=?",
        (
            STATUS_DONE if ok else STATUS_RETRY,
            utcnow(),
            *ident.as_key(),
            STATUS_PROCESSING,
        ),
    )


async def claim_once(ident: InboundIdentity) -> bool:
    """Claim ``ident`` in its own transaction. True for the first delivery."""
    async with db.transaction() as conn:
        return (await claim(conn, ident)).created


async def claim_for_processing(
    ident: InboundIdentity, *, stale_after: float = DEFAULT_STALE_SECONDS,
) -> bool:
    """Claim an update whose execution is not backed by a durable queue."""
    async with db.transaction() as conn:
        return (await claim(conn, ident, processing=True, stale_after=stale_after)).created


async def settle_once(ident: InboundIdentity, *, ok: bool) -> None:
    """Settle a ``processing`` claim in its own transaction."""
    async with db.transaction() as conn:
        await settle(conn, ident, ok=ok)


__all__ = [
    "AUTO_PREFIX",
    "DEFAULT_STALE_SECONDS",
    "InboundClaim",
    "InboundIdentity",
    "STATUS_DONE",
    "STATUS_PROCESSING",
    "STATUS_RETRY",
    "admission_identity",
    "claim",
    "claim_for_processing",
    "claim_once",
    "identity",
    "record",
    "settle",
    "settle_once",
]
