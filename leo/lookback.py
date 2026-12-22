"""Conversation look-back (issue #424).

After a conversation has been quiet for a configurable idle period, one
bounded, opt-in review pass looks back at its recent turns. Silence is
the default outcome: most look-backs do nothing visible. A concrete
carry-forward is either prepared silently (a tracked goal) or, rarely,
sent as one short message to the same chat inside the allowed window.

State is durable (kv), so a restart during the idle period neither loses
nor duplicates a look-back: each quiet period is keyed by the
conversation's ``updated_at`` and claimed before review. A new message
moves ``updated_at`` and therefore resets the idle clock.

The look-back performs no outward action beyond that one labelled
message to the conversation's own chat; anything asked for in reply goes
through the ordinary approval path. Fingerprint dedup and the daily
message cap are shared with the proactive look (#417) so the two never
double-message about the same item.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from . import db
from .logging import get_logger
from .proactive_look import _parse_clock, _parse_dt, _zone, in_allowed_window

_LOG = get_logger("lookback")

_KV_PREFIX = "lookback:"
_PROACTIVE_KV_PREFIX = "proactive_look:"
_SEEN_RETENTION_DAYS = 30
_SEND_MAX_ATTEMPTS = 3
_SEND_RETRY_MINUTES = 15
# Review at most this many recent turns; older history is not re-read.
_MAX_TURNS = 20

# Deterministic carry-forward signals in recent turns. An unanswered
# offer or an explicit reminder request is message-worthy; an open
# to-do/next-step is prepared silently as a tracked goal instead.
_OFFER = re.compile(
    r"\b(want me to|shall i|should i|would you like me to|"
    r"i can .{0,60}\bif you|say the word|just say)\b", re.IGNORECASE)
_REMIND = re.compile(
    r"\b(remind me|remember to|don'?t forget|follow up (on|with)|"
    r"check back|get back to (me|this))\b", re.IGNORECASE)
_OPEN = re.compile(
    r"\b(todo|to-do|next step|still need|still pending|not done yet|"
    r"left to do|remaining)\b", re.IGNORECASE)


@dataclass(frozen=True)
class CarryForward:
    kind: str  # "offer" | "reminder" | "open"
    title: str
    score: int

    @property
    def fingerprint(self) -> str:
        body = f"lookback\n{self.kind}\n{self.title}"
        return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()[:24]


def _clean(text: Any, limit: int = 160) -> str:
    return " ".join(str(text or "").split())[:limit]


def find_carry_forward(messages: list[dict[str, Any]]) -> CarryForward | None:
    """Highest-value carry-forward in recent turns, or None (silence).

    ``messages`` are oldest-first dicts with ``role``/``content``. Only
    the tail matters: an offer counts only when it is in the last
    assistant turn with no user reply after it.
    """
    if not messages:
        return None
    last = messages[-1]
    if str(last.get("role")) == "assistant":
        content = str(last.get("content") or "")
        if _OFFER.search(content):
            return CarryForward(
                kind="offer",
                title=f"Unanswered offer: {_clean(content)}",
                score=80,
            )
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if _REMIND.search(content):
            return CarryForward(
                kind="reminder",
                title=f"Follow-up from our chat: {_clean(content)}",
                score=85,
            )
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if _OPEN.search(content):
            return CarryForward(
                kind="open",
                title=f"Open thread: {_clean(content)}",
                score=55,
            )
    return None


def render_message(item: CarryForward) -> str:
    return (
        "Look-back — I reviewed our recent chat and one thing is worth "
        "carrying forward.\n\n"
        f"{item.title}\n\n"
        "Reply with what you'd like me to do, or ignore this and I won't "
        "raise it again unchanged. (/lookback off stops look-backs.)"
    )


async def _kv_get(key: str, prefix: str = _KV_PREFIX) -> str | None:
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (prefix + key,))
    return str(row["value"]) if row is not None else None


async def _kv_set(key: str, value: str, *, now: datetime,
                  prefix: str = _KV_PREFIX) -> None:
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        "updated_at=excluded.updated_at",
        (prefix + key, value, now.astimezone(timezone.utc).isoformat()),
    )


def _json_obj(raw: str | None) -> dict[str, Any]:
    try:
        loaded = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _cfg_number(value: Any, fallback: float) -> float:
    return fallback if value is None else float(value)


class LookbackService:
    """One opt-in look-back per quiet period per conversation."""

    def __init__(
        self,
        settings: Any,
        send: Callable[..., Awaitable[Any]],
    ) -> None:
        self.settings = settings
        self._send = send

    @property
    def config(self) -> Any:
        return getattr(self.settings.automation, "lookback", None)

    # -- operator controls (kv overrides; effective on the next tick) -----
    async def set_enabled(self, enabled: bool, *, now: datetime | None = None) -> None:
        await _kv_set("enabled", "1" if enabled else "0",
                      now=now or datetime.now(timezone.utc))

    async def _enabled(self) -> bool:
        override = await _kv_get("enabled")
        if override is not None:
            return override == "1"
        return bool(getattr(self.config, "enabled", False))

    async def status(self) -> dict[str, Any]:
        cfg = self.config
        state = _json_obj(await _kv_get("state"))
        return {
            "configured_enabled": bool(getattr(cfg, "enabled", False)),
            "enabled": await self._enabled(),
            "idle_minutes": _cfg_number(getattr(cfg, "idle_minutes", 45), 45),
            "timezone": getattr(cfg, "timezone", None),
            "window": [getattr(cfg, "window_start", None),
                       getattr(cfg, "window_end", None)],
            "min_messages": int(_cfg_number(getattr(cfg, "min_messages", 4), 4)),
            "max_lookbacks_per_day": int(_cfg_number(
                getattr(cfg, "max_lookbacks_per_day", 4), 4)),
            "tracked_conversations": len(state),
            "last_lookback_at": await _kv_get("last_lookback_at"),
        }

    async def maybe_run(self, now: datetime | None = None) -> dict[str, Any]:
        """Review every conversation quiet past the idle period, once each."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        cfg = self.config
        if cfg is None or not await self._enabled():
            return {"ran": False, "reason": "disabled"}

        zone = _zone(getattr(cfg, "timezone", None))
        idle = timedelta(minutes=_cfg_number(getattr(cfg, "idle_minutes", 45), 45))
        min_messages = int(_cfg_number(getattr(cfg, "min_messages", 4), 4))
        max_per_day = int(_cfg_number(
            getattr(cfg, "max_lookbacks_per_day", 4), 4))
        today = moment.astimezone(zone).date().isoformat()

        state = _json_obj(await _kv_get("state"))
        history = _json_obj(await _kv_get("history"))
        done_today = int(history.get(today, 0))

        rows = await db.fetchall(
            "SELECT c.id, c.channel, c.subject, c.updated_at, "
            "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id=c.id) "
            "AS message_count FROM conversations c "
            "ORDER BY c.updated_at ASC LIMIT 50"
        )
        reviewed = sent = prepared = 0
        for row in rows:
            conv_id = str(row["id"])
            updated = _parse_dt(row["updated_at"])
            if updated is None or moment - updated < idle:
                continue  # still active, or idle clock reset by a new message
            entry = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}
            quiet_key = updated.astimezone(timezone.utc).isoformat()
            if entry.get("looked_back_for") == quiet_key:
                continue  # this quiet period already reviewed (restart-safe)
            retry_at = _parse_dt(entry.get("next_retry_at"))
            if retry_at is not None and moment < retry_at:
                continue
            if int(row["message_count"] or 0) < min_messages:
                # Trivial conversation: claim it so it is not rescanned
                # every tick, but spend no review on it.
                state[conv_id] = {"looked_back_for": quiet_key,
                                  "outcome": "trivial"}
                continue
            if done_today >= max_per_day:
                break  # cost cap; remaining quiet chats wait for tomorrow
            # Claim before review: a crash/restart mid-review biases to
            # silence for this quiet period rather than a duplicate.
            prior_entry = dict(entry)
            state[conv_id] = {"looked_back_for": quiet_key,
                              "claimed_at": moment.isoformat()}
            await _kv_set("state", json.dumps(state), now=moment)
            done_today += 1
            reviewed += 1
            history[today] = done_today
            await _kv_set("history", json.dumps(history), now=moment)
            await _kv_set("last_lookback_at", moment.isoformat(), now=moment)

            messages = [
                {"role": r["role"], "content": r["content"]}
                for r in reversed(await db.fetchall(
                    "SELECT role, content FROM messages "
                    "WHERE conversation_id=? ORDER BY id DESC LIMIT ?",
                    (conv_id, _MAX_TURNS)))
            ]
            item = find_carry_forward(messages)
            if item is None:
                state[conv_id]["outcome"] = "silence"
                await _kv_set("state", json.dumps(state), now=moment)
                continue

            # Dedup shared with proactive look: never raise the same
            # item twice across the two, dismissed included.
            seen = {
                k: v for k, v in _json_obj(
                    await _kv_get("seen", _PROACTIVE_KV_PREFIX)).items()
                if (_parse_dt(v) or moment)
                > moment - timedelta(days=_SEEN_RETENTION_DAYS)
            }
            dismissed = _json_obj(await _kv_get("dismissed", _PROACTIVE_KV_PREFIX))
            if item.fingerprint in seen or item.fingerprint in dismissed:
                state[conv_id]["outcome"] = "already raised"
                await _kv_set("state", json.dumps(state), now=moment)
                continue

            if item.kind == "open":
                # Prepare silently: a tracked goal, no message, any hour.
                await self._prepare_goal(conv_id, item, moment)
                seen[item.fingerprint] = moment.isoformat()
                await _kv_set("seen", json.dumps(seen), now=moment,
                              prefix=_PROACTIVE_KV_PREFIX)
                state[conv_id]["outcome"] = "prepared"
                await _kv_set("state", json.dumps(state), now=moment)
                prepared += 1
                continue

            # Message-worthy: only inside the allowed window. Outside
            # it, hold the claim open for a later tick in-window.
            if not in_allowed_window(
                moment,
                start=_parse_clock(getattr(cfg, "window_start", None), "09:00"),
                end=_parse_clock(getattr(cfg, "window_end", None), "21:30"),
                zone=zone,
            ):
                state[conv_id] = {**prior_entry, "held_for_window": quiet_key}
                await _kv_set("state", json.dumps(state), now=moment)
                done_today -= 1
                history[today] = done_today
                await _kv_set("history", json.dumps(history), now=moment)
                continue

            # Shared daily message cap with proactive look.
            proactive_cfg = getattr(self.settings.automation,
                                    "proactive_look", None)
            cap = int(_cfg_number(
                getattr(proactive_cfg, "max_messages_per_day", 2), 2))
            shared = _json_obj(await _kv_get("history", _PROACTIVE_KV_PREFIX))
            if int(shared.get(today, 0)) >= cap:
                state[conv_id]["outcome"] = "daily cap"
                await _kv_set("state", json.dumps(state), now=moment)
                continue

            channel = str(row["channel"] or "").strip()
            subject = str(row["subject"] or "").strip()
            target = subject.split(":topic:")[0] if subject else ""
            if not channel or not target:
                state[conv_id]["outcome"] = "no destination"
                await _kv_set("state", json.dumps(state), now=moment)
                continue

            # Reserve dedup/cap before sending (crash biases to silence);
            # a known send failure rolls back and retries with backoff.
            prior_shared = dict(shared)
            seen[item.fingerprint] = moment.isoformat()
            await _kv_set("seen", json.dumps(seen), now=moment,
                          prefix=_PROACTIVE_KV_PREFIX)
            shared[today] = int(shared.get(today, 0)) + 1
            shared["last_sent_at"] = moment.isoformat()
            await _kv_set("history", json.dumps(shared), now=moment,
                          prefix=_PROACTIVE_KV_PREFIX)
            error: str | None = None
            try:
                result = await self._send(
                    channel, target, render_message(item),
                    idempotency_key=f"lookback:{conv_id}:{item.fingerprint}",
                )
                if isinstance(result, dict) and result.get("success") is False:
                    error = str(result.get("error") or "gateway reported failure")
            except Exception as exc:  # noqa: BLE001 - recorded, retried
                error = str(exc) or exc.__class__.__name__
            if error is None:
                state[conv_id]["outcome"] = "sent"
                await _kv_set("state", json.dumps(state), now=moment)
                sent += 1
                continue
            _LOG.warning("look-back send failed (conversation %s): %s",
                         conv_id, error)
            seen.pop(item.fingerprint, None)
            await _kv_set("seen", json.dumps(seen), now=moment,
                          prefix=_PROACTIVE_KV_PREFIX)
            await _kv_set("history", json.dumps(prior_shared), now=moment,
                          prefix=_PROACTIVE_KV_PREFIX)
            attempts = int(prior_entry.get("attempts", 0)) + 1
            if attempts >= _SEND_MAX_ATTEMPTS:
                state[conv_id] = {"looked_back_for": quiet_key,
                                  "outcome": "send failed"}
            else:
                state[conv_id] = {
                    **prior_entry,
                    "attempts": attempts,
                    "next_retry_at": (moment + timedelta(
                        minutes=_SEND_RETRY_MINUTES)).isoformat(),
                }
            await _kv_set("state", json.dumps(state), now=moment)

        return {"ran": True, "reviewed": reviewed, "sent": sent,
                "prepared": prepared}

    async def _prepare_goal(self, conv_id: str, item: CarryForward,
                            moment: datetime) -> None:
        existing = await db.fetchone(
            "SELECT id FROM goals WHERE conversation_id=? AND text=? "
            "AND status='active' LIMIT 1", (conv_id, item.title))
        if existing is not None:
            return
        stamp = moment.astimezone(timezone.utc).isoformat()
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,status,metadata,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (f"lookback-{uuid.uuid4().hex[:12]}", conv_id, item.title,
             "active", json.dumps({"source": "lookback"}), stamp, stamp),
        )


__all__ = ["CarryForward", "LookbackService", "find_carry_forward",
           "render_message"]
