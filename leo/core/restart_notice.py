"""Tell the operator when a requested restart has actually come back.

`/restart` replies before it dies ("back in a few seconds"), which is honest but
incomplete: from the chat there is no way to tell a clean restart from a crash
loop that never returns. The command therefore leaves a short-lived marker and
the next boot answers it:

    ♻ Gateway restarted successfully. Your session continues.

A cold start with no marker says nothing — booting is not news.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .. import db

_LOG = logging.getLogger(__name__)

RESTART_MARKER_KEY = "restart:pending"
LAST_BOOT_KEY = "runtime:last_boot"
RESTART_ANNOUNCEMENT = "♻ Gateway restarted successfully. Your session continues."
# Long enough for a slow stop + start, short enough that a marker left behind by
# a crashed boot cannot announce itself hours later.
RESTART_MARKER_TTL = timedelta(minutes=15)
# A boot this soon after the previous one is a restart, not a cold start: the
# operator asked, systemd corrected a crash, or a deploy bounced the unit.
RESTART_WINDOW = timedelta(minutes=15)
# A boot this soon after the previous one is a crash loop, not a restart the
# operator asked for: one notice is enough.
CRASH_LOOP_FLOOR = timedelta(seconds=60)


async def mark_restart_pending(
    channel: str, subject: str, *, units: list[str] | None = None, at: str | None = None
) -> None:
    """Remember who asked for the restart, so the next boot can answer them.

    ``at`` keeps the original request time when a claim is put back after a
    failed send, so the freshness window measures the restart, not the retry.
    """
    if not channel or not subject:
        return
    payload = {
        "channel": str(channel),
        "subject": str(subject),
        "units": list(units or []),
        "at": at or datetime.now(timezone.utc).isoformat(),
    }
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (RESTART_MARKER_KEY, json.dumps(payload), datetime.now(timezone.utc).isoformat()),
    )


async def _read_marker() -> dict[str, Any] | None:
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (RESTART_MARKER_KEY,))
    if row is None:
        return None
    try:
        payload = json.loads(str(row["value"]))
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


async def _take_marker(expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Claim and clear the marker in one step: one boot, one announcement.

    Two processes share this database (the agent and the WhatsApp serve loop), so
    a plain read-then-delete would let both announce. Deleting only the exact
    value that was read makes the claim atomic: the loser's DELETE matches no
    row and it stays quiet.
    """
    payload = await _read_marker()
    if payload is None or (expected is not None and payload != expected):
        return None
    cursor = await db.execute(
        "DELETE FROM kv WHERE key=? AND value=?",
        (RESTART_MARKER_KEY, json.dumps(payload)),
    )
    if cursor.rowcount != 1:
        return None
    return payload


async def _restore_marker(payload: dict[str, Any]) -> None:
    """Put a claim back after a failed send, so a later boot can still try.

    The TTL bounds how long that offer stands: a marker nobody could deliver
    must not announce a restart an hour after the fact.
    """
    if not _is_fresh(payload):
        return
    await mark_restart_pending(
        str(payload.get("channel") or ""),
        str(payload.get("subject") or ""),
        units=list(payload.get("units") or []),
        at=str(payload.get("at") or "") or None,
    )


def _is_fresh(payload: dict[str, Any]) -> bool:
    try:
        asked_at = datetime.fromisoformat(str(payload.get("at")))
    except (TypeError, ValueError):
        return True  # no usable timestamp: the marker itself is the intent
    if asked_at.tzinfo is None:
        asked_at = asked_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - asked_at <= RESTART_MARKER_TTL


async def _seconds_since_previous_boot() -> float | None:
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (LAST_BOOT_KEY,))
    if row is None:
        return None
    try:
        previous = datetime.fromisoformat(str(row["value"]))
    except (TypeError, ValueError):
        return None
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - previous).total_seconds()


async def _previous_boot_was_recent() -> bool:
    age = await _seconds_since_previous_boot()
    return age is not None and age <= RESTART_WINDOW.total_seconds()


async def record_boot() -> None:
    """Stamp this boot, so the next one can tell a restart from a cold start."""
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (LAST_BOOT_KEY, now, now),
    )


def _adapters(app: Any) -> dict[str, Any]:
    """The channel adapters this process actually registered."""
    return getattr(getattr(app, "gateway", None), "adapters", {}) or {}


def _configured_target(app: Any) -> tuple[str, str] | None:
    """The operator's own notification address, when configured and enabled.

    Resolves the same ``security.notify`` block approval notifications use, so
    the setting stops being one that nothing reads.
    """
    settings = getattr(app, "settings", None)
    cfg = getattr(getattr(settings, "security", None), "notify", None)
    if cfg is None or not getattr(cfg, "enabled", False):
        return None
    channel = str(getattr(cfg, "channel", "") or "").strip()
    target = str(getattr(cfg, "target", "") or "").strip()
    if not channel or not target:
        return None
    return channel, target


async def _last_chat(app: Any) -> tuple[str, str] | None:
    """Fallback target: the conversation most recently active on a live channel."""
    adapters = _adapters(app)
    if not adapters:
        return None
    placeholders = ",".join("?" for _ in adapters)
    # Task-scoped deliveries are stored with a synthetic subject
    # ("task:<id>", "correlation:...", "actor:...", see app._deliver) that is
    # not a chat address: handing it to the adapter earns "chat not found"
    # while a real chat sits right below it.
    row = await db.fetchone(
        f"SELECT channel, subject FROM conversations WHERE channel IN ({placeholders}) "
        "AND subject <> '' "
        "AND subject NOT LIKE 'task:%' "
        "AND subject NOT LIKE 'correlation:%' "
        "AND subject NOT LIKE 'actor:%' "
        "ORDER BY updated_at DESC LIMIT 1",
        tuple(adapters),
    )
    if row is None:
        return None
    return str(row["channel"] or ""), str(row["subject"] or "")


