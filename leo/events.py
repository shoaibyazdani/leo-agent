"""In-process event bus with durable event history."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import json
import math
import re
import uuid
import zlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from pydantic import BaseModel, Field

from . import db
from .events_outbox import (
    MAX_ATTEMPTS,
    EventOutbox,
    matches_topic,
    normalize_subscriptions,
)
from .logging import get_logger

Handler = Callable[["Event"], Awaitable[None]]


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Event(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    topic: str
    source: str = "leo"
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None
    created_at: str = Field(default_factory=utcnow)


_PACKED_EVENT = "_leo_zlib_v1"
_EVENT_LIMIT = 64 * 1024 * 1024


def _pack_event(event: Event, raw: str) -> str:
    """Keep trace keys queryable. Compress the large body only when it saves space."""
    if event.topic not in ("schedule.terminal", "tool.called") or len(raw) < 16384:
        return raw
    data = raw.encode()
    if len(data) > _EVENT_LIMIT:
        return raw
    packed = base64.b64encode(zlib.compress(data, 1)).decode("ascii")
    if len(packed) >= len(data):
        return raw
    envelope = json.loads(raw)
    payload = envelope["payload"]
    for key in ("result", "schedule_payload", "output"):
        payload.pop(key, None)
    envelope[_PACKED_EVENT] = packed
    encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    return encoded if len(encoded.encode()) < len(data) else raw


def event_json(raw: str) -> str:
    """Restore only storage envelopes, never a marker inside user-controlled payload."""
    if _PACKED_EVENT not in raw:
        return raw
    envelope = json.loads(raw)
    packed = envelope.get(_PACKED_EVENT) if isinstance(envelope, dict) else None
    if not isinstance(packed, str):
        return raw
    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(base64.b64decode(packed, validate=True), _EVENT_LIMIT + 1)
    except (zlib.error, binascii.Error) as exc:
        raise ValueError("Invalid stored event") from exc
    if len(data) > _EVENT_LIMIT or not decoder.eof or decoder.unused_data:
        raise ValueError("Invalid stored event size")
    return data.decode()


class EventPage(BaseModel):
    """One bounded page of durable event history plus its paging tokens."""

    events: list[Event] = Field(default_factory=list)
    total: int = 0
    next_cursor: str | None = None
    prev_cursor: str | None = None
    has_more: bool = False


class TraceEntry(BaseModel):
    """One durable event in a bounded end-to-end trace.

    ``ids`` only ever contains identifier fields from the allowlist below:
    prompts, tool arguments/output, commands, targets and error text are never
    copied into a trace entry. ``duplicate`` marks a delivery record that did
    not cause a new send (a replay or a second receipt for one idempotency key).
    """

    event_id: str
    topic: str
    source: str
    at: str
    kind: str = "other"
    ids: dict[str, str] = Field(default_factory=dict)
    duration_ms: float | None = None
    outcome: str | None = None
    superseded: bool = False
    duplicate: bool = False


class TraceOutcome(BaseModel):
    """One collapsed terminal outcome for a task or run.

    Retries and restarts can publish several terminal events for the same
    identity. ``terminal_events`` says how many were collapsed into the single
    ``status`` shown here; it is never a second outcome.
    """

    scope: str
    id: str
    status: str
    topic: str | None = None
    event_id: str | None = None
    terminal_events: int = 1
    attempts: int = 1


class TraceDelivery(BaseModel):
    """One logical delivery, counted once per idempotency key.

    ``billed`` is 1 when a send receipt exists and 0 otherwise. Duplicate
    receipts (a replayed outbox row, a ``duplicate_suppressed`` event) raise
    ``duplicates`` instead of ``billed`` so a restart cannot double count.
    """

    key: str
    channel: str | None = None
    receipts: int = 0
    duplicates: int = 0
    failures: int = 0
    billed: int = 0


class TraceReport(BaseModel):
    """Bounded, sanitized projection of one task's event history.

    The projection is read-only: it reuses ``events`` (already bounded by the
    maintenance retention pass) and adds no table, span store or writer.
    ``final`` is the seed task's collapsed outcome when the seed names one,
    otherwise the latest task outcome in the window.
    """

    seed: str
    since: str | None = None
    until: str | None = None
    entries: list[TraceEntry] = Field(default_factory=list)
    outcomes: list[TraceOutcome] = Field(default_factory=list)
    deliveries: list[TraceDelivery] = Field(default_factory=list)
    final: TraceOutcome | None = None
    ids: dict[str, list[str]] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    scanned: int = 0
    truncated: bool = False
    dropped: dict[str, int] = Field(default_factory=dict)
    redacted_ids: int = 0


# Identifier fields that existing events already carry. The value is the
# trace dimension, so a task id links a gateway row to a tool row even when the
# two use different correlation ids. Only these names are ever copied into a
# report; anything else in a payload stays out.
_TRACE_ID_FIELDS: dict[str, str] = {
    "task_id": "task",
    "parent_task_id": "task",
    "root_task_id": "task",
    "run_id": "run",
    "agent_run_id": "run",
    "call_id": "tool",
    "tool_call_id": "tool",
    "approval_id": "approval",
    "grant_id": "approval",
    "delivery_id": "delivery",
    "delivery_key": "delivery",
    "outbox_id": "delivery",
    "idempotency_key": "delivery",
    "admission_id": "gateway",
    "conversation_id": "conversation",
    "agent_id": "agent",
    "schedule_id": "schedule",
    "proposal_id": "schedule",
    "incident_id": "incident",
}

# Only per-task/per-attempt dimensions expand the walk. A conversation, an
# agent role or a recurring schedule can span many tasks, so they are recorded
# in the report but never followed from a task seed (unless one is the seed
# itself). Correlation stays expandable: it is the routing identity that ties
# gateway, run, tool and delegation events together.
_TRACE_EXPAND_DIMENSIONS = frozenset({
    "task", "run", "tool", "approval", "delivery", "trace", "gateway", "incident",
})

# Values that can embed a channel target or a person. They stay usable for
# linking internally but are shown as a stable digest in the report.
_TRACE_PRIVATE_ID_FIELDS = frozenset({"delivery_key", "conversation_id"})

# When one event carries more ids than an entry can keep, the useful identity
# fields win over context fields.
_TRACE_ID_PRIORITY: dict[str, int] = {
    "task_id": 0, "parent_task_id": 1, "root_task_id": 2,
    "run_id": 3, "agent_run_id": 4,
    "call_id": 5, "tool_call_id": 6,
    "approval_id": 7, "grant_id": 8,
    "correlation_id": 9,
    "delivery_key": 10, "outbox_id": 11, "idempotency_key": 12, "delivery_id": 13,
    "admission_id": 14, "conversation_id": 15, "agent_id": 16,
    "schedule_id": 17, "proposal_id": 18, "incident_id": 19,
}

# Terminal topics: the last one per identity wins, earlier ones are marked
# superseded. A retry/restart therefore produces one outcome, not two.
_TRACE_TERMINAL_TOPICS: dict[str, str] = {
    "task.completed": "completed",
    "task.failed": "failed",
    "task.cancelled": "cancelled",
    "task.dead_letter": "failed",
    "run.finished": "completed",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
}

_DELIVERY_TOPICS: frozenset[str] = frozenset({
    "task.delivered",
    "task.delivery_failed",
    "task.delivery_nowhere",
    "gateway.sent",
    "gateway.outbox.processed",
    "gateway.outbox.failed",
    "gateway.outbox.duplicate_suppressed",
    "gateway.outbox.bookkeeping.failed",
})

_RECOVERY_TOPICS: frozenset[str] = frozenset({
    "task.recovered",
    "task.resumed",
    "selfheal.resource_pressure",
})

_TRACE_KIND_PREFIXES: dict[str, str] = {
    "gateway": "gateway",
    "webhook": "gateway",
    "run": "run",
    "task": "task",
    "tool": "tool",
    "approval": "approval",
    "agent": "agent",
    "schedule": "schedule",
    "selfheal": "recovery",
    "observability": "telemetry",
    "model": "model",
}

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,127}$")
_PATHISH_ID = re.compile(
    r"^(?:[A-Za-z]:[\\/]|/|~[\\/]|\\\\)|(?:^|[\\/])(?:Users|home|private|var|tmp|root)[\\/]"
)
_SECRETISH_ID = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|bearer|password|secret|credentials?)\b"
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"
)
_SAFE_CHANNEL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SAFE_TOPIC = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")


def _trace_at(value: Any) -> str:
    """Keep a timestamp opaque but bounded; it is never parsed as a path."""
    text = str(value or "").strip()
    return text[:40] if text else ""


def _trace_safe_id(value: Any) -> str | None:
    """Return a bounded opaque identifier, or None for paths/secrets/controls."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 128:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        return None
    if _PATHISH_ID.search(text) or _SECRETISH_ID.search(text):
        return None
    if not _SAFE_ID.match(text):
        return None
    return text


