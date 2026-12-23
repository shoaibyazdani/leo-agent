"""Conversation look-back (issue #424).

After a conversation has been quiet for a configurable idle period, one
bounded, opt-in review pass looks back at its recent turns. Silence is
the default outcome: most look-backs do nothing visible. A concrete
carry-forward is either prepared silently (a tracked goal) or, rarely,
sent as one short message to the same chat inside the allowed window.

State is durable (kv), so a restart during the idle period neither loses
nor duplicates a look-back: each quiet period is keyed by the
conversation's ``updated_at`` and claimed before review. A new message
moves ``updated_at`` and therefore resets the idle clock. A claim left
without an outcome by a crash is retried once it goes stale; the send
idempotency key and the seen reservation keep that from double-sending.

The scan runs at most once a minute however often the scheduler ticks,
and pages past already-claimed conversations so old chats cannot starve
newer ones. A message held for the allowed window (or the shared daily
cap) is cached as a pending item and re-checked without re-reviewing
the conversation on every tick.

The look-back performs no outward action beyond that one labelled
message to the conversation's own chat (forum topic included); anything
asked for in reply goes through the ordinary approval path. Dedup and
the daily message cap are shared with the proactive look (#417): an
open thread prepared here as a goal records the fingerprints the
proactive look would compute for that goal, so the two never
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
from .judgment import load_preferences, record_raised, sanitize_user_text
from .logging import get_logger
from .proactive_look import (
    _parse_clock,
    _parse_dt,
    _zone,
    goal_fingerprints,
    in_allowed_window,
)

_LOG = get_logger("lookback")

_KV_PREFIX = "lookback:"
_PROACTIVE_KV_PREFIX = "proactive_look:"
_SEEN_RETENTION_DAYS = 30
_SEND_MAX_ATTEMPTS = 3
_SEND_RETRY_MINUTES = 15
# Review at most this many recent turns; older history is not re-read.
_MAX_TURNS = 20
# The scheduler ticks every second by default; scanning that often would
# re-read state and conversations for no benefit. One scan a minute is
# plenty against an idle period measured in tens of minutes.
_SCAN_INTERVAL = timedelta(seconds=60)
# Candidates considered per scan; claimed conversations are paged past,
# so a backlog drains over successive scans instead of starving.
_MAX_CANDIDATES = 50
# A claim with no outcome older than this is treated as crashed and
# retried rather than losing the quiet period entirely.
_CLAIM_STALE_AFTER = timedelta(minutes=5)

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
# A later turn saying the thing got done supersedes an earlier signal:
# resurrecting a resolved thread is the opposite of silence-biased.
_RESOLVED = re.compile(
    r"\b(done|completed|finished|sorted|handled|resolved|all set|"
    r"taken care of|no longer needed|never mind|forget (it|that)|"
    r"cancel that|wrapped up|closed out|already (did|sent|done))\b",
    re.IGNORECASE)
# "not done yet" / "haven't finished" state the opposite of resolution;
# strip those phrases before looking for a resolution.
_NEGATED_RESOLUTION = re.compile(
    r"\b(not|isn'?t|aren'?t|wasn'?t|haven'?t|hasn'?t|didn'?t|never)\s+"
    r"(done|finished|completed|sorted|handled|resolved)\b(\s+yet)?",
    re.IGNORECASE)
# Resolution stated in the same turn as the signal ("remind me to X —
# actually, never mind"). Deliberately narrower than _RESOLVED so
# "remind me when it's done" still counts as a follow-up request.
_SELF_RESOLVED = re.compile(
    r"\b(never mind|forget (it|that)|no longer needed|already done|"
    r"that'?s done|all done|cancel that)\b", re.IGNORECASE)


@dataclass(frozen=True)
class CarryForward:
    kind: str  # "offer" | "reminder" | "open"
    title: str
    score: int

    @property
    def fingerprint(self) -> str:
        body = f"lookback\n{self.kind}\n{self.title}"
        return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()[:24]

    def to_pending(self) -> dict[str, Any]:
        return {"kind": self.kind, "title": self.title, "score": self.score}

    @classmethod
    def from_pending(cls, raw: Any) -> "CarryForward | None":
        if not isinstance(raw, dict):
            return None
        kind = str(raw.get("kind") or "")
        title = str(raw.get("title") or "")
        if kind not in ("offer", "reminder", "open") or not title:
            return None
        try:
            score = int(raw.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        return cls(kind=kind, title=title, score=score)


def _clean(text: Any, limit: int = 160) -> str:
    return " ".join(str(text or "").split())[:limit]


def _is_resolution(content: str) -> bool:
    return bool(_RESOLVED.search(_NEGATED_RESOLUTION.sub(" ", content)))


def _superseded(messages: list[dict[str, Any]], index: int) -> bool:
    """True when a turn after ``index`` says the thread was resolved."""
    return any(
        _is_resolution(str(message.get("content") or ""))
        for message in messages[index + 1:]
    )


def find_carry_forward(messages: list[dict[str, Any]]) -> CarryForward | None:
    """Highest-value carry-forward in recent turns, or None (silence).

    ``messages`` are oldest-first dicts with ``role``/``content``. Only
    the tail matters: an offer counts only when it is in the last
    assistant turn with no user reply after it. A reminder counts only
    from a user turn, and any signal a later turn resolves (done,
    sorted, never mind) is dropped instead of resurrected.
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
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if str(message.get("role")) != "user":
            continue  # only the operator asks to be reminded
        content = str(message.get("content") or "")
        if not _REMIND.search(content) or _SELF_RESOLVED.search(content):
            continue
        if _superseded(messages, index):
            continue
        return CarryForward(
            kind="reminder",
            title=f"Follow-up from our chat: {_clean(content)}",
            score=85,
        )
    for index in range(len(messages) - 1, -1, -1):
        content = str(messages[index].get("content") or "")
        if not _OPEN.search(content) or _SELF_RESOLVED.search(content):
            continue
        if _superseded(messages, index):
            continue
        return CarryForward(
            kind="open",
            title=f"Open thread: {_clean(content)}",
            score=55,
        )
    return None