async def announce_restart_if_pending(
    app: Any, *, wait_seconds: float = 0.0, poll_seconds: float = 1.0,
    restarted: bool | None = None, previous_boot_age: float | None = None,
    ignore_boot_age: bool = False,
    only_marker_channel: str | None = None,
) -> str | None:
    """Say the restart landed, once, to the chat that asked for it.

    Booting happens before channel adapters are registered, so a boot-time call
    can arrive a moment too early. ``wait_seconds`` lets it wait for the adapter
    instead of dropping a message the operator is expecting.

    ``ignore_boot_age`` is for a process that shares the database but does not
    own the boot stamp: the WhatsApp serve loop reads a stamp the agent wrote
    seconds earlier, which would otherwise read as a crash loop. The marker's own
    TTL is what bounds a late announcement there.
    """
    payload = stored = await _read_marker()
    # The caller passes the age measured BEFORE this boot overwrote the stamp:
    # reading it here would always see "0 seconds ago" and every notice would be
    # mistaken for a crash loop. Callers that pass nothing get a fresh read.
    age = previous_boot_age if previous_boot_age is not None else await _seconds_since_previous_boot()
    if not ignore_boot_age:
        if restarted is None:
            restarted = age is not None and age <= RESTART_WINDOW.total_seconds()
        # "Tell me when it is up" applies to every start, not only to a /restart:
        # the operator restarts LEO from the shell too. The only boot that stays
        # silent is a crash loop's second start within a minute.
        if age is not None and age <= CRASH_LOOP_FLOOR.total_seconds():
            _LOG.info("boot too close to the previous one; not announcing")
            await _take_marker()
            return None
    if payload is None:
        if only_marker_channel is not None:
            # A shared-database sibling answers only the chat that asked for the
            # restart and only on its own channel; guessing a target here would
            # race the process that owns the notification settings.
            _LOG.info(
                "no restart marker for this process; nothing to announce",
                extra={"channel": only_marker_channel},
            )
            return None
        # No /restart marker (a shell restart): the operator's configured
        # notification address is the right target. Adapters register after
        # this point, so wait for the advertised channel to show up before
        # deciding; the recent-chat guess is the last resort.
        configured = _configured_target(app)
        if configured is not None:
            waited = 0.0
            while configured[0] not in _adapters(app) and waited < max(0.0, wait_seconds):
                await asyncio.sleep(max(0.05, poll_seconds))
                waited += poll_seconds
            if configured[0] in _adapters(app):
                target = configured
            else:
                target = await _last_chat(app)
        else:
            target = await _last_chat(app)
        if target is None:
            return None
        payload = {"channel": target[0], "subject": target[1], "at": datetime.now(timezone.utc).isoformat()}
    if not _is_fresh(payload):
        await _take_marker()
        _LOG.info("stale restart marker dropped")
        return None
    channel = str(payload.get("channel") or "")
    subject = str(payload.get("subject") or "")
    if only_marker_channel is not None and channel != only_marker_channel:
        return None

    def _adapter() -> Any:
        return getattr(getattr(app, "gateway", None), "adapters", {}).get(channel)

    adapter = _adapter()
    waited = 0.0
    while adapter is None and waited < max(0.0, wait_seconds):
        await asyncio.sleep(max(0.05, poll_seconds))
        waited += poll_seconds
        adapter = _adapter()
    if adapter is None or not subject:
        # Leave the marker alone: this process does not host the channel, and a
        # sibling that does may still be starting up. Only a boot that could
        # have answered gets to spend the claim.
        _LOG.info(
            "restart announcement deferred: adapter not registered here",
            extra={"channel": channel},
        )
        return None
    claimed = None
    if stored is not None:
        # Only a marker that was actually stored can be claimed. A shell restart
        # has none: the target is synthesized above and there is nothing to
        # contend for, so the notice must not be gated on a claim.
        claimed = await _take_marker(stored)
        if claimed is None:
            # Another process claimed it first; it is sending, so stay quiet.
            _LOG.info("restart announcement skipped: claimed elsewhere", extra={"channel": channel})
            return None
    # An adapter can register before its transport is ready to carry a message:
    # the WhatsApp bridge registers the whatsapp_web adapter while the session is
    # still connecting, so the first send is rejected. A few spaced attempts turn
    # "bridge rejected the request" into the notice the operator is waiting for.
    attempts = 3
    for attempt in range(1, attempts + 1):
        try:
            await adapter.send(subject, RESTART_ANNOUNCEMENT)
        except Exception as exc:  # noqa: BLE001 - a boot must never fail on courtesy
            if attempt >= attempts:
                _LOG.warning(
                    "restart announcement failed",
                    extra={"channel": channel, "error": str(exc), "attempts": attempt},
                )
                # Hand the claim back so a later boot can still tell the
                # operator the restart landed; the marker's TTL expires it if
                # nothing can deliver.
                if claimed is not None:
                    await _restore_marker(claimed)
                return None
            _LOG.info(
                "restart announcement not accepted yet; retrying",
                extra={"channel": channel, "attempt": attempt, "error": str(exc)},
            )
            await asyncio.sleep(max(0.05, poll_seconds) * 2 * attempt)
            continue
        _LOG.info("restart announced", extra={"channel": channel, "subject": subject})
        return RESTART_ANNOUNCEMENT
    return None