def _trace_payload(row: Any) -> dict[str, Any]:
    """The inner Event payload, tolerating a malformed/legacy stored row."""
    try:
        stored = json.loads(row["payload"])
    except (TypeError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    inner = stored.get("payload")
    return inner if isinstance(inner, dict) else stored


def _trace_ids(row: Any) -> dict[str, str]:
    """Allowlisted, sanitized identifiers carried by one durable event."""
    inner = _trace_payload(row)
    found: dict[str, str] = {}
    for field, _dimension in _TRACE_ID_FIELDS.items():
        safe = _trace_safe_id(inner.get(field))
        if safe is not None:
            found[field] = safe
    # The executor records a scoped task key ("task:<id>" or
    # "correlation:<id>") instead of task_id. Strip only those known prefixes.
    scoped = inner.get("task")
    if isinstance(scoped, str):
        if scoped.startswith("task:"):
            safe = _trace_safe_id(scoped[5:])
            if safe is not None:
                found.setdefault("task_id", safe)
        elif scoped.startswith("correlation:"):
            safe = _trace_safe_id(scoped[12:])
            if safe is not None:
                found.setdefault("correlation_id", safe)
    correlation = row["correlation_id"] if "correlation_id" in row.keys() else None
    safe_correlation = _trace_safe_id(correlation)
    if safe_correlation is None:
        safe_correlation = _trace_safe_id(inner.get("correlation_id"))
    if safe_correlation is not None:
        found.setdefault("correlation_id", safe_correlation)
    return found


def _trace_kind(topic: str) -> str:
    if topic in _RECOVERY_TOPICS:
        return "recovery"
    if topic in _DELIVERY_TOPICS:
        return "delivery"
    return _TRACE_KIND_PREFIXES.get(topic.split(".", 1)[0], "other")


def _trace_channel(inner: dict[str, Any]) -> str | None:
    value = inner.get("channel")
    return value if isinstance(value, str) and _SAFE_CHANNEL.match(value) else None


def _trace_dimension(field: str) -> str:
    return "trace" if field == "correlation_id" else _TRACE_ID_FIELDS.get(field, "other")


def _trace_display_id(field: str, value: str) -> str:
    """Keep target/person-bearing ids linkable but not readable in the report."""
    if field not in _TRACE_PRIVATE_ID_FIELDS:
        return value
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _trace_duration(inner: dict[str, Any]) -> float | None:
    """Elapsed milliseconds are timing evidence, never content; bound them."""
    raw = inner.get("duration_ms")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value) or value < 0 or value > 86_400_000:
        return None
    return round(value, 3)


def _trace_delivery_key(ids: dict[str, str], inner: dict[str, Any], event_id: str) -> str:
    key = (
        ids.get("idempotency_key")
        or ids.get("outbox_id")
        or ids.get("delivery_key")
        or ids.get("delivery_id")
    )
    if key is not None:
        return key
    task_id = ids.get("task_id")
    if task_id is not None:
        return f"task:{task_id}:{_trace_channel(inner) or '-'}"
    return f"event:{event_id}"


def _trace_display_delivery_key(ids: dict[str, str], raw_key: str) -> str:
    delivery_key = ids.get("delivery_key")
    if delivery_key is not None and raw_key == delivery_key:
        return _trace_display_id("delivery_key", raw_key)
    return raw_key


def _trace_match_sql(values: list[str]) -> tuple[str, list[Any]]:
    """SQL matching any identifier field that existing events already carry."""
    placeholders = ",".join("?" for _ in values)
    clauses = [
        f"correlation_id IN ({placeholders})",
        "CASE WHEN json_valid(payload) THEN "
        f"json_extract(payload,'$.payload.correlation_id') END IN ({placeholders})",
    ]
    params: list[Any] = list(values)
    params.extend(values)
    for field in _TRACE_ID_FIELDS:
        clauses.append(
            "CASE WHEN json_valid(payload) THEN "
            f"json_extract(payload,'$.payload.{field}') END IN ({placeholders})"
        )
        params.extend(values)
    # The executor stores a scoped task key, not task_id.
    clauses.append(
        "CASE WHEN json_valid(payload) THEN json_extract(payload,'$.payload.task') END IN ("
        + placeholders + "," + placeholders + ")"
    )
    params.extend([f"task:{value}" for value in values])
    params.extend([f"correlation:{value}" for value in values])
    return " OR ".join(clauses), params


