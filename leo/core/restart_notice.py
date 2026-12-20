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
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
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
# Channels served by LEO's own local clients (the desktop app, the web
# dashboard, the TUI/CLI, the HTTP API). None of them has a gateway adapter to
# push a message through: the notice is written into the conversation
# transcript the client already reads.
LOCAL_CHANNELS = frozenset({"desktop", "dashboard", "web", "cli", "tui", "api", "local"})


async def mark_restart_pending(
    channel: str, subject: str, *, units: list[str] | None = None, at: str | None = None,
    conversation_id: str | None = None,
) -> None:
    """Remember who asked for the restart, so the next boot can answer them.

    ``at`` keeps the original request time when a claim is put back after a
    failed send, so the freshness window measures the restart, not the retry.
    ``conversation_id`` is the local transcript a non-adapter surface (desktop
    app, web dashboard) reads its messages from: those conversations have no
    chat address to store as the subject, so the id is what names who asked.
    """
    if not channel or (not subject and not conversation_id):
        return
    payload = {
        "channel": str(channel),
        "subject": str(subject),
        "units": list(units or []),
        "at": at or datetime.now(timezone.utc).isoformat(),
    }
    if conversation_id:
        payload["conversation_id"] = str(conversation_id)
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
        conversation_id=str(payload.get("conversation_id") or "") or None,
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
    payload = _parse_boot_value(row["value"])
    if payload is None:
        return None
    try:
        previous = datetime.fromisoformat(str(payload["started_at"]))
    except (TypeError, ValueError):
        return None
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - previous).total_seconds()


async def _previous_boot_was_recent() -> bool:
    age = await _seconds_since_previous_boot()
    return age is not None and age <= RESTART_WINDOW.total_seconds()


def build_boot_info(settings: Any = None) -> dict[str, Any]:
    """Describe this process's boot: what it loaded, and when.

    The marker is what lets the model tell a live config change from a stale
    one without calling tools: a config change is live only when this process
    started after the config file was written.
    """
    cfg_path = Path(os.getenv("LEO_CONFIG", "leo.yaml")).expanduser().resolve()
    config_mtime: str | None = None
    try:
        config_mtime = datetime.fromtimestamp(
            cfg_path.stat().st_mtime, tz=timezone.utc
        ).isoformat()
    except (OSError, ValueError):
        config_mtime = None
    models = getattr(settings, "models", None)
    return {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "config_path": str(cfg_path),
        "config_mtime": config_mtime,
        "default_model": str(getattr(models, "default", "") or ""),
    }


def _parse_boot_value(value: Any) -> dict[str, Any] | None:
    """Read a stored boot marker, old or new.

    New markers are JSON with started_at/pid/config_path/config_mtime/
    default_model. Old ones are a bare UTC ISO timestamp; those still carry
    the one field the age check needs. Anything else is not a boot marker.
    """
    if value is None:
        return None
    text = str(value)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed if parsed.get("started_at") else None
    try:
        started = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return {"started_at": started.isoformat()}


async def read_boot_info() -> dict[str, Any] | None:
    """The stored boot marker, if this database has a readable one."""
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (LAST_BOOT_KEY,))
    if row is None:
        return None
    return _parse_boot_value(row["value"])


def boot_context_line(payload: dict[str, Any] | None) -> str | None:
    """One system-context line so the model knows this process restarted.

    States the process start time, the config file it loaded and when that
    file was written, and the loaded default model — plus the rule for
    deciding whether a config change is live. Returns None when there is no
    usable boot info, so the prompt stays unchanged.
    """
    if not payload:
        return None
    started_at = str(payload.get("started_at") or "").strip()
    if not started_at:
        return None
    config_path = str(payload.get("config_path") or "").strip()
    config_mtime = str(payload.get("config_mtime") or "").strip()
    default_model = str(payload.get("default_model") or "").strip()
    try:
        pid_text = f" (PID {int(payload['pid'])})" if payload.get("pid") is not None else ""
    except (TypeError, ValueError):
        pid_text = ""
    config_text = config_path or "unknown config"
    if config_mtime:
        config_text += f", last written {config_mtime}"
    return (
        "BOOT: this process started "
        f"{started_at}{pid_text}, loaded {config_text}, "
        f"default model {default_model or 'unknown'}. "
        "A config change is live only if this process started AFTER the config file "
        "was written; if the config file was written after this process started, "
        "the change has NOT taken effect and a restart is needed to pick it up."
    )