def render_message(item: CarryForward) -> str:
    """One short natural message; no commands, menus or internal ids."""
    title = sanitize_user_text(item.title)
    for prefix in ("Unanswered offer: ", "Follow-up from our chat: ",
                   "Open thread: "):
        if title.startswith(prefix):
            title = title[len(prefix):]
            break
    return sanitize_user_text(
        f"Coming back to our chat: {title} "
        "Tell me how you'd like to handle it, or leave it with me.")


def _destination(subject: str) -> tuple[str, str | None]:
    """Split a conversation subject into (chat, forum topic or None).

    Topic conversations carry ``<chat>:topic:<id>`` as their subject;
    delivery must address the topic, not the group root.
    """
    base, sep, thread = subject.partition(":topic:")
    return base.strip(), (thread.strip() or None) if sep else None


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
        judge: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.settings = settings
        self._send = send
        self._judge = judge
        self._last_scan_at: datetime | None = None

    @property
    def config(self) -> Any:
        return getattr(self.settings.automation, "lookback", None)

    # -- operator controls (kv overrides; effective on the next scan) -----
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
            return {"ran": False, "reason": "disabled", "reviewed": 0,
                    "sent": 0, "prepared": 0}
        # Throttle the scan itself: the scheduler ticks far more often
        # than a look-back can become due. The enabled check above runs
        # first so /lookback off still lands on the next tick.
        if (self._last_scan_at is not None
                and timedelta(0) <= moment - self._last_scan_at < _SCAN_INTERVAL):
            return {"ran": False, "reason": "throttled", "reviewed": 0,
                    "sent": 0, "prepared": 0}
        self._last_scan_at = moment

        zone = _zone(getattr(cfg, "timezone", None))
        idle = timedelta(minutes=_cfg_number(getattr(cfg, "idle_minutes", 45), 45))
        min_messages = int(_cfg_number(getattr(cfg, "min_messages", 4), 4))
        max_per_day = int(_cfg_number(
            getattr(cfg, "max_lookbacks_per_day", 4), 4))
        today = moment.astimezone(zone).date().isoformat()
        in_window = in_allowed_window(
            moment,
            start=_parse_clock(getattr(cfg, "window_start", None), "09:00"),
            end=_parse_clock(getattr(cfg, "window_end", None), "21:30"),
            zone=zone,
        )

        state = _json_obj(await _kv_get("state"))
        history = _json_obj(await _kv_get("history"))
        # Prune per-day history keys older than a week.
        cutoff = (moment.astimezone(zone).date() - timedelta(days=7)).isoformat()
        history = {k: v for k, v in history.items() if k >= cutoff}
        done_today = int(history.get(today, 0))

        candidates = await self._candidates(
            state, moment=moment, idle=idle, in_window=in_window, today=today)

        reviewed = sent = prepared = 0
        trivial_dirty = False

        async def write_state() -> None:
            nonlocal trivial_dirty
            trivial_dirty = False
            await _kv_set("state", json.dumps(state), now=moment)

        try:
            for row, entry, quiet_key, pending in candidates:
                conv_id = str(row["id"])
                prior_entry = dict(entry)
                if pending is None:
                    count = await db.fetchone(
                        "SELECT COUNT(*) AS n FROM (SELECT 1 FROM messages "
                        "WHERE conversation_id=? LIMIT ?)",
                        (conv_id, min_messages))
                    if int(count["n"] or 0) < min_messages:
                        # Trivial conversation: claim it durably so it is
                        # not rescanned on every scan, but spend no
                        # review on it.
                        state[conv_id] = {"looked_back_for": quiet_key,
                                          "outcome": "trivial"}
                        trivial_dirty = True
                        continue
                    if done_today >= max_per_day:
                        # Cost cap; reviews wait for tomorrow, but keep
                        # claiming trivial chats so the backlog drains.
                        continue
                    # Claim before review: a crash mid-review leaves a
                    # stale claim that is retried, not a duplicate send
                    # (seen reservation + idempotency key cover that).
                    state[conv_id] = {"looked_back_for": quiet_key,
                                      "claimed_at": moment.isoformat()}
                    await write_state()
                    done_today += 1
                    reviewed += 1
                    history[today] = done_today
                    await _kv_set("history", json.dumps(history), now=moment)
                    await _kv_set("last_lookback_at", moment.isoformat(),
                                  now=moment)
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
                        await write_state()
                        continue
                else:
                    # Held earlier and the hold has cleared: claim the
                    # quiet period and act on the cached item without
                    # re-reading the conversation. The review was
                    # counted when the item was first found.
                    item = pending
                    state[conv_id] = {
                        "looked_back_for": quiet_key,
                        "claimed_at": moment.isoformat(),
                        "held_for": quiet_key,
                        "pending": item.to_pending(),
                    }
                    await write_state()

                # Dedup shared with proactive look: never raise the same
                # item twice across the two, dismissed included. An item
                # that already exists as a goal also carries the
                # fingerprints proactive look computes for that goal.
                seen = {
                    k: v for k, v in _json_obj(
                        await _kv_get("seen", _PROACTIVE_KV_PREFIX)).items()
                    if (_parse_dt(v) or moment)
                    > moment - timedelta(days=_SEEN_RETENTION_DAYS)
                }
                dismissed = _json_obj(
                    await _kv_get("dismissed", _PROACTIVE_KV_PREFIX))
                prefs = await load_preferences()
                if "lookback" in prefs.get("muted_topics", []):
                    state[conv_id]["outcome"] = "muted topic"
                    await write_state()
                    continue
                for fp in prefs.get("dismissed", []):
                    dismissed.setdefault(str(fp), moment.isoformat())
                existing_goal = await db.fetchone(
                    "SELECT id FROM goals WHERE conversation_id=? AND text=? "
                    "AND status='active' LIMIT 1", (conv_id, item.title))
                shared_fps = (
                    goal_fingerprints(str(existing_goal["id"]), item.title)
                    if existing_goal is not None else set())
                if ({item.fingerprint} | shared_fps) & (set(seen) | set(dismissed)):
                    state[conv_id]["outcome"] = "already raised"
                    await write_state()
                    continue

                if item.kind == "open":
                    # Prepare silently: a tracked goal, no message, any
                    # hour. Record the goal's proactive fingerprints so
                    # a later stale-goal/deadline look does not raise
                    # the same item again.
                    goal_id = await self._prepare_goal(conv_id, item, moment)
                    for fingerprint in {item.fingerprint} | goal_fingerprints(
                            goal_id, item.title):
                        seen[fingerprint] = moment.isoformat()
                    await _kv_set("seen", json.dumps(seen), now=moment,
                                  prefix=_PROACTIVE_KV_PREFIX)
                    state[conv_id]["outcome"] = "prepared"
                    await write_state()
                    prepared += 1
                    continue

                # Message-worthy: only inside the allowed window.
                # Outside it, cache the item as pending; later scans
                # skip it until the window opens, with no re-review.
                if not in_window:
                    state[conv_id] = {
                        "held_for": quiet_key,
                        "held_reason": "window",
                        "pending": item.to_pending(),
                        **({"attempts": prior_entry["attempts"]}
                           if prior_entry.get("attempts") else {}),
                    }
                    await write_state()
                    continue

                # Shared daily message cap with proactive look. A cap
                # of 0 means send nothing; otherwise hold the item and
                # retry on a later day instead of losing it.
                proactive_cfg = getattr(self.settings.automation,
                                        "proactive_look", None)
                cap = int(_cfg_number(
                    getattr(proactive_cfg, "max_messages_per_day", 2), 2))
                shared = _json_obj(await _kv_get("history", _PROACTIVE_KV_PREFIX))
                if int(shared.get(today, 0)) >= cap:
                    if cap <= 0:
                        state[conv_id]["outcome"] = "daily cap"
                    else:
                        state[conv_id] = {
                            "held_for": quiet_key,
                            "held_reason": "daily_cap",
                            "held_on": today,
                            "pending": item.to_pending(),
                            **({"attempts": prior_entry["attempts"]}
                               if prior_entry.get("attempts") else {}),
                        }
                    await write_state()
                    continue

                channel = str(row["channel"] or "").strip()
                target, thread_id = _destination(str(row["subject"] or ""))
                if not channel or not target:
                    state[conv_id]["outcome"] = "no destination"
                    await write_state()
                    continue

                message = None
                if self._judge is not None:
                    decision = await self._judge(
                        [{"id": item.fingerprint, "topic": "lookback",
                          "title": item.title, "kind": item.kind,
                          "score": item.score}], prefs)
                    if not isinstance(decision, dict):
                        # Judge failure/timeout/invalid reply (None),
                        # not a verdict: stay silent now, but hold the
                        # item for a later day instead of closing this
                        # quiet period. One retry a day bounds the cost
                        # while the judge is down. Only explicit
                        # silence below is terminal.
                        state[conv_id] = {
                            "held_for": quiet_key,
                            "held_reason": "judgment_unavailable",
                            "held_on": today,
                            "pending": item.to_pending(),
                            **({"attempts": prior_entry["attempts"]}
                               if prior_entry.get("attempts") else {}),
                        }
                        await write_state()
                        continue
                    if decision.get("surface") != item.fingerprint:
                        state[conv_id]["outcome"] = "judgment: silence"
                        await write_state()
                        continue
                    message = sanitize_user_text(
                        decision.get("message")) or None

                # Reserve dedup/cap before sending (crash biases to
                # silence); a known send failure rolls back and
                # retries with backoff.
                prior_shared = dict(shared)
                reserved = {item.fingerprint} | shared_fps
                for fingerprint in reserved:
                    seen[fingerprint] = moment.isoformat()
                await _kv_set("seen", json.dumps(seen), now=moment,
                              prefix=_PROACTIVE_KV_PREFIX)
                shared[today] = int(shared.get(today, 0)) + 1
                shared["last_sent_at"] = moment.isoformat()
                await _kv_set("history", json.dumps(shared), now=moment,
                              prefix=_PROACTIVE_KV_PREFIX)
                error: str | None = None
                try:
                    result = await self._send(
                        channel, target, message or render_message(item),
                        idempotency_key=f"lookback:{conv_id}:{item.fingerprint}",
                        thread_id=thread_id,
                    )
                    if isinstance(result, dict) and result.get("success") is False:
                        error = str(result.get("error") or "gateway reported failure")
                except Exception as exc:  # noqa: BLE001 - recorded, retried
                    error = str(exc) or exc.__class__.__name__
                if error is None:
                    await record_raised(
                        topic="lookback", fingerprint=item.fingerprint,
                        channel=channel, target=target,
                        conversation_id=conv_id, source="lookback",
                        now=moment)
                    state[conv_id]["outcome"] = "sent"
                    await write_state()
                    sent += 1
                    continue
                _LOG.warning("look-back send failed (conversation %s): %s",
                             conv_id, error)
                for fingerprint in reserved:
                    seen.pop(fingerprint, None)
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
                        "held_for": quiet_key,
                        "pending": item.to_pending(),
                        "attempts": attempts,
                        "next_retry_at": (moment + timedelta(
                            minutes=_SEND_RETRY_MINUTES)).isoformat(),
                    }
                await write_state()
        finally:
            if trivial_dirty:
                await _kv_set("state", json.dumps(state), now=moment)

        return {"ran": True, "reviewed": reviewed, "sent": sent,
                "prepared": prepared}

    async def _candidates(
        self,
        state: dict[str, Any],
        *,
        moment: datetime,
        idle: timedelta,
        in_window: bool,
        today: str,
    ) -> list[tuple[Any, dict[str, Any], str, CarryForward | None]]:
        """Quiet conversations due a look-back, oldest first.

        Pages past conversations whose quiet period is already claimed,
        held, or waiting out a retry, so a backlog of old chats cannot
        fill every scan and starve a recently-quiet one.
        """
        out: list[tuple[Any, dict[str, Any], str, CarryForward | None]] = []
        offset = 0
        while len(out) < _MAX_CANDIDATES:
            rows = await db.fetchall(
                "SELECT c.id, c.channel, c.subject, c.updated_at "
                "FROM conversations c "
                "ORDER BY c.updated_at ASC, c.id ASC LIMIT ? OFFSET ?",
                (_MAX_CANDIDATES, offset))
            if not rows:
                break
            offset += len(rows)
            stop = False
            for row in rows:
                updated = _parse_dt(row["updated_at"])
                if updated is None:
                    continue
                if moment - updated < idle:
                    # Oldest-first: everything after this is newer and
                    # therefore also still inside its idle period.
                    stop = True
                    break
                conv_id = str(row["id"])
                entry = state.get(conv_id)
                entry = entry if isinstance(entry, dict) else {}
                quiet_key = updated.astimezone(timezone.utc).isoformat()
                claimed = entry.get("looked_back_for") == quiet_key
                if claimed and entry.get("outcome"):
                    continue  # this quiet period already reviewed
                retry_at = _parse_dt(entry.get("next_retry_at"))
                if retry_at is not None and moment < retry_at:
                    continue
                pending = None
                if entry.get("held_for", entry.get("held_for_window")) == quiet_key:
                    pending = CarryForward.from_pending(entry.get("pending"))
                if pending is not None:
                    # Held items are re-checked, not re-reviewed: skip
                    # cheaply while the hold still applies.
                    if entry.get("held_reason") == "window" and not in_window:
                        continue
                    if (entry.get("held_reason") in (
                            "daily_cap", "judgment_unavailable")
                            and entry.get("held_on") == today):
                        continue
                if claimed:
                    # Claim with no outcome: a review is in flight or a
                    # crash lost it. Retry only once it goes stale.
                    claimed_at = _parse_dt(entry.get("claimed_at"))
                    if (claimed_at is not None
                            and moment - claimed_at < _CLAIM_STALE_AFTER):
                        continue
                out.append((row, entry, quiet_key, pending))
                if len(out) >= _MAX_CANDIDATES:
                    break
            if stop or len(rows) < _MAX_CANDIDATES:
                break
        return out

    async def _prepare_goal(self, conv_id: str, item: CarryForward,
                            moment: datetime) -> str:
        existing = await db.fetchone(
            "SELECT id FROM goals WHERE conversation_id=? AND text=? "
            "AND status='active' LIMIT 1", (conv_id, item.title))
        if existing is not None:
            return str(existing["id"])
        goal_id = f"lookback-{uuid.uuid4().hex[:12]}"
        stamp = moment.astimezone(timezone.utc).isoformat()
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,status,metadata,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (goal_id, conv_id, item.title,
             "active", json.dumps({"source": "lookback"}), stamp, stamp),
        )
        return goal_id


__all__ = ["CarryForward", "LookbackService", "find_carry_forward",
           "render_message"]
