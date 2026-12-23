"""Judgment-driven proactive look (issue #417).

A bounded, opt-in periodic review over LEO's own durable state — pending
approvals, goal deadlines, stale goals and recently failed/blocked tasks.
It messages the operator at most once per look, only inside the configured
allowed window, only when a candidate clears the worth-it bar, and never
re-raises the same unchanged item. Silence is the default outcome.

The look itself performs no outward action: it only sends one labelled
message to the operator's own configured channel. Anything the operator
then asks for goes through the ordinary approval path. Inputs are limited
to state LEO already holds; no new source is read.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any, Awaitable, Callable

from . import db
from .judgment import consume_natural_reply, load_preferences, record_raised, sanitize_user_text
from .logging import get_logger

_LOG = get_logger("proactive_look")

TOPICS = ("approvals", "deadlines", "stale_goals", "failures")
_KV_PREFIX = "proactive_look:"
# A candidate must clear this bar; routine/stale items score below it.
WORTH_IT_SCORE = 50
_SEEN_RETENTION_DAYS = 30
# Approvals are already mirrored by the approval notifier when they appear;
# only re-surface one that has waited past this tier (the existing 4h tier).
_APPROVAL_MIN_AGE_HOURS = 4.0
# A failed send is retried within the same slot after a backoff, a bounded
# number of times, instead of burning the slot or hammering every tick.
_SEND_MAX_ATTEMPTS = 3
_SEND_RETRY_MINUTES = 15


@dataclass(frozen=True)
class Candidate:
    topic: str
    key: str
    title: str
    why_now: str
    next_step: str
    score: int

    @property
    def fingerprint(self) -> str:
        # why_now is excluded: "due in 20h" becoming "due in 16h" is the
        # same item, not a new one worth re-raising.
        body = f"{self.topic}\n{self.key}\n{self.title}"
        return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()[:24]


def goal_fingerprints(goal_id: str, text: Any) -> set[str]:
    """Fingerprints ``collect`` would compute for one goal.

    The conversation look-back (#424) prepares open threads as goals and
    records these in the shared seen set, so a goal it created is not
    raised again here as a stale goal or deadline. Title formats must
    match the deadline/stale-goal candidates in ``collect``.
    """
    title = " ".join(str(text or "").split())[:160]
    return {
        Candidate(topic="stale_goals", key=str(goal_id),
                  title=f"Goal gone quiet: {title}",
                  why_now="", next_step="", score=0).fingerprint,
        Candidate(topic="deadlines", key=str(goal_id),
                  title=f"Deadline: {title}",
                  why_now="", next_step="", score=0).fingerprint,
    }


def _parse_clock(value: Any, fallback: str) -> time:
    try:
        return time.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return time.fromisoformat(fallback)


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _zone(name: str | None) -> Any:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name or "Asia/Karachi")
    except Exception:  # noqa: BLE001 - fall back to UTC, never crash a look
        return timezone.utc


def in_allowed_window(now: datetime, *, start: time, end: time, zone: Any) -> bool:
    """True inside [start, end) local; wraps midnight when start > end."""
    local = now.astimezone(zone).time().replace(tzinfo=None)
    if start == end:
        return False
    if start < end:
        return start <= local < end
    return local >= start or local < end


def due_slot(now: datetime, *, times: list[str], zone: Any) -> str | None:
    """The latest configured look time today that has passed, as a slot id."""
    local = now.astimezone(zone)
    passed = [
        t for t in (_parse_clock(v, "09:30") for v in times)
        if local.time().replace(tzinfo=None) >= t
    ]
    if not passed:
        return None
    return f"{local.date().isoformat()}T{max(passed).strftime('%H:%M')}"


def select_candidate(
    candidates: list[Candidate],
    *,
    disabled_topics: set[str],
    seen: dict[str, str],
    dismissed: dict[str, str] | None = None,
) -> Candidate | None:
    """Highest-scoring worthwhile, enabled, not-previously-raised candidate.

    ``dismissed`` fingerprints are excluded permanently (no retention
    expiry): an item the operator dismissed is never re-raised unchanged.
    """
    dismissed = dismissed or {}
    eligible = [
        c for c in candidates
        if c.topic not in disabled_topics
        and c.score >= WORTH_IT_SCORE
        and c.fingerprint not in seen
        and c.fingerprint not in dismissed
    ]
    return max(eligible, key=lambda c: c.score) if eligible else None


def render_message(candidate: Candidate) -> str:
    """One short natural message; no commands, menus or internal ids."""
    title = sanitize_user_text(candidate.title)
    why = sanitize_user_text(candidate.why_now)
    step = sanitize_user_text(candidate.next_step)
    parts = [title]
    if why:
        parts.append(f"This is worth a look now because {why}.")
    if step:
        parts.append(step[0].upper() + step[1:] + ("" if step.endswith(".") else "."))
    return sanitize_user_text(" ".join(parts))


async def _kv_get(key: str) -> str | None:
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (_KV_PREFIX + key,))
    return str(row["value"]) if row is not None else None


async def _kv_set(key: str, value: str, *, now: datetime) -> None:
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,"
        "updated_at=excluded.updated_at",
        (_KV_PREFIX + key, value, now.astimezone(timezone.utc).isoformat()),
    )


async def _kv_delete(key: str) -> None:
    await db.execute("DELETE FROM kv WHERE key=?", (_KV_PREFIX + key,))


def _cfg_number(value: Any, fallback: float) -> float:
    """Config number honouring an explicit 0 (``or`` would replace it)."""
    return fallback if value is None else float(value)


def _json_obj(raw: str | None) -> dict[str, Any]:
    try:
        loaded = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


class ProactiveLookService:
    """One opt-in look per configured slot; silence unless worth it."""

    def __init__(
        self,
        settings: Any,
        # send(channel, target, text, *, idempotency_key=...) — the
        # gateway's send; the key makes a retried look replay-safe.
        send: Callable[..., Awaitable[Any]],
        judge: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self.settings = settings
        self._send = send
        self._judge = judge

    @property
    def config(self) -> Any:
        return getattr(self.settings.automation, "proactive_look", None)

    # -- operator controls (kv overrides; effective on the next tick) -----
    async def set_enabled(self, enabled: bool, *, now: datetime | None = None) -> None:
        await _kv_set("enabled", "1" if enabled else "0",
                      now=now or datetime.now(timezone.utc))

    async def set_topic(self, topic: str, enabled: bool,
                        *, now: datetime | None = None) -> None:
        topic = topic.strip().lower()
        if topic not in TOPICS:
            raise ValueError(f"unknown proactive topic {topic!r}; topics: {', '.join(TOPICS)}")
        # Store the explicit on/off so a kv override can override the
        # config file in both directions (re-enabling a config-disabled
        # topic included); merely popping the override cannot.
        overrides = _json_obj(await _kv_get("disabled_topics"))
        overrides[topic] = not enabled
        await _kv_set("disabled_topics", json.dumps(overrides),
                      now=now or datetime.now(timezone.utc))

    async def dismiss(self, fingerprint: str, *, now: datetime | None = None) -> None:
        """Record a dismissal: the item is never re-raised unchanged.

        Dismissed fingerprints live in their own kv entry with no
        retention expiry, unlike ``seen`` (30 days), so the promise in
        the message holds indefinitely.
        """
        moment = now or datetime.now(timezone.utc)
        dismissed = _json_obj(await _kv_get("dismissed"))
        dismissed[fingerprint] = moment.isoformat()
        await _kv_set("dismissed", json.dumps(dismissed), now=moment)
        seen = _json_obj(await _kv_get("seen"))
        seen[fingerprint] = moment.isoformat()
        await _kv_set("seen", json.dumps(seen), now=moment)
        count = int(_json_obj(await _kv_get("stats")).get("dismissals", 0)) + 1
        await _kv_set("stats", json.dumps({"dismissals": count}), now=moment)

    async def dismiss_last(self, *, now: datetime | None = None) -> bool:
        """Dismiss the most recently raised item; False if none was raised."""
        fingerprint = await _kv_get("last_fingerprint")
        if not fingerprint:
            return False
        await self.dismiss(fingerprint, now=now)
        return True

    async def handle_natural_reply(
        self, text: str, *, channel: str | None = None,
        target: str | None = None, conversation_id: str | None = None,
        now: datetime | None = None,
    ) -> str | None:
        """Record a reply bound to the last raised message (see judgment)."""
        action, marker = await consume_natural_reply(
            text, channel=channel, target=target,
            conversation_id=conversation_id, now=now)
        if action in ("drop", "stop_topic") and marker:
            await self.dismiss(str(marker["fingerprint"]), now=now)
        return action

    async def status(self) -> dict[str, Any]:
        cfg = self.config
        override = await _kv_get("enabled")
        destination = self._destination()
        return {
            "destination": ({"channel": destination[0], "target": destination[1]}
                            if destination else None),
            "configured_enabled": bool(getattr(cfg, "enabled", False)),
            "enabled": (override == "1") if override is not None
                       else bool(getattr(cfg, "enabled", False)),
            "times": list(getattr(cfg, "times", []) or []),
            "timezone": getattr(cfg, "timezone", None),
            "window": [getattr(cfg, "window_start", None),
                       getattr(cfg, "window_end", None)],
            "disabled_topics": sorted(await self._disabled_topics()),
            "topics": list(TOPICS),
            "last_slot": await _kv_get("last_slot"),
            "dismissals": int(_json_obj(await _kv_get("stats")).get("dismissals", 0)),
        }

    async def _disabled_topics(self) -> set[str]:
        disabled = {
            str(t).strip().lower()
            for t in (getattr(self.config, "disabled_topics", None) or [])
        }
        # Explicit kv overrides win over config in both directions.
        for topic, is_disabled in _json_obj(
                await _kv_get("disabled_topics")).items():
            if is_disabled:
                disabled.add(str(topic).strip().lower())
            else:
                disabled.discard(str(topic).strip().lower())
        return disabled & set(TOPICS)

    async def _enabled(self) -> bool:
        override = await _kv_get("enabled")
        if override is not None:
            return override == "1"
        return bool(getattr(self.config, "enabled", False))

    # -- candidate collection (LEO's own durable state only) --------------
    async def collect(self, now: datetime) -> list[Candidate]:
        cfg = self.config
        out: list[Candidate] = []
        for row in await db.fetchall(
            "SELECT id,action,resource,created_at FROM approvals "
            "WHERE status='pending' ORDER BY created_at LIMIT 20"
        ):
            created = _parse_dt(row["created_at"]) or now
            age_h = max(0.0, (now - created).total_seconds() / 3600)
            if age_h < _APPROVAL_MIN_AGE_HOURS:
                # Fresh approvals were already mirrored by the approval
                # notifier; re-announcing them is the nagging failure mode.
                continue
            out.append(Candidate(
                topic="approvals", key=str(row["id"]),
                title=f"Approval waiting: {row['action']}"
                      + (f" ({row['resource']})" if row["resource"] else ""),
                why_now=f"it has been waiting {age_h:.0f}h and the work is stalled on it",
                next_step="open the approval card and approve or deny; "
                          "nothing runs until you decide",
                score=90,
            ))
        deadline_h = _cfg_number(getattr(cfg, "deadline_within_hours", 48), 48)
        stale_days = _cfg_number(getattr(cfg, "stale_goal_days", 7), 7)
        for row in await db.fetchall(
            "SELECT id,text,status,metadata,updated_at FROM goals "
            "WHERE status='active' ORDER BY updated_at LIMIT 50"
        ):
            metadata = _json_obj(row["metadata"])
            due = _parse_dt(metadata.get("deadline") or metadata.get("due_at")
                            or metadata.get("due_date"))
            title = " ".join(str(row["text"] or "").split())[:160]
            if due is not None:
                hours = (due - now).total_seconds() / 3600
                if hours <= deadline_h:
                    when = (f"overdue by {-hours:.0f}h" if hours < 0
                            else f"due in {hours:.0f}h")
                    out.append(Candidate(
                        topic="deadlines", key=str(row["id"]),
                        title=f"Deadline: {title}",
                        why_now=f"it is {when} ({due.date().isoformat()})",
                        next_step="tell me to start it now, reschedule it, "
                                  "or drop it",
                        score=95 if hours < 24 else 70,
                    ))
                    continue
            updated = _parse_dt(row["updated_at"]) or now
            quiet_days = (now - updated).total_seconds() / 86400
            if quiet_days >= stale_days:
                out.append(Candidate(
                    topic="stale_goals", key=str(row["id"]),
                    title=f"Goal gone quiet: {title}",
                    why_now=f"no movement for {quiet_days:.0f} days",
                    next_step="tell me to pick it back up, pause it, or close it",
                    score=55,
                ))
        since = (now - timedelta(hours=24)).isoformat()
        for row in await db.fetchall(
            "SELECT id,objective,status,updated_at FROM tasks "
            "WHERE status IN ('failed','blocked') AND updated_at>=? "
            "ORDER BY updated_at DESC LIMIT 20", (since,)
        ):
            out.append(Candidate(
                topic="failures", key=str(row["id"]),
                title=f"Task {row['status']}: "
                      + " ".join(str(row["objective"] or "").split())[:140],
                why_now="it ended without finishing in the last day",
                next_step="tell me to retry it, change the approach, or drop it",
                score=80,
            ))
        return out

    def _destination(self) -> tuple[str, str] | None:
        cfg = self.config
        channel = str(getattr(cfg, "channel", "") or "").strip()
        target = str(getattr(cfg, "target", "") or "").strip()
        if channel and target:
            return channel, target
        for raw in getattr(self.settings.automation, "home_channels", None) or []:
            # Split once: targets may themselves contain colons.
            channel_part, sep, target_part = str(raw).partition(":")
            if sep and channel_part and target_part:
                return channel_part, target_part
        notify = getattr(self.settings.security, "notify", None)
        if getattr(notify, "enabled", False) and notify.channel and notify.target:
            return str(notify.channel), str(notify.target)
        return None

    async def maybe_run(self, now: datetime | None = None) -> dict[str, Any]:
        """Run one look if a slot is due; returns an outcome record."""
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        cfg = self.config
        if cfg is None or not await self._enabled():
            return {"ran": False, "reason": "disabled"}
        zone = _zone(getattr(cfg, "timezone", None))
        if not in_allowed_window(
            moment,
            start=_parse_clock(getattr(cfg, "window_start", None), "09:00"),
            end=_parse_clock(getattr(cfg, "window_end", None), "21:30"),
            zone=zone,
        ):
            return {"ran": False, "reason": "outside allowed window"}
        slot = due_slot(moment, times=list(getattr(cfg, "times", []) or []), zone=zone)
        previous_slot = await _kv_get("last_slot")
        if slot is None or slot == previous_slot:
            return {"ran": False, "reason": "no slot due"}
        # A failed send in this slot retries after a backoff, not on
        # every scheduler tick.
        attempt = _json_obj(await _kv_get("send_attempt"))
        if attempt.get("slot") == slot:
            retry_at = _parse_dt(attempt.get("next_retry_at"))
            if retry_at is not None and moment < retry_at:
                return {"ran": False, "reason": "send retry pending"}

        async def consume_slot() -> None:
            await _kv_set("last_slot", slot, now=moment)

        # Frequency caps: per-day count and minimum gap, biased to silence.
        # An explicit max_messages_per_day of 0 means send nothing.
        history = _json_obj(await _kv_get("history"))
        today = moment.astimezone(zone).date().isoformat()
        sent_today = int(history.get(today, 0))
        if sent_today >= int(_cfg_number(
                getattr(cfg, "max_messages_per_day", 2), 2)):
            await consume_slot()
            return {"ran": True, "sent": False, "reason": "daily cap"}
        last_sent = _parse_dt(history.get("last_sent_at"))
        gap_h = _cfg_number(getattr(cfg, "min_gap_hours", 3), 3)
        if last_sent and (moment - last_sent) < timedelta(hours=gap_h):
            await consume_slot()
            return {"ran": True, "sent": False, "reason": "minimum gap"}

        seen = {
            k: v for k, v in _json_obj(await _kv_get("seen")).items()
            if (_parse_dt(v) or moment) > moment - timedelta(days=_SEEN_RETENTION_DAYS)
        }
        prefs = await load_preferences()
        dismissed = _json_obj(await _kv_get("dismissed"))
        for fp in prefs.get("dismissed", []):
            dismissed.setdefault(str(fp), moment.isoformat())
        candidates = await self.collect(moment)
        blocked_topics = (await self._disabled_topics()
                          | set(prefs.get("muted_topics", [])))
        candidate = select_candidate(
            candidates, disabled_topics=blocked_topics,
            seen=seen, dismissed=dismissed,
        )
        message = None
        if candidate is not None and self._judge is not None:
            eligible = [c for c in candidates
                        if c.score >= WORTH_IT_SCORE
                        and c.fingerprint not in seen
                        and c.fingerprint not in dismissed
                        and c.topic not in blocked_topics]
            decision = await self._judge(
                [{"id": c.fingerprint, "topic": c.topic, "title": c.title,
                  "why_now": c.why_now, "next_step": c.next_step,
                  "score": c.score} for c in eligible], prefs)
            if not isinstance(decision, dict):
                # Judge failure/timeout/invalid reply (None), not a
                # verdict: stay silent this look and consume the slot,
                # but leave the items eligible for a later slot. Only
                # explicit silence below marks them seen.
                await consume_slot()
                return {"ran": True, "sent": False,
                        "reason": "judgment: unavailable"}
            if not decision.get("surface"):
                # Explicit silence is terminal for these unchanged
                # items, like look-back: do not re-judge (and re-pay)
                # next slot.
                for c in eligible:
                    seen[c.fingerprint] = moment.isoformat()
                await _kv_set("seen", json.dumps(seen), now=moment)
                await consume_slot()
                return {"ran": True, "sent": False,
                        "reason": "judgment: silence"}
            chosen = next((c for c in eligible
                           if c.fingerprint == decision["surface"]), None)
            if chosen is None:
                await consume_slot()
                return {"ran": True, "sent": False,
                        "reason": "judgment: silence"}
            candidate = chosen
            message = sanitize_user_text(decision.get("message")) or None
        if candidate is None:
            await consume_slot()
            return {"ran": True, "sent": False, "reason": "nothing worthwhile"}
        destination = self._destination()
        if destination is None:
            _LOG.warning("proactive look found a candidate but no destination "
                         "channel/target is configured")
            await consume_slot()
            return {"ran": True, "sent": False, "reason": "no destination"}
        channel, target = destination

        # Persist seen/history/last_slot/last_fingerprint BEFORE sending:
        # a crash between send and kv write then biases to silence (no
        # duplicate), and the deterministic idempotency key makes a
        # retried send replay-safe at the gateway. A send that is known
        # to have failed (raises, or reports success=False) rolls the
        # reservation back and retries within the slot after a backoff,
        # so the look is not simply lost.
        prior_history = dict(history)
        prior_fingerprint = await _kv_get("last_fingerprint")
        prior_topic = await _kv_get("last_topic")
        seen[candidate.fingerprint] = moment.isoformat()
        await _kv_set("seen", json.dumps(seen), now=moment)
        # Prune per-day history keys older than a week.
        cutoff = (moment.astimezone(zone).date() - timedelta(days=7)).isoformat()
        history = {k: v for k, v in history.items()
                   if k == "last_sent_at" or k >= cutoff}
        history[today] = sent_today + 1
        history["last_sent_at"] = moment.isoformat()
        await _kv_set("history", json.dumps(history), now=moment)
        await _kv_set("last_fingerprint", candidate.fingerprint, now=moment)
        await _kv_set("last_topic", candidate.topic, now=moment)
        await consume_slot()
        error: str | None = None
        try:
            result = await self._send(
                channel, target, message or render_message(candidate),
                idempotency_key=f"proactive-look:{slot}:{candidate.fingerprint}",
            )
            if isinstance(result, dict) and result.get("success") is False:
                error = str(result.get("error") or "gateway reported failure")
        except Exception as exc:  # noqa: BLE001 - recorded, retried, not raised
            error = str(exc) or exc.__class__.__name__
        if error is None:
            await record_raised(
                topic=candidate.topic, fingerprint=candidate.fingerprint,
                channel=channel, target=target, source="proactive",
                now=moment)
            if attempt:
                await _kv_delete("send_attempt")
            return {"ran": True, "sent": True, "topic": candidate.topic,
                    "fingerprint": candidate.fingerprint}

        _LOG.warning("proactive look send failed (slot %s): %s", slot, error)
        attempts = (int(attempt.get("attempts", 0))
                    if attempt.get("slot") == slot else 0) + 1
        # Roll back the reservation so the retry can re-raise the item;
        # the idempotency key covers a send that actually landed.
        seen.pop(candidate.fingerprint, None)
        await _kv_set("seen", json.dumps(seen), now=moment)
        await _kv_set("history", json.dumps(prior_history), now=moment)
        if prior_fingerprint is None:
            await _kv_delete("last_fingerprint")
        else:
            await _kv_set("last_fingerprint", prior_fingerprint, now=moment)
        if prior_topic is None:
            await _kv_delete("last_topic")
        else:
            await _kv_set("last_topic", prior_topic, now=moment)
        if attempts >= _SEND_MAX_ATTEMPTS:
            # Give up on this slot (it stays consumed); the next slot
            # may try again. Seen was rolled back, so the item is not
            # permanently suppressed by a delivery failure.
            await _kv_delete("send_attempt")
            return {"ran": True, "sent": False, "reason": "send failed",
                    "attempts": attempts, "error": error}
        if previous_slot is None:
            await _kv_delete("last_slot")
        else:
            await _kv_set("last_slot", previous_slot, now=moment)
        await _kv_set("send_attempt", json.dumps({
            "slot": slot,
            "fingerprint": candidate.fingerprint,
            "attempts": attempts,
            "next_retry_at": (moment + timedelta(
                minutes=_SEND_RETRY_MINUTES)).isoformat(),
            "error": error,
        }), now=moment)
        return {"ran": True, "sent": False, "reason": "send failed",
                "attempts": attempts, "error": error}


__all__ = [
    "TOPICS", "Candidate", "ProactiveLookService", "due_slot",
    "goal_fingerprints", "in_allowed_window", "render_message",
    "select_candidate",
]