class EventBus:
    """Deliver events to in-process subscribers, optionally keeping history.

    Persistence is best-effort: a broken/unavailable database must not stop
    subscribers from receiving an event that was already emitted in-process.
    """

    # A negative SQLite LIMIT means "unbounded"; never let a caller dump the
    # entire events table through ``/events?limit=-1`` and friends.
    _MAX_HISTORY = 1000

    # Trace bounds. They are deliberately independent of the events table's
    # own retention: a trace reads at most the retained window, follows a
    # bounded number of links and returns a bounded report. Nothing is written.
    _MAX_TRACE_EVENTS = 500
    _DEFAULT_TRACE_EVENTS = 200
    _MAX_TRACE_SCAN = 2_000
    _MAX_TRACE_FRONTIER = 30
    _MAX_TRACE_IDS = 25
    _MAX_TRACE_DEPTH = 4
    _MAX_TRACE_WINDOW_HOURS = 24.0 * 30  # matches the default events retention
    _MAX_TRACE_IDS_PER_ENTRY = 8

    # Failure topics can be emitted in a retry loop. One durable row per
    # (topic, task, channel, target) per window is enough for the watcher,
    # while in-process handlers still see every event. Without aggregation a
    # retrying delivery wrote an event and a delivery row per attempt.
    _NOISY_TOPICS = frozenset({"task.delivery_failed"})
    _NOISY_WINDOW_SECONDS = 3600

    def __init__(self, persist: bool = True) -> None:
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._persist = persist
        self._log = get_logger("events")
        self._outbox = EventOutbox()
        # Durable subscriptions are keyed by a stable operator-supplied name;
        # handlers are reattached after a restart, cursors stay in SQLite.
        self._durable_topics: dict[str, str] = {}
        self._durable_handlers: dict[str, Handler] = {}
        self._draining_depth = 0
        self._outbox_write_failures = 0
        self._durability_errors = 0
        self._aggregated_events = 0
        self._trace_builds = 0
        self._trace_truncations = 0

    def subscribe(self, topic: str, handler: Handler) -> None:
        self._handlers[topic].append(handler)

    def unsubscribe(self, topic: str, handler: Handler) -> None:
        handlers = self._handlers.get(topic)
        if not handlers:
            return
        if handler in handlers:
            handlers.remove(handler)
        if not handlers:
            # Do not retain empty subscription lists forever: topics are
            # frequently dynamic (task ids, rule names) and ``publish`` walks
            # every registered pattern on each delivery.
            self._handlers.pop(topic, None)

    def _matching_handlers(self, topic: str) -> list[Handler]:
        """Handlers for *topic* in subscription order, delivered once each.

        A handler registered under both an exact topic and a matching wildcard
        pattern used to be invoked twice for the same event. Walking all
        patterns once also makes delivery order follow subscription order
        instead of always putting exact matches first.
        """
        matched: list[Handler] = []
        seen: set[int] = set()
        for pattern, handlers in self._handlers.items():
            wildcard = pattern.endswith(".*") and topic.startswith(pattern[:-1])
            if pattern != topic and not wildcard:
                continue
            for handler in handlers:
                marker = id(handler)
                if marker in seen:
                    continue
                seen.add(marker)
                matched.append(handler)
        return matched

    @staticmethod
    async def _invoke(handler: Handler, event: Event) -> None:
        """Tolerate a mistakenly synchronous subscriber without losing the event."""
        result = handler(event)
        if inspect.isawaitable(result):
            await result

    @staticmethod
    def _serialize(event: Event) -> str:
        """Serialize an event for durable storage, tolerating odd payloads."""
        try:
            raw = event.model_dump_json()
        except Exception:  # noqa: BLE001 - unserializable values must not lose the event
            raw = json.dumps(event.model_dump(), default=str, ensure_ascii=False)
        return _pack_event(event, raw)

    @staticmethod
    def _noise_key(event: Event) -> tuple[Any, ...]:
        payload = event.payload or {}
        return (
            event.topic,
            payload.get("task_id"),
            payload.get("channel"),
            payload.get("delivery_key") or payload.get("target"),
            # A changed error text is new information, not a repeat: keep it
            # visible instead of aggregating it into the first failure.
            str(payload.get("error") or ""),
        )

    async def _recent_noise_exists(self, event: Event) -> bool:
        """Whether this exact failure was already recorded inside the window."""
        since = (
            datetime.now(timezone.utc)
            - timedelta(seconds=self._NOISY_WINDOW_SECONDS)
        ).isoformat()
        _, task_id, channel, target, error = self._noise_key(event)
        # ``payload`` is the serialized Event, so the aggregation fields live
        # under ``$.payload``.
        row = await db.fetchone(
            "SELECT 1 FROM events WHERE topic=? AND created_at >= ? "
            "AND json_extract(payload,'$.payload.task_id') IS ? "
            "AND json_extract(payload,'$.payload.channel') IS ? "
            "AND COALESCE(json_extract(payload,'$.payload.delivery_key'),"
            " json_extract(payload,'$.payload.target')) IS ? "
            "AND COALESCE(json_extract(payload,'$.payload.error'),'') IS ? LIMIT 1",
            (event.topic, since, task_id, channel, target, error),
        )
        return row is not None

    async def _persist_event(self, event: Event, serialized: str | None = None) -> int | None:
        """Write history, falling back to the outbox on a transient DB failure.

        Returns the events.rowid sequence, 0 when the row is not in history, or
        ``None`` when a noisy failure topic was deliberately aggregated away
        (nothing durable should be queued for it).
        In-process delivery continues even when neither write succeeds; the
        failure is logged and counted, never silently swallowed.
        """
        if not self._persist:
            return 0
        if event.topic in self._NOISY_TOPICS:
            try:
                if await self._recent_noise_exists(event):
                    self._aggregated_events += 1
                    return None
            except Exception:  # noqa: BLE001 - aggregation must never lose an event
                pass
        payload = serialized or self._serialize(event)
        try:
            await db.execute(
                "INSERT OR IGNORE INTO events(id,topic,source,payload,correlation_id,created_at) VALUES(?,?,?,?,?,?)",
                (event.id, event.topic, event.source, payload, event.correlation_id, event.created_at),
            )
            row = await db.fetchone("SELECT rowid AS seq FROM events WHERE id=?", (event.id,))
            return int(row["seq"]) if row else 0
        except Exception as exc:  # noqa: BLE001 - in-process delivery must survive
            self._log.warning(
                "event persistence failed; queuing in outbox",
                extra={"event": event.topic, "error": str(exc)},
            )
            try:
                await self._outbox.enqueue_event(
                    event.id, event.topic, event.source, payload,
                    event.correlation_id, event.created_at, f"{type(exc).__name__}: {exc}",
                )
            except Exception as outbox_exc:  # noqa: BLE001 - count a total durability failure
                self._outbox_write_failures += 1
                self._durability_errors += 1
                self._log.warning(
                    "event outbox write failed",
                    extra={"event": event.topic, "error": str(outbox_exc)},
                )
            return 0

    async def _queue_durable(self, event: Event, seq: int, serialized: str | None = None) -> int:
        """Queue one durable delivery per matching registered subscription."""
        if not self._persist:
            return 0
        payload = serialized or self._serialize(event)
        try:
            rows = await self._outbox.list_subscriptions(enabled_only=True)
        except Exception as exc:  # noqa: BLE001 - durability is best-effort at emit time
            self._durability_errors += 1
            self._log.warning("event subscription lookup failed", extra={"error": str(exc)})
            return 0
        queued = 0
        for row in rows:
            if not matches_topic(row["topic"], event.topic):
                continue
            try:
                queued += int(
                    await self._outbox.enqueue_delivery(
                        row["name"], event.id, event.topic, payload, seq, event.created_at
                    )
                )
            except Exception as exc:  # noqa: BLE001 - other subscriptions still proceed
                self._durability_errors += 1
                self._log.warning(
                    "event delivery queue failed",
                    extra={"event": event.topic, "subscription": row["name"], "error": str(exc)},
                )
        return queued

    async def publish(self, event: Event) -> Event:
        # An event emitted inside a write transaction must not be persisted or
        # delivered before COMMIT. Deferring the whole publication also means a
        # rollback leaves no phantom history and wakes no subscriber.
        if db.in_transaction():
            async def _deferred_publish() -> None:
                await self._publish_now(event)

            await db.after_commit(_deferred_publish)
            return event
        return await self._publish_now(event)

    async def _publish_now(self, event: Event) -> Event:
        serialized = None
        if self._persist and event.topic in ("schedule.terminal", "tool.called"):
            serialized = await asyncio.to_thread(self._serialize, event)
        seq = await self._persist_event(event, serialized)
        if seq is not None:
            await self._queue_durable(event, seq, serialized)

        extra: dict[str, Any] = {"event": event.topic}
        if event.correlation_id is not None:
            extra["correlation_id"] = event.correlation_id
        self._log.debug("event published", extra=extra)

        matched = self._matching_handlers(event.topic)
        results = await asyncio.gather(
            *(self._invoke(handler, event) for handler in matched),
            return_exceptions=True,
        )
        for handler, result in zip(matched, results):
            if isinstance(result, Exception):
                self._log.warning(
                    "event handler failed",
                    extra={"event": event.topic, "error": str(result)},
                )
        if self._persist and not self._draining_depth:
            # Durable subscribers are recorded and attempted from their durable
            # row, so a handler error has a retryable state instead of only a log.
            # The depth guard stops a handler that emits another event from
            # recursing through immediate attempts; the next drain handles it.
            self._draining_depth += 1
            try:
                for name, topic in list(self._durable_topics.items()):
                    handler = self._durable_handlers.get(name)
                    if handler is not None and matches_topic(topic, event.topic):
                        await self._attempt_delivery(name, event.id, handler)
            finally:
                self._draining_depth -= 1
        return event

    async def emit(self, topic: str, **payload: Any) -> Event:
        """Publish a payload as an event.

        A ``correlation_id`` in the payload is also promoted to the Event's
        first-class correlation field so tracing/history do not have to dig it
        out of the payload. The payload itself is left untouched for existing
        subscribers that read it there.
        """
        raw_correlation_id = payload.get("correlation_id")
        correlation_id = (
            str(raw_correlation_id) if raw_correlation_id is not None else None
        )
        return await self.publish(
            Event(topic=topic, payload=payload, correlation_id=correlation_id)
        )

    async def history(self, topic: str | None = None, limit: int = 100) -> list[Event]:
        try:
            bounded = int(limit)
        except (TypeError, ValueError):
            bounded = 100
        bounded = max(0, min(bounded, self._MAX_HISTORY))

        sql = "SELECT payload FROM events"
        params: list[Any] = []
        if topic:
            sql += " WHERE topic=?"
            params.append(topic)
        # rowid is a stable tie-breaker for events created in the same tick.
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(bounded)

        rows = await db.fetchall(sql, params)
        events: list[Event] = []
        for row in rows:
            try:
                events.append(Event.model_validate_json(event_json(row["payload"])))
            except Exception as exc:  # noqa: BLE001 - one bad row must not hide the rest
                self._log.warning(
                    "skipping malformed event history row",
                    extra={"error": str(exc)},
                )
        return events

    # ------------------------------------------------------------------
    # Bounded end-to-end traces over existing durable events
    # ------------------------------------------------------------------
    @staticmethod
    def _trace_bound(value: Any, default: int, maximum: int) -> int:
        if value is None:
            return max(1, min(default, maximum))
        try:
            number = int(value)
        except (TypeError, ValueError):
            return max(1, min(default, maximum))
        return max(1, min(number, maximum))

    async def trace(
        self,
        seed: str,
        *,
        window_hours: float = 24.0,
        max_events: int | None = None,
        max_scan: int | None = None,
        max_ids: int | None = None,
        max_depth: int | None = None,
    ) -> TraceReport:
        """Correlate one task across gateway, tools, approvals and recovery.

        ``seed`` is any opaque identifier an existing event already carries: a
        correlation id, task id, run id, tool call id, approval id, delivery
        key or conversation id. Starting there, the projection follows the
        allowlisted identifiers that events already carry, so no component has
        to be re-instrumented and no parallel span store is created.

        The report is read-only and bounded. It reads at most ``window_hours``
        of the retained ``events`` table (capped at the default 30-day events
        retention), scans ``max_scan`` rows, follows ``max_depth`` link rounds,
        keeps ``max_events`` entries and ``max_ids`` identifiers per dimension.
        Truncation is reported, never silent. Only committed history is read;
        an event still queued in the outbox appears after ``drain_outbox``.

        Terminal task/run events are collapsed per identity: retries and a
        restart can publish several, but ``outcomes`` (and ``final``) show the
        last one once and mark earlier rows superseded. Delivery receipts are
        grouped by idempotency key, so a replayed outbox row raises
        ``duplicates`` instead of ``billed``.
        """
        seed_text = str(seed or "").strip()
        if not seed_text or len(seed_text) > 128:
            raise ValueError("trace seed is required and must be at most 128 characters")
        try:
            hours = float(window_hours)
        except (TypeError, ValueError):
            hours = 24.0
        if not math.isfinite(hours):
            hours = 24.0
        hours = max(0.0, min(hours, self._MAX_TRACE_WINDOW_HOURS))
        events_cap = self._trace_bound(
            max_events, self._DEFAULT_TRACE_EVENTS, self._MAX_TRACE_EVENTS
        )
        scan_cap = self._trace_bound(max_scan, self._MAX_TRACE_SCAN, self._MAX_TRACE_SCAN)
        ids_cap = self._trace_bound(max_ids, self._MAX_TRACE_IDS, self._MAX_TRACE_IDS)
        depth_cap = self._trace_bound(
            max_depth, self._MAX_TRACE_DEPTH, self._MAX_TRACE_DEPTH
        )
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()

        # Bounded breadth-first walk over identifier values. Nothing is written;
        # the frontier is capped so one noisy id cannot explode the query.
        rows_by_id: dict[str, Any] = {}
        frontier: set[str] = {seed_text}
        expanded: set[tuple[str, str]] = set()
        scanned = 0
        truncated = False
        for _ in range(depth_cap):
            if not frontier or scanned >= scan_cap or len(rows_by_id) >= events_cap:
                truncated = truncated or bool(frontier)
                break
            values = sorted(frontier)[: self._MAX_TRACE_FRONTIER]
            if len(frontier) > len(values):
                truncated = True
            clause, params = _trace_match_sql(values)
            limit = scan_cap - scanned
            rows = await db.fetchall(
                "SELECT rowid AS seq,id,topic,source,payload,correlation_id,created_at "
                "FROM events WHERE created_at >= ? AND (" + clause + ") "
                "ORDER BY created_at ASC, rowid ASC LIMIT ?",
                [since, *params, limit],
            )
            scanned += len(rows)
            if len(rows) >= limit:
                truncated = True
            next_frontier: set[str] = set()
            for row in rows:
                event_id = str(row["id"])
                if event_id not in rows_by_id:
                    if len(rows_by_id) >= events_cap:
                        truncated = True
                        continue
                    rows_by_id[event_id] = row
                for field, value in _trace_ids(row).items():
                    marker = (_trace_dimension(field), value)
                    if marker in expanded:
                        continue
                    expanded.add(marker)
                    if marker[0] in _TRACE_EXPAND_DIMENSIONS:
                        next_frontier.add(value)
            frontier = next_frontier
        else:
            if frontier:
                truncated = True

        ordered = sorted(
            rows_by_id.values(),
            key=lambda row: (str(row["created_at"]), int(row["seq"])),
        )

        # Collapse terminal events per identity. The last one is the outcome;
        # earlier ones are marked superseded so retry/restart cannot show two.
        terminal_rows: dict[tuple[str, str], list[tuple[Any, str]]] = defaultdict(list)
        retries: dict[str, int] = defaultdict(int)
        run_starts: dict[str, int] = defaultdict(int)
        for row in ordered:
            topic = str(row["topic"])
            ids = _trace_ids(row)
            if topic == "task.retry" and ids.get("task_id"):
                retries[ids["task_id"]] += 1
            if topic == "run.started" and ids.get("run_id"):
                run_starts[ids["run_id"]] += 1
            status = _TRACE_TERMINAL_TOPICS.get(topic)
            if status is None:
                continue
            if topic.startswith("task."):
                scope, key = "task", ids.get("task_id")
            else:
                scope, key = "run", ids.get("run_id")
            if key is not None:
                terminal_rows[(scope, key)].append((row, status))

        winning: dict[str, str] = {}
        superseded: set[str] = set()
        outcome_records: list[tuple[str, int, TraceOutcome]] = []
        for (scope, key), items in terminal_rows.items():
            last_row, last_status = items[-1]
            winning[str(last_row["id"])] = last_status
            for row, _status in items[:-1]:
                superseded.add(str(row["id"]))
            attempts = retries[key] + 1 if scope == "task" else max(1, run_starts[key])
            outcome_records.append((
                str(last_row["created_at"]),
                int(last_row["seq"]),
                TraceOutcome(
                    scope=scope,
                    id=key,
                    status=last_status,
                    topic=str(last_row["topic"]),
                    event_id=str(last_row["id"]),
                    terminal_events=len(items),
                    attempts=attempts,
                ),
            ))
        outcome_records.sort(key=lambda item: (item[0], item[1]))
        outcomes = [item[2] for item in outcome_records]
        task_outcomes = [outcome for outcome in outcomes if outcome.scope == "task"]
        final = next((outcome for outcome in task_outcomes if outcome.id == seed_text), None)
        if final is None and task_outcomes:
            final = task_outcomes[-1]

        # One logical delivery per idempotency key. A replay or a
        # duplicate-suppressed receipt is counted as a duplicate, never billed.
        delivery_state: dict[str, TraceDelivery] = {}
        for row in ordered:
            topic = str(row["topic"])
            if topic not in _DELIVERY_TOPICS:
                continue
            ids = _trace_ids(row)
            inner = _trace_payload(row)
            key = _trace_display_delivery_key(
                ids, _trace_delivery_key(ids, inner, str(row["id"]))
            )
            record = delivery_state.get(key)
            if record is None:
                record = TraceDelivery(key=key, channel=_trace_channel(inner))
                delivery_state[key] = record
            elif record.channel is None:
                record.channel = _trace_channel(inner)
            if topic.endswith("duplicate_suppressed"):
                record.duplicates += 1
            elif topic.endswith("failed") or topic.endswith("nowhere"):
                record.failures += 1
            else:
                record.receipts += 1
        for record in delivery_state.values():
            record.billed = 1 if record.receipts else 0
        deliveries = sorted(delivery_state.values(), key=lambda item: item.key)

        # Entries are the bounded, safe projection. Only allowlisted ids and
        # topic/status vocabulary survive; prompt/output/command/error/target
        # fields are never read into an entry.
        receipts_seen: dict[str, int] = defaultdict(int)
        entries: list[TraceEntry] = []
        for row in ordered[:events_cap]:
            topic = str(row["topic"])
            ids = _trace_ids(row)
            inner = _trace_payload(row)
            duplicate = False
            if topic in _DELIVERY_TOPICS:
                key = _trace_display_delivery_key(
                    ids, _trace_delivery_key(ids, inner, str(row["id"]))
                )
                if topic.endswith("duplicate_suppressed"):
                    duplicate = True
                elif not (topic.endswith("failed") or topic.endswith("nowhere")):
                    receipts_seen[key] += 1
                    duplicate = receipts_seen[key] > 1
            display_ids = {
                field: _trace_display_id(field, value) for field, value in ids.items()
            }
            entry_ids = dict(
                sorted(
                    display_ids.items(),
                    key=lambda item: (_TRACE_ID_PRIORITY.get(item[0], 99), item[0]),
                )[: self._MAX_TRACE_IDS_PER_ENTRY]
            )
            source = str(row["source"])
            entries.append(TraceEntry(
                event_id=str(row["id"]),
                topic=topic if _SAFE_TOPIC.match(topic) else "other",
                source=source if _SAFE_TOPIC.match(source) else "other",
                at=_trace_at(row["created_at"]),
                kind=_trace_kind(topic),
                ids=entry_ids,
                duration_ms=_trace_duration(inner),
                outcome=winning.get(str(row["id"])),
                superseded=str(row["id"]) in superseded,
                duplicate=duplicate,
            ))

        summary: dict[str, set[str]] = defaultdict(set)
        distinct: dict[str, int] = {}
        redacted = 0
        for row in ordered:
            for field, value in _trace_ids(row).items():
                summary[_trace_dimension(field)].add(_trace_display_id(field, value))
            inner = _trace_payload(row)
            for field in _TRACE_ID_FIELDS:
                raw = inner.get(field)
                if raw is not None and _trace_safe_id(raw) is None:
                    redacted += 1
            raw_correlation = row["correlation_id"] if "correlation_id" in row.keys() else None
            if raw_correlation is not None and _trace_safe_id(raw_correlation) is None:
                redacted += 1
        for dimension, values in summary.items():
            distinct[dimension] = len(values)
        dropped: dict[str, int] = {}
        ids_summary: dict[str, list[str]] = {}
        for dimension in sorted(summary):
            values = sorted(summary[dimension])
            if len(values) > ids_cap:
                dropped[f"ids.{dimension}"] = len(values) - ids_cap
                values = values[:ids_cap]
            ids_summary[dimension] = values

        counts: dict[str, int] = {
            "events": len(ordered),
            "entries": len(entries),
            "terminal_events": sum(len(items) for items in terminal_rows.values()),
            "superseded_terminals": len(superseded),
            "outcomes": len(outcomes),
            "deliveries": len(deliveries),
            "billed_deliveries": sum(item.billed for item in deliveries),
            "duplicate_deliveries": sum(item.duplicates for item in deliveries),
            "failed_deliveries": sum(item.failures for item in deliveries),
        }
        for dimension, total in distinct.items():
            counts[f"ids.{dimension}"] = total
        for entry in entries:
            counts[f"kind.{entry.kind}"] = counts.get(f"kind.{entry.kind}", 0) + 1

        self._trace_builds += 1
        if truncated:
            self._trace_truncations += 1
        return TraceReport(
            seed=_trace_safe_id(seed_text) or "<redacted>",
            since=_trace_at(since),
            until=_trace_at(ordered[-1]["created_at"]) if ordered else None,
            entries=entries,
            outcomes=outcomes,
            deliveries=deliveries,
            final=final,
            ids=ids_summary,
            counts=counts,
            scanned=scanned,
            truncated=truncated,
            dropped=dropped,
            redacted_ids=redacted,
        )

    # ------------------------------------------------------------------
    # Keyset pagination over durable history
    # ------------------------------------------------------------------
    @staticmethod
    def encode_cursor(created_at: str, seq: int) -> str:
        """Encode a ``(created_at, rowid)`` keyset as an opaque URL-safe token."""
        raw = json.dumps({"t": created_at, "s": int(seq)}, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @staticmethod
    def decode_cursor(cursor: str) -> tuple[str, int]:
        """Decode a cursor, raising ``ValueError`` for malformed/foreign tokens."""
        if not isinstance(cursor, str) or not cursor or len(cursor) > 512:
            raise ValueError("malformed event cursor")
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            raw = base64.b64decode(padded, altchars=b"-_", validate=True)
            value = json.loads(raw.decode("utf-8"))
            if not isinstance(value, dict) or set(value) != {"t", "s"}:
                raise ValueError("malformed event cursor")
            created_at, seq = value["t"], value["s"]
            if not isinstance(created_at, str) or not created_at:
                raise ValueError("malformed event cursor")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
                raise ValueError("malformed event cursor")
            return created_at, seq
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("malformed event cursor") from exc

    @staticmethod
    def _page_filters(
        topic: str | None,
        topic_prefix: str | None,
        source: str | None,
        correlation_id: str | None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if topic:
            clauses.append("topic=?")
            params.append(topic)
        if topic_prefix:
            clauses.append("topic LIKE ? ESCAPE '\\'")
            params.append(topic_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if source:
            clauses.append("source=?")
            params.append(source)
        if correlation_id is not None:
            clauses.append("correlation_id=?")
            params.append(correlation_id)
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), params

    async def count(
        self,
        topic: str | None = None,
        topic_prefix: str | None = None,
        source: str | None = None,
        correlation_id: str | None = None,
    ) -> int:
        """Count durable events matching the filters (independent of any cursor)."""
        where, params = self._page_filters(topic, topic_prefix, source, correlation_id)
        row = await db.fetchone("SELECT COUNT(*) AS n FROM events" + where, params)
        return int(row["n"]) if row else 0

    async def page(
        self,
        topic: str | None = None,
        topic_prefix: str | None = None,
        source: str | None = None,
        correlation_id: str | None = None,
        limit: int = 100,
        cursor: str | None = None,
        direction: str = "before",
    ) -> EventPage:
        """Return one bounded, keyset-paginated page of durable events.

        ``before`` walks newest-first (for "load older"); ``after`` walks
        oldest-first. Ordering is by ``(created_at, rowid)`` so events created in
        the same instant keep insertion order. The total is computed over the
        filters, never over the page, and cursors are opaque and validated.
        """
        if direction not in ("before", "after"):
            raise ValueError("direction must be 'before' or 'after'")
        try:
            bounded = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        bounded = max(1, min(bounded, self._MAX_HISTORY))
        where, params = self._page_filters(topic, topic_prefix, source, correlation_id)
        keyset = self.decode_cursor(cursor) if cursor is not None else None
        sql = "SELECT rowid AS seq, created_at, payload FROM events" + where
        if keyset is not None:
            comparator = "<" if direction == "before" else ">"
            sql += (" WHERE " if not where else " AND ")
            sql += f"(created_at {comparator} ? OR (created_at = ? AND rowid {comparator} ?))"
            params.extend([keyset[0], keyset[0], keyset[1]])
        sql += (
            " ORDER BY created_at DESC, rowid DESC LIMIT ?"
            if direction == "before"
            else " ORDER BY created_at ASC, rowid ASC LIMIT ?"
        )
        params.append(bounded + 1)
        rows = await db.fetchall(sql, params)
        has_more = len(rows) > bounded
        rows = rows[:bounded]
        events: list[Event] = []
        for row in rows:
            try:
                events.append(Event.model_validate_json(event_json(row["payload"])))
            except Exception as exc:  # noqa: BLE001 - one bad row must not hide the rest
                self._log.warning(
                    "skipping malformed event history row",
                    extra={"error": str(exc)},
                )
        total = await self.count(topic, topic_prefix, source, correlation_id)
        return EventPage(
            events=events,
            total=total,
            next_cursor=self.encode_cursor(rows[-1]["created_at"], rows[-1]["seq"]) if has_more and rows else None,
            prev_cursor=self.encode_cursor(rows[0]["created_at"], rows[0]["seq"]) if rows else None,
            has_more=has_more,
        )

    async def wait_for(
        self,
        topic: str,
        timeout: float = 30.0,
        predicate: Callable[[Event], bool] | None = None,
    ) -> Event:
        """Wait for one matching event. Useful for tests and coordination."""
        future: asyncio.Future[Event] = asyncio.get_running_loop().create_future()

        async def handler(event: Event) -> None:
            if predicate is None or predicate(event):
                if not future.done():
                    future.set_result(event)

        self.subscribe(topic, handler)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self.unsubscribe(topic, handler)

    # ------------------------------------------------------------------
    # Durable subscriptions, outbox flush and delivery drain
    # ------------------------------------------------------------------
    async def subscribe_durable(
        self, name: str, topic: str, handler: Handler | None = None, *, replay: bool = True
    ) -> Handler | None:
        """Attach a named, restart-safe subscriber and register it in SQLite.

        The name is the durable identity: after a restart the application calls
        this again with the same name and a new handler; the persisted cursor
        causes events emitted while the process was down to be replayed once.
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("durable subscription name is required")
        if not isinstance(topic, str) or not topic.strip():
            raise ValueError("durable subscription topic is required")
        if handler is not None and not callable(handler):
            raise TypeError("handler must be callable")
        self._durable_topics[name] = topic
        if handler is None:
            self._durable_handlers.pop(name, None)
        else:
            self._durable_handlers[name] = handler
        if self._persist:
            try:
                await self._outbox.register_subscription(name, topic)
            except Exception as exc:  # noqa: BLE001 - in-process registration still works
                self._durability_errors += 1
                self._log.warning("durable subscription not persisted", extra={"error": str(exc)})
            if replay:
                await self.replay_subscriptions(names=(name,))
        return handler

    def unsubscribe_durable(self, name: str) -> None:
        """Detach the local handler without discarding its durable cursor."""
        self._durable_handlers.pop(name, None)
        self._durable_topics.pop(name, None)

    async def delete_durable_subscription(self, name: str) -> None:
        """Remove a durable registration and all of its delivery records."""
        self.unsubscribe_durable(name)
        if not self._persist:
            return
        try:
            await self._outbox.delete_subscription(name)
        except Exception as exc:  # noqa: BLE001 - best effort, logged explicitly
            self._durability_errors += 1
            self._log.warning("durable subscription removal failed", extra={"error": str(exc)})

    async def set_subscription_enabled(self, name: str, enabled: bool) -> None:
        if self._persist:
            await self._outbox.set_subscription_enabled(name, enabled)

    async def durable_subscriptions(self) -> list[dict[str, Any]]:
        if not self._persist:
            return [
                {"name": name, "topic": topic, "enabled": True,
                 "cursor_created_at": None, "cursor_seq": None}
                for name, topic in self._durable_topics.items()
            ]
        try:
            return normalize_subscriptions(await self._outbox.list_subscriptions())
        except Exception as exc:  # noqa: BLE001
            self._durability_errors += 1
            self._log.warning("subscription listing failed", extra={"error": str(exc)})
            return []

    async def _attempt_delivery(
        self, name: str, event_id: str, handler: Handler,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> str:
        """Claim and run one durable delivery, persisting its terminal state."""
        try:
            if not await self._outbox.claim_delivery(name, event_id, max_attempts):
                return "skipped"  # already delivered, in flight or exhausted
            row = await db.fetchone(
                "SELECT * FROM event_deliveries WHERE subscription=? AND event_id=?",
                (name, event_id),
            )
        except Exception as exc:  # noqa: BLE001
            self._durability_errors += 1
            self._log.warning("delivery claim failed", extra={"error": str(exc)})
            return "storage_error"
        if row is None:
            return "missing"
        attempts = int(row["attempts"]) + 1
        error: str | None = None
        try:
            await self._invoke(handler, Event.model_validate_json(event_json(row["payload"])))
        except Exception as exc:  # noqa: BLE001 - failures are durable state, not just logs
            error = f"{type(exc).__name__}: {exc}"
            status = "failed" if attempts >= max_attempts else "pending"
            self._log.warning(
                "event delivery failed",
                extra={"event": row["topic"], "subscription": name, "error": error},
            )
        else:
            status = "delivered"
        try:
            await self._outbox.mark_delivery(
                name, event_id, status=status, attempts=attempts, error=error
            )
        except Exception as exc:  # noqa: BLE001
            self._durability_errors += 1
            self._log.warning("delivery status write failed", extra={"error": str(exc)})
            return "storage_error"
        if status == "delivered" and int(row["seq"] or 0) > 0:
            try:
                await self._outbox.advance_cursor(name, row["created_at"], int(row["seq"]))
            except Exception as exc:  # noqa: BLE001 - dedupe key still prevents duplicates
                self._durability_errors += 1
                self._log.warning("subscription cursor write failed", extra={"error": str(exc)})
        return status

    async def replay_subscriptions(
        self, *, names: tuple[str, ...] | None = None, limit: int = 100
    ) -> dict[str, int]:
        """Queue and attempt persisted events after each subscription cursor."""
        stats = {"subscriptions": 0, "enqueued": 0, "delivered": 0, "pending": 0,
                 "failed": 0, "skipped": 0, "no_handler": 0, "errors": 0}
        if not self._persist:
            return stats
        self._draining_depth += 1
        try:
            try:
                rows = await self._outbox.list_subscriptions(enabled_only=True)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                self._log.warning("replay listing failed", extra={"error": str(exc)})
                return stats
            for row in rows:
                name = str(row["name"])
                if names is not None and name not in names:
                    continue
                handler = self._durable_handlers.get(name)
                if handler is None:
                    stats["no_handler"] += 1
                    continue
                stats["subscriptions"] += 1
                pattern = str(row["topic"])
                sql = "SELECT rowid AS seq, id, topic, payload, created_at FROM events WHERE 1=1"
                params: list[Any] = []
                if pattern.endswith(".*"):
                    prefix = pattern[:-1].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    sql += " AND topic LIKE ? ESCAPE '\\'"
                    params.append(prefix + "%")
                else:
                    sql += " AND topic=?"
                    params.append(pattern)
                if row["cursor_seq"] is not None:
                    cursor_at = str(row["cursor_created_at"])
                    sql += " AND (created_at > ? OR (created_at = ? AND rowid > ?))"
                    params.extend([cursor_at, cursor_at, int(row["cursor_seq"])])
                sql += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
                params.append(max(1, min(int(limit), self._MAX_HISTORY)))
                try:
                    events = await db.fetchall(sql, params)
                except Exception as exc:  # noqa: BLE001
                    stats["errors"] += 1
                    self._log.warning("replay query failed", extra={"error": str(exc)})
                    continue
                for item in events:
                    try:
                        stats["enqueued"] += int(
                            await self._outbox.enqueue_delivery(
                                name, str(item["id"]), str(item["topic"]),
                                str(item["payload"]), int(item["seq"]), str(item["created_at"]),
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        stats["errors"] += 1
                        self._log.warning("replay enqueue failed", extra={"error": str(exc)})
                        continue
                    status = await self._attempt_delivery(name, str(item["id"]), handler)
                    stats[status] = stats.get(status, 0) + 1
        finally:
            self._draining_depth -= 1
        return stats

    async def drain_outbox(
        self, *, limit: int = 50, max_attempts: int = MAX_ATTEMPTS
    ) -> dict[str, int]:
        """Flush outboxed events into durable history with bounded retries."""
        stats = {"claimed": 0, "flushed": 0, "retryable": 0, "failed": 0, "errors": 0}
        if not self._persist:
            return stats
        self._draining_depth += 1
        try:
            try:
                rows = await self._outbox.claim_events(max(1, min(int(limit), 500)))
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                self._log.warning("outbox claim failed", extra={"error": str(exc)})
                return stats
            stats["claimed"] = len(rows)
            for row in rows:
                try:
                    await db.execute(
                        "INSERT OR IGNORE INTO events(id,topic,source,payload,correlation_id,created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (row["id"], row["topic"], row["source"], row["payload"],
                         row["correlation_id"], row["created_at"]),
                    )
                    seq_row = await db.fetchone(
                        "SELECT rowid AS seq FROM events WHERE id=?", (row["id"],)
                    )
                    seq = int(seq_row["seq"]) if seq_row else 0
                    await self._outbox.mark_event(row["id"], "processed", seq=seq)
                    if seq > 0:
                        for delivery in await self._outbox.delivered_without_seq(row["id"], seq):
                            name = str(delivery["subscription"])
                            await self._outbox.update_delivery_seq(row["id"], seq)
                            await self._outbox.advance_cursor(name, row["created_at"], seq)
                    stats["flushed"] += 1
                except Exception as exc:  # noqa: BLE001 - keep the row retryable
                    attempts = int(row["attempts"]) + 1
                    status = "failed" if attempts >= max_attempts else "pending"
                    try:
                        await self._outbox.mark_event(
                            row["id"], status, error=f"{type(exc).__name__}: {exc}",
                            attempts=attempts,
                        )
                    except Exception as mark_exc:  # noqa: BLE001
                        stats["errors"] += 1
                        self._log.warning("outbox status write failed", extra={"error": str(mark_exc)})
                    stats["failed" if status == "failed" else "retryable"] += 1
        finally:
            self._draining_depth -= 1
        return stats

    async def drain_deliveries(
        self, *, limit: int = 20, subscription: str | None = None,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> dict[str, int]:
        """Retry pending durable deliveries; failures dead-letter after the cap."""
        stats: dict[str, int] = {"claimed": 0, "no_handler": 0, "errors": 0}
        if not self._persist:
            return stats
        self._draining_depth += 1
        try:
            try:
                rows = await self._outbox.pending_deliveries(
                    subscription, max(1, min(int(limit), 500))
                )
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                self._log.warning("delivery listing failed", extra={"error": str(exc)})
                return stats
            stats["claimed"] = len(rows)
            for row in rows:
                handler = self._durable_handlers.get(str(row["subscription"]))
                if handler is None:
                    stats["no_handler"] += 1
                    continue
                status = await self._attempt_delivery(
                    str(row["subscription"]), str(row["event_id"]), handler, max_attempts
                )
                stats[status] = stats.get(status, 0) + 1
        finally:
            self._draining_depth -= 1
        return stats

    async def drain(
        self, *, limit: int = 50, max_attempts: int = MAX_ATTEMPTS
    ) -> dict[str, Any]:
        """Single public hook for the app loop: flush, replay, then retry."""
        return {
            "outbox": await self.drain_outbox(limit=limit, max_attempts=max_attempts),
            "replay": await self.replay_subscriptions(limit=limit),
            "deliveries": await self.drain_deliveries(limit=limit, max_attempts=max_attempts),
        }

    async def stats(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "outbox_write_failures": self._outbox_write_failures,
            "durability_errors": self._durability_errors,
            "aggregated_events": self._aggregated_events,
            "trace_builds": self._trace_builds,
            "trace_truncations": self._trace_truncations,
            "attached_subscriptions": len(self._durable_handlers),
        }
        if self._persist:
            try:
                result.update(await self._outbox.stats())
            except Exception as exc:  # noqa: BLE001
                result["stats_error"] = str(exc)
        return result
