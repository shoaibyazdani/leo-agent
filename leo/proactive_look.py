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
from .logging import get_logger

_LOG = get_logger("proactive_look")

TOPICS = ("approvals", "deadlines", "stale_goals", "failures")
_KV_PREFIX = "proactive_look:"
# A candidate must clear this bar; routine/stale items score below it.
WORTH_IT_SCORE = 50
_SEEN_RETENTION_DAYS = 30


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
) -> Candidate | None:
    """Highest-scoring worthwhile, enabled, not-previously-raised candidate."""
    eligible = [
        c for c in candidates
        if c.topic not in disabled_topics
        and c.score >= WORTH_IT_SCORE
        and c.fingerprint not in seen
    ]
    return max(eligible, key=lambda c: c.score) if eligible else None


def render_message(candidate: Candidate) -> str:
    return (
        "Proactive look — I checked your open items and one is worth "
        "surfacing.\n\n"
        f"{candidate.title}\n"
        f"Why now: {candidate.why_now}\n"
        f"Prepared next step: {candidate.next_step}\n\n"
        "Reply with what you'd like me to do, or \"not now\" and I won't "
        "raise this again unchanged. "
        f"(/proactive-look topic {candidate.topic} off stops this topic; "
        "/proactive-look off stops proactive messages.)"
    )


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
        send: Callable[[str, str, str], Awaitable[Any]],
    ) -> None:
        self.settings = settings
        self._send = send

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
        overrides = _json_obj(await _kv_get("disabled_topics"))
        if enabled:
            overrides.pop(topic, None)
        else:
            overrides[topic] = True
        await _kv_set("disabled_topics", json.dumps(overrides),
                      now=now or datetime.now(timezone.utc))

    async def dismiss(self, fingerprint: str, *, now: datetime | None = None) -> None:
        """Record 'not now': the item is never re-raised unchanged."""
        moment = now or datetime.now(timezone.utc)
        seen = _json_obj(await _kv_get("seen"))
        seen[fingerprint] = moment.isoformat()
        await _kv_set("seen", json.dumps(seen), now=moment)
        count = int(_json_obj(await _kv_get("stats")).get("dismissals", 0)) + 1
        await _kv_set("stats", json.dumps({"dismissals": count}), now=moment)

    async def status(self) -> dict[str, Any]:
        cfg = self.config
        override = await _kv_get("enabled")
        return {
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
        cfg_topics = {
            str(t).strip().lower()
            for t in (getattr(self.config, "disabled_topics", None) or [])
        }
        overrides = {k for k, v in _json_obj(await _kv_get("disabled_topics")).items() if v}
        return (cfg_topics | overrides) & set(TOPICS)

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
            out.append(Candidate(
                topic="approvals", key=str(row["id"]),
                title=f"Approval waiting: {row['action']}"
                      + (f" ({row['resource']})" if row["resource"] else ""),
                why_now=f"it has been waiting {age_h:.0f}h and the work is stalled on it",
                next_step="open the approval card and approve or deny; "
                          "nothing runs until you decide",
                score=90 if age_h >= 4 else 60,
            ))
        deadline_h = float(getattr(cfg, "deadline_within_hours", 48) or 48)
        stale_days = float(getattr(cfg, "stale_goal_days", 7) or 7)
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
            parts = str(raw).split(":")
            if len(parts) >= 2 and parts[0] and parts[1]:
                return parts[0], parts[1]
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
        if slot is None or slot == await _kv_get("last_slot"):
            return {"ran": False, "reason": "no slot due"}
        await _kv_set("last_slot", slot, now=moment)

        # Frequency caps: per-day count and minimum gap, biased to silence.
        history = _json_obj(await _kv_get("history"))
        today = moment.astimezone(zone).date().isoformat()
        sent_today = int(history.get(today, 0))
        if sent_today >= int(getattr(cfg, "max_messages_per_day", 2) or 2):
            return {"ran": True, "sent": False, "reason": "daily cap"}
        last_sent = _parse_dt(history.get("last_sent_at"))
        gap_h = float(getattr(cfg, "min_gap_hours", 3) or 0)
        if last_sent and (moment - last_sent) < timedelta(hours=gap_h):
            return {"ran": True, "sent": False, "reason": "minimum gap"}

        seen = {
            k: v for k, v in _json_obj(await _kv_get("seen")).items()
            if (_parse_dt(v) or moment) > moment - timedelta(days=_SEEN_RETENTION_DAYS)
        }
        candidate = select_candidate(
            await self.collect(moment),
            disabled_topics=await self._disabled_topics(),
            seen=seen,
        )
        if candidate is None:
            return {"ran": True, "sent": False, "reason": "nothing worthwhile"}
        destination = self._destination()
        if destination is None:
            _LOG.warning("proactive look found a candidate but no destination "
                         "channel/target is configured")
            return {"ran": True, "sent": False, "reason": "no destination"}
        channel, target = destination
        await self._send(channel, target, render_message(candidate))
        seen[candidate.fingerprint] = moment.isoformat()
        await _kv_set("seen", json.dumps(seen), now=moment)
        history[today] = sent_today + 1
        history["last_sent_at"] = moment.isoformat()
        await _kv_set("history", json.dumps(history), now=moment)
        return {"ran": True, "sent": True, "topic": candidate.topic,
                "fingerprint": candidate.fingerprint}


__all__ = [
    "TOPICS", "Candidate", "ProactiveLookService", "due_slot",
    "in_allowed_window", "render_message", "select_candidate",
]