async def record_boot(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Stamp this boot, so the next one can tell a restart from a cold start.

    The stamp is the enriched boot marker: start time, PID, the config file
    this process loaded and when it was written, and the default model. A
    caller that already built the marker (initialize) passes it in so the
    stored stamp and the in-memory copy agree; otherwise one is built here.
    Returns the stored payload.
    """
    marker = dict(payload) if payload is not None else build_boot_info()
    now = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (LAST_BOOT_KEY, json.dumps(marker), now),
    )
    return marker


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


async def _announce_in_conversation(
    app: Any, payload: dict[str, Any], channel: str, stored: dict[str, Any] | None,
) -> str | None:
    """Deliver the notice into a local conversation's transcript.

    The desktop app, the web dashboard and the TUI read the messages table
    over ``/conversations/{id}``; there is no messaging adapter to push
    through. Writing the notice as an assistant message makes it part of the
    history the client already loads, and a ``restart.announced`` event lets a
    live web dashboard refetch the transcript. That event is deliberately not
    ``chat.completed``: evolution subscribers count those as real turns, and a
    system notice has no user turn behind it.
    """
    conversation_id = str(payload.get("conversation_id") or "")
    if not conversation_id:
        # Same database, so there is no sibling that could still answer this:
        # drop the marker instead of retrying it on every boot until the TTL.
        if stored is not None:
            await _take_marker(stored)
        _LOG.info(
            "restart announcement skipped: marker names no conversation",
            extra={"channel": channel},
        )
        return None
    exists = await db.fetchone("SELECT id FROM conversations WHERE id=?", (conversation_id,))
    if exists is None:
        if stored is not None:
            await _take_marker(stored)
        _LOG.info(
            "restart announcement skipped: conversation not found",
            extra={"channel": channel, "conversation_id": conversation_id},
        )
        return None
    claimed = None
    if stored is not None:
        claimed = await _take_marker(stored)
        if claimed is None:
            _LOG.info("restart announcement skipped: claimed elsewhere", extra={"channel": channel})
            return None
    now = datetime.now(timezone.utc).isoformat()
    try:
        await db.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                conversation_id,
                "assistant",
                RESTART_ANNOUNCEMENT,
                json.dumps({
                    "provider": "system", "model": "", "run_status": "completed",
                    "tool_calls": [], "tool_calls_pending": [], "restart_notice": True,
                }, default=str),
                now,
            ),
        )
        await db.execute("UPDATE conversations SET updated_at=? WHERE id=?", (now, conversation_id))
    except Exception as exc:  # noqa: BLE001 - a boot must never fail on courtesy
        _LOG.warning(
            "restart announcement could not be written",
            extra={"channel": channel, "conversation_id": conversation_id, "error": str(exc)},
        )
        # Hand the claim back like a failed gateway send, so a later boot can
        # still tell the operator; the marker's TTL expires if nothing can.
        if claimed is not None:
            try:
                await _restore_marker(claimed)
            except Exception:  # noqa: BLE001 - restore is best effort
                _LOG.debug("restart marker restore failed", exc_info=True)
        return None
    events = getattr(app, "events", None)
    if events is not None:
        try:
            await events.emit(
                "restart.announced", conversation_id=conversation_id, channel=channel,
            )
        except Exception:  # noqa: BLE001 - the transcript row is already durable
            _LOG.debug("restart notice event failed", exc_info=True)
    _LOG.info(
        "restart announced in conversation",
        extra={"channel": channel, "conversation_id": conversation_id},
    )
    return RESTART_ANNOUNCEMENT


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
    # A forum topic is part of the destination: the notice belongs where the
    # /restart was typed, not in the group root. The subject carries it as
    # chat:topic:<id>; an explicit thread_id wins when one was stored.
    marker = ":topic:"
    thread = str(
        payload.get("thread_id")
        or (subject.split(marker, 1)[1] if marker in subject else "")
    ).strip()
    if marker in subject:
        # The adapter address is the chat, not the session key.
        subject = subject.split(marker, 1)[0]
    if only_marker_channel is not None and channel != only_marker_channel:
        return None
    if channel in LOCAL_CHANNELS:
        return await _announce_in_conversation(app, payload, channel, stored)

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
            await adapter.send(
                subject, RESTART_ANNOUNCEMENT,
                **({"thread_id": thread} if thread else {}),
            )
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
