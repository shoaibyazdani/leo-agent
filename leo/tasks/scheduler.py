"""Durable scheduler: interval jobs, cron-lite expressions and event triggers."""

from __future__ import annotations

import inspect
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .. import db
from ..config import Settings
from ..contracts import TaskRecord, TaskStatus, new_id
from ..events import Event, EventBus
from ..logging import get_logger
from ..schedules.clock import Clock, SystemClock
from ..schedules.lease import SchedulerLease

_LOG = get_logger("tasks.scheduler")

_EVERY = re.compile(
    r"^@every\s+(\d+(?:\.\d+)?)\s*"
    r"(s|sec|secs|second|seconds|m|min|mins|minute|minutes"
    r"|h|hour|hours|d|day|days|w|week|weeks)?$",
    re.IGNORECASE,
)

_FIELD_LIMITS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
# Three-letter aliases accepted in the month and weekday fields, so "mon-fri"
# and "jan-mar" work instead of dying on int(). Sunday is 0, matching cron.
_MONTH_NAMES = {
    name: index
    for index, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_WEEKDAY_NAMES = {
    name: index
    for index, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))
}


def _field_int(token: str, index: int, expression: str) -> int:
    """Parse one cron field token as a number, or a month/weekday name."""
    text = token.strip().lower()
    if not text:
        raise ValueError(f"empty cron field in {expression!r}")
    if index == 3 and text[:3] in _MONTH_NAMES:
        return _MONTH_NAMES[text[:3]]
    if index == 4 and text[:3] in _WEEKDAY_NAMES:
        return _WEEKDAY_NAMES[text[:3]]
    try:
        return int(text)
    except ValueError:
        raise ValueError(
            f"invalid cron field value in {expression!r}: {token!r} "
            "(use a number, or a three-letter name such as mon or jan)"
        ) from None
# A tick that is late by more than this many occurrences records a truncation
# event instead of creating an unbounded backlog of historical tasks.
_MAX_CATCHUP = 10


def as_utc(value: datetime | str | None) -> datetime:
    """Normalize a datetime/ISO string to an aware UTC datetime."""
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value)
    else:
        parsed = value
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def every_interval(expression: str) -> timedelta | None:
    match = _EVERY.match(expression.strip())
    if not match:
        return None
    amount = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    if unit.startswith("w"):
        multiplier = 604800.0
    elif unit.startswith("d"):
        multiplier = 86400.0
    elif unit.startswith("m"):
        multiplier = 60.0
    elif unit.startswith("h"):
        multiplier = 3600.0
    else:
        multiplier = 1.0
    delta = timedelta(seconds=amount * multiplier)
    if delta <= timedelta(0):
        # A zero-length period would make next_run() return `after` itself.
        # During catch-up that yields an endless (un-cancellable) loop and
        # schedules that never advance their next_run_at.
        raise ValueError(f"@every interval must be positive: {expression!r}")
    return delta


def parse_cron(expression: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    """Parse a five-field cron-lite expression into minute/hour/day/month/weekday sets."""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have 5 fields: {expression!r}")
    parsed: list[set[int]] = []
    for index, (field, (low, high)) in enumerate(zip(fields, _FIELD_LIMITS)):
        max_input = 7 if index == 4 else high
        values: set[int] = set()
        for part in field.split(","):
            base, _, step_text = part.partition("/")
            step = int(step_text) if step_text else 1
            if step <= 0:
                raise ValueError(f"invalid cron step in {expression!r}")
            if base == "*":
                start, end = low, high
            elif "-" in base:
                first, last = base.split("-", 1)
                start, end = _field_int(first, index, expression), _field_int(
                    last, index, expression
                )
            else:
                start = _field_int(base, index, expression)
                if step_text and index == 4 and start == 7:
                    # Weekday 7 is Sunday (0); "7/2" must expand from 0.
                    start = 0
                # "5/10" means 5, 15, 25, ...; without this the step yielded
                # a single value and the job ran at 1/10th of its frequency.
                end = high if step_text else start
            if not low <= start <= max_input or not low <= end <= max_input:
                # Validate bounds before expanding range() so huge malformed ranges
                # (e.g. "0-999999999 * * * *") fail in O(1) without allocating.
                raise ValueError(f"cron field out of range in {expression!r}: {part!r}")
            if start > end:
                raise ValueError(f"invalid cron range in {expression!r}")
            values.update(range(start, end + 1, step))
        if index == 4:
            # Cron allows 7 as an alias for Sunday.
            values = {0 if value == 7 else value for value in values}
        parsed.append(values)
    return tuple(parsed)  # type: ignore[return-value]


def _cron_matches_day(moment: datetime, days: set[int], weekdays: set[int]) -> bool:
    """Whether the date part of ``moment`` satisfies the day/weekday fields."""
    dow = (moment.weekday() + 1) % 7
    days_restricted = days != set(range(1, 32))
    dow_restricted = weekdays != set(range(7))
    if days_restricted and dow_restricted:
        return moment.day in days or dow in weekdays
    if days_restricted:
        return moment.day in days
    if dow_restricted:
        return dow in weekdays
    return True


def next_run(
    kind: str, expression: str, after: datetime, timezone_name: str | None = None
) -> datetime:
    """Return the first run strictly after ``after`` for a schedule definition.

    ``timezone_name`` is the IANA zone the schedule was created in. A cron
    expression is wall-clock text ("0 19 * * *" = 19:00 where the user lives),
    so it must be advanced in that zone and converted back to UTC. Without this
    the stored zone was ignored on every advance: a 19:00 PKT job fired at
    19:00 UTC (midnight locally), and only its first run was correct.
    """
    if expression.strip().lower().startswith("@every"):
        delta = every_interval(expression)
        if delta is None:
            raise ValueError(f"invalid @every expression: {expression!r}")
        return after + delta
    if kind == "interval":
        try:
            seconds = float(expression)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid interval: {expression!r}") from exc
        if seconds <= 0:
            raise ValueError("interval seconds must be positive")
        delta = timedelta(seconds=seconds)
        if delta <= timedelta(0):
            # timedelta has microsecond resolution; a smaller period would
            # round to zero and stall the schedule forever.
            raise ValueError("interval seconds must be at least one microsecond")
        return after + delta
    zone = _zone_for(timezone_name)
    if zone is not None:
        # Advance in the schedule's wall clock, then answer in UTC. A naive
        # value is a UTC instant here (every stored timestamp is UTC), so it is
        # annotated first: astimezone() on a naive value would read it in the
        # host's local zone and shift the whole schedule.
        after_utc = after.replace(tzinfo=timezone.utc) if after.tzinfo is None else after
        local_after = after_utc.astimezone(zone)
        return _next_cron_in_zone(kind, expression, after_utc, local_after, zone)
    fields = parse_cron(expression)
    minutes, hours, days, months, weekdays = fields
    start = after.replace(second=0, microsecond=0)
    day = start.replace(hour=0, minute=0)
    ordered_hours = sorted(hours)
    ordered_minutes = sorted(minutes)
    # Walk by day, not by minute: a leap-day expression (0 0 29 2 *) can only
    # match once every four years, so the old 366-day minute sweep made it
    # permanently unschedulable. The window must span a full leap cycle.
    for _ in range(366 * 4 + 1):
        if day.month in months and _cron_matches_day(day, days, weekdays):
            for hour in ordered_hours:
                for minute in ordered_minutes:
                    candidate = day.replace(hour=hour, minute=minute)
                    if candidate > after:
                        return candidate
        day += timedelta(days=1)
    raise ValueError(f"no matching time found for cron expression: {expression!r}")


def _zone_for(timezone_name: str | None):
    """The schedule's IANA zone, or None when it has none (legacy rows)."""
    name = str(timezone_name or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - a bad zone must not stop the scheduler
        # Falling back to UTC runs the job at the wrong hour, which is exactly
        # the bug this path exists to fix. Keep the scheduler alive, but say so.
        _LOG.warning(
            "schedule timezone is not a valid IANA name; advancing in UTC",
            extra={"timezone": name[:64]},
        )
        return None


def _next_cron_in_zone(
    kind: str,
    expression: str,
    after: datetime,
    local_after: datetime,
    zone,
) -> datetime:
    """First occurrence after ``after`` for a cron read in ``zone``.

    Reuses the same day-walk matcher as the UTC path so a leap-day expression
    and a weekday restriction behave identically; only the wall clock differs.
    """
    minutes, hours, days, months, weekdays = parse_cron(expression)
    start = local_after.replace(second=0, microsecond=0)
    day = start.replace(hour=0, minute=0)
    ordered_hours = sorted(hours)
    ordered_minutes = sorted(minutes)
    after_utc = after if after.tzinfo else after.replace(tzinfo=timezone.utc)
    for _ in range(366 * 4 + 1):
        if day.month in months and _cron_matches_day(day, days, weekdays):
            best: datetime | None = None
            for hour in ordered_hours:
                for minute in ordered_minutes:
                    wall = day.replace(hour=hour, minute=minute, tzinfo=None)
                    # A DST fold makes one wall clock occur twice (01:30 EDT and
                    # 01:30 EST). Collect all valid instants on this day so the
                    # earliest instant strictly after ``after`` wins even when
                    # multiple minutes match. Only probe fold=1 when fold=0
                    # round-trips to ``wall`` so spring-forward gaps never jump
                    # backward into the pre-gap hour.
                    first = wall.replace(tzinfo=zone, fold=0).astimezone(timezone.utc)
                    candidates = [first]
                    if first.astimezone(zone).replace(tzinfo=None) == wall:
                        second = wall.replace(tzinfo=zone, fold=1).astimezone(timezone.utc)
                        if second != first:
                            candidates.append(second)
                    for instant in candidates:
                        if instant > after_utc and (best is None or instant < best):
                            best = instant
            if best is not None:
                return best
        day += timedelta(days=1)
    raise ValueError(f"no matching time found for cron expression: {expression!r}")


def _advance_past_due(
    kind: str, expression: str, cursor: datetime, moment: datetime,
    timezone_name: str | None = None,
) -> tuple[datetime, int]:
    """Return the first occurrence after ``moment`` and the number skipped.

    Fixed-period schedules advance arithmetically: iterating next_run() for a
    very short period (e.g. ``@every 0.001s``) could require millions of steps
    to skip a backlog. Cron expressions have no fixed period and use next_run().
    """
    delta: timedelta | None = None
    if expression.strip().lower().startswith("@every"):
        delta = every_interval(expression)
    elif kind == "interval":
        try:
            seconds = float(expression)
        except (TypeError, ValueError):
            seconds = 0.0
        delta = timedelta(seconds=seconds) if seconds > 0 else None
    if delta is not None and delta > timedelta(0):
        count = int((moment - cursor) / delta) + 1
        # Correct possible float rounding at the boundaries.
        while cursor + count * delta <= moment:
            count += 1
        while count > 0 and cursor + (count - 1) * delta > moment:
            count -= 1
        return cursor + count * delta, count
    skipped = 0
    while cursor <= moment:
        cursor = next_run(kind, expression, cursor, timezone_name)
        skipped += 1
    return cursor, skipped


class Scheduler:
    """Create tasks from durable schedules and event subscriptions."""

    def __init__(
        self,
        engine: Any,
        settings: Settings,
        events: EventBus,
        clock: Clock | None = None,
        execution: Any = None,
        lease: SchedulerLease | None = None,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.events = events
        # One injectable clock for registration, ticks and manual triggers.
        self.clock = clock or SystemClock()
        # Single-instance guard: a second loop on the same database is refused
        # (or fires nothing once it loses the lease) instead of double-running
        # jobs. The same clock drives the lease's expiry, so tests are
        # deterministic.
        self.lease = lease or SchedulerLease(clock=self.clock)
        # Only a scheduler that went through the lease lifecycle is gated.
        # The app always does; a bare Scheduler in a unit test keeps its old
        # behavior until it opts in with start_lease().
        self._lease_started = False
        # Optional Phase 6 execution registry. It only *preflights* an
        # occurrence (monitor suppression, worker selection); the engine still
        # owns task creation, execution and delivery.
        self.execution = execution
        self._event_handlers: list[tuple[str, Any]] = []
        # Per-process guard against re-emitting terminal events to in-process
        # subscribers. Durable history is deduplicated by deterministic ids.
        self._terminal_events_emitted: set[str] = set()

    def attach_execution(self, execution: Any) -> None:
        """Attach the native execution registry after the app graph is built."""
        self.execution = execution

    # ------------------------------------------------------------------
    # Single-instance lease
    # ------------------------------------------------------------------
    async def start_lease(self) -> Any:
        """Take the scheduler lease or raise :class:`SchedulerLeaseHeld`.

        The app retries in standby unless strict startup is configured.
        """
        record = await self.lease.start()
        self._lease_started = True
        return record

    async def stop_lease(self) -> None:
        """Release the lease on clean shutdown (a crash lets it expire)."""
        try:
            await self.lease.stop()
        finally:
            # Clear the flag even if the release failed: this instance must not
            # keep gating ticks/drain on a lease it no longer has.
            self._lease_started = False

    async def lease_held(self) -> bool:
        """Whether this instance may act as the database's scheduler.

        A bare scheduler that never called :meth:`start_lease` is unguarded and
        counts as held (unit tests and embedded use); once it has opted in, the
        lease must still be ours and unexpired.
        """
        if not self._lease_started:
            return True
        return await self.lease.ensure_held()

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------
    async def _register(
        self,
        name: str,
        kind: str,
        expression: str,
        objective: str,
        payload: dict[str, Any] | None,
        created_by: str | None = None,
        *,
        preserve_due: bool = False,
    ) -> dict[str, Any]:
        if not name or not objective:
            raise ValueError("schedule name and objective are required")
        # A pending schedule proposal already reserves this name through its
        # own partial unique index. Inserting a schedule here would squat it
        # and make the human's later approval fail at commit time.
        reserved = await db.fetchone(
            "SELECT id FROM schedule_proposals WHERE active_name=? "
            "AND status IN ('pending','approved') LIMIT 1",
            (name,),
        )
        if reserved is not None:
            raise ValueError(
                f"schedule name {name!r} is reserved by a pending approval"
            )
        stored = dict(payload or {})
        stored["objective"] = objective
        # The timezone is schedule state, not just a payload detail: every
        # later advance in tick() reads schedules.timezone. Persisting it here
        # keeps a long-running gateway on the same wall clock after the first
        # occurrence (a NULL column silently falls back to UTC).
        timezone_name = str(stored.get("timezone") or "").strip() or None
        now = self.clock.now()
        next_at = next_run(kind, expression, now, timezone_name)
        row = await db.fetchone("SELECT * FROM schedules WHERE name=?", (name,))
        if row is None:
            schedule_id = new_id("sch")
            await db.execute(
                """INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,last_run_at,created_at,
                                        schedule_type,status,updated_at,created_by,timezone)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    schedule_id, name, kind, expression, _dump(stored), 1,
                    next_at.isoformat(), None, now.isoformat(), kind, "active",
                    now.isoformat(), created_by, timezone_name,
                ),
            )
        else:
            schedule_id = row["id"]
            # A re-registration keeps the recorded owner: the name's first
            # creator is the principal removal will compare against.
            await db.execute(
                """UPDATE schedules SET kind=?,expression=?,payload=?,enabled=1,
                          next_run_at=CASE WHEN ? AND enabled=1 AND kind=? AND expression=?
                              AND timezone IS ? AND julianday(next_run_at)<=julianday(?)
                              THEN next_run_at ELSE ? END,
                          schedule_type=?,status='active',updated_at=?,timezone=?
                   WHERE id=?""",
                (
                    kind, expression, _dump(stored), preserve_due, kind, expression,
                    timezone_name, now.isoformat(), next_at.isoformat(), kind,
                    now.isoformat(), timezone_name, schedule_id,
                ),
            )
        return await self.get(name)

    async def register_interval(
        self,
        name: str,
        seconds: float,
        objective: str,
        payload: dict[str, Any] | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        seconds = float(seconds)
        if seconds <= 0:
            raise ValueError("interval seconds must be positive")
        return await self._register(
            name, "interval", str(seconds), objective, payload, created_by
        )

    async def register_cron(
        self,
        name: str,
        expression: str,
        objective: str,
        payload: dict[str, Any] | None = None,
        created_by: str | None = None,
        *,
        preserve_due: bool = False,
    ) -> dict[str, Any]:
        """Register a cron-lite job such as ``*/5 * * * *`` or ``@every 60s``."""
        kind = "interval" if every_interval(expression) is not None else "cron"
        if kind == "cron":
            parse_cron(expression)  # validate early
        return await self._register(
            name, kind, expression, objective, payload, created_by, preserve_due=preserve_due
        )

    async def register(
        self,
        name: str,
        expression: str | float,
        objective: str,
        payload: dict[str, Any] | None = None,
        created_by: str | None = None,
    ) -> dict[str, Any]:
        """Auto-detect a numeric interval, ``@every`` expression or five-field cron."""
        if isinstance(expression, (int, float)):
            return await self.register_interval(
                name, float(expression), objective, payload, created_by
            )
        text = str(expression)
        if text.strip().lower().startswith("@every") or every_interval(text) is not None:
            return await self.register_cron(name, text, objective, payload, created_by)
        try:
            seconds = float(text)
        except ValueError:
            return await self.register_cron(name, text, objective, payload, created_by)
        return await self.register_interval(name, seconds, objective, payload, created_by)

    async def get(self, name: str) -> dict[str, Any]:
        row = await db.fetchone("SELECT * FROM schedules WHERE name=?", (name,))
        if row is None:
            raise KeyError(f"unknown schedule: {name}")
        return _row_to_schedule(row)

    async def retire(
        self,
        identifier: str,
        *,
        principal: str | None = None,
        operator: bool = False,
    ) -> dict[str, Any]:
        """Tombstone, delete and cancel the pending runs of one schedule.

        Accepts the schedule name or its durable id. The undo line names the
        id, so a name with spaces or a later rename cannot retarget it. Runs
        are cancelled in the same transaction as the tombstone/delete: a
        crash leaves either the schedule with its runs or neither.

        When ``principal`` is supplied, the caller must be the operator, the
        schedule's recorded owner, or a legacy row with no owner.
        """
        ref = str(identifier or "").strip()
        # Exact id first: a schedule name must never shadow another schedule's
        # id, or the undo line (which names the id) could retire the wrong row.
        row = (
            await db.fetchone("SELECT * FROM schedules WHERE id=?", (ref,))
            if ref
            else None
        )
        if row is None and ref:
            row = await db.fetchone(
                "SELECT * FROM schedules WHERE name=? ORDER BY created_at LIMIT 1",
                (ref,),
            )
        if row is None:
            raise KeyError(f"unknown schedule: {ref}")
        if principal is not None:
            from ..schedules.service import may_remove_schedule

            owner = row["created_by"] if "created_by" in row.keys() else None
            if not may_remove_schedule(owner, principal=principal, operator=operator):
                raise PermissionError(
                    f"schedule {str(row['name'])!r} belongs to {owner}; only its "
                    "owner or an operator can remove it"
                )
        schedule_id = str(row["id"])
        schedule_name = str(row["name"])
        cancelled: list[str] = []
        async with db.transaction():
            fresh = await db.fetchone(
                "SELECT * FROM schedules WHERE id=?", (schedule_id,)
            )
            if fresh is None:
                raise KeyError(f"unknown schedule: {ref}")
            terminal = tuple(sorted(status.value for status in TaskStatus if status.terminal))
            marks = ",".join("?" for _ in terminal)
            # Both keyings are in use: current tasks carry schedule_id, legacy
            # tasks carry only the schedule name. Terminal history is filtered
            # in SQL so a long-lived schedule does not load its whole history.
            pending = await db.fetchall(
                "SELECT id, status FROM tasks "
                f"WHERE status NOT IN ({marks}) AND ("
                "json_extract(metadata, '$.schedule_id')=? "
                "OR json_extract(metadata, '$.schedule')=?)",
                (*terminal, schedule_id, schedule_name),
            )
            for task in pending:
                try:
                    await self.engine.cancel(str(task["id"]))
                except ValueError:
                    # Raced to a terminal state; nothing left to cancel.
                    continue
                cancelled.append(str(task["id"]))
            await self._retire(fresh, reason="removed by operator")
        return {
            "id": schedule_id,
            "name": str(fresh["name"]),
            "cancelled_runs": cancelled,
        }

    async def list_schedules(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM schedules"
        if enabled_only:
            sql += " WHERE enabled=1"
        sql += " ORDER BY created_at"
        return [_row_to_schedule(row) for row in await db.fetchall(sql)]

    async def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        existing = await self.get(name)
        # Keep the Phase 1 status field aligned with the legacy enabled flag so
        # the partial unique index only reserves names of active schedules.
        # Target the row `get` resolved: a paused legacy duplicate must not be
        # flipped active alongside the row this call actually addressed.
        await db.execute(
            "UPDATE schedules SET enabled=?, status=?, updated_at=? WHERE id=?",
            (
                int(bool(enabled)),
                "active" if enabled else "paused",
                self.clock.now().isoformat(),
                existing["id"],
            ),
        )
        updated = await self.get(name)
        await self.events.emit(
            "schedule.enabled" if enabled else "schedule.disabled",
            name=name,
            enabled=bool(enabled),
        )
        return updated

    async def enable(self, name: str) -> dict[str, Any]:
        return await self.set_enabled(name, True)

    async def disable(self, name: str) -> dict[str, Any]:
        return await self.set_enabled(name, False)

    # ------------------------------------------------------------------
    # Ticking
    # ------------------------------------------------------------------
    async def _scheduled_backlog(self) -> int:
        """Non-terminal tasks created by schedules (durable concurrency gate)."""
        row = await db.fetchone(
            """SELECT COUNT(*) AS n FROM tasks
               WHERE status IN ('created','planning','ready','running','waiting','blocked','verifying')
                 AND json_extract(metadata, '$.schedule') IS NOT NULL"""
        )
        return int(row["n"]) if row else 0

    def _concurrency_limit(self) -> int:
        automation = getattr(self.settings, "automation", None)
        try:
            return max(0, int(getattr(automation, "max_concurrent_tasks", 0) or 0))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _occurrence_payload(row: Mapping[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Extract the objective and engine-create kwargs from a schedule row."""
        payload = _load(row["payload"])
        objective = payload.pop("objective", row["name"])
        # A payload that carries its own message is a reminder, not an
        # objective to delegate: sending it needs no model, and routing it to
        # the agent loop spent tool rounds and then failed the task. Naming the
        # reminder worker here pins the choice in durable data, so a restart
        # cannot silently fall back to the delegation path.
        if any(isinstance(payload.get(key), str) and payload[key].strip()
               for key in ("text", "message", "reminder")):
            payload.setdefault("worker", "reminder")
        create_kwargs: dict[str, Any] = {}
        for key in ("plan", "dependencies", "owner_agent", "resource_limits"):
            if key in payload:
                create_kwargs[key] = payload.pop(key)
        return objective, payload, create_kwargs

    @staticmethod
    def _wants_one_shot(payload: Mapping[str, Any]) -> bool:
        """Whether this schedule should retire after a single occurrence."""
        flag = payload.get("one_shot")
        if isinstance(flag, bool):
            return flag
        if isinstance(flag, str):
            return flag.strip().lower() in ("1", "true", "yes", "on")
        return False

    @classmethod
    def _is_one_shot_row(cls, row: Mapping[str, Any]) -> bool:
        """Migrated rows use ``kind='once'``; legacy runtime rows use payload."""
        keys = row.keys() if hasattr(row, "keys") else ()
        if "kind" in keys and row["kind"] == "once":
            return True
        if "schedule_type" in keys and row["schedule_type"] == "once":
            return True
        return cls._wants_one_shot(_load(row["payload"]))

    @staticmethod
    def _row_get(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
        keys = row.keys() if hasattr(row, "keys") else ()
        return row[key] if key in keys else default

    @classmethod
    def _repeat_limit(cls, row: Mapping[str, Any]) -> int | None:
        """The effective finite run limit, or None for an unlimited schedule."""
        value = cls._row_get(row, "repeat_limit")
        try:
            limit = int(value) if value is not None else None
        except (TypeError, ValueError):
            limit = None
        if limit is not None and limit > 0:
            return limit
        # A migrated one-shot is finite even if a legacy row lost the explicit
        # repeat_limit; preserving its single-occurrence guarantee matters more
        # than treating the missing value as "forever".
        return 1 if cls._is_one_shot_row(row) else None

    async def _retire(self, row: Mapping[str, Any], reason: str) -> None:
        """Tombstone then delete a schedule that must not fire again.

        The tombstone is the inspectable terminal record (queried by schedule
        ID only) and the delete is in the same caller-owned transaction, so a
        crash can never leave a retired row active or a tombstone without the
        removal.
        """
        now = self.clock.now().isoformat()
        created_at = self._row_get(row, "created_at") or now
        await db.execute(
            "INSERT INTO schedule_tombstones("
            "id,schedule_id,name,reason,payload,origin,created_by,created_at,"
            "removed_at,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                new_id("tomb"),
                str(row["id"]),
                str(row["name"]),
                reason,
                str(self._row_get(row, "payload") or "{}"),
                self._row_get(row, "origin"),
                self._row_get(row, "created_by"),
                str(created_at),
                now,
                _dump({"retired": True, "reason": reason}),
            ),
        )
        await db.execute("DELETE FROM schedules WHERE id=?", (row["id"],))
        await self.events.emit(
            "schedule.completed", name=row["name"], schedule_id=row["id"], reason=reason,
        )

    async def _retire_exhausted(self) -> list[str]:
        """Turn terminal finite schedules into tombstones before a tick scan.

        The task engine marks a schedule ``completed``/disabled when its last
        finite terminal task is counted. This sweep is the only place that
        removes such a row, so the schedule lifecycle still has one authority.
        """
        rows = await db.fetchall(
            "SELECT * FROM schedules WHERE status='completed' "
            "OR (repeat_limit IS NOT NULL AND completed_count >= repeat_limit)"
        )
        retired: list[str] = []
        for row in rows:
            async with db.transaction():
                fresh = await db.fetchone(
                    "SELECT * FROM schedules WHERE id=?", (row["id"],)
                )
                if fresh is None:
                    continue
                limit = self._repeat_limit(fresh)
                completed = int(self._row_get(fresh, "completed_count") or 0)
                status = str(self._row_get(fresh, "status") or "active")
                if status != "completed" and not (
                    limit is not None and completed >= limit
                ):
                    continue
                await self._retire(fresh, reason="repeat limit reached")
                retired.append(str(fresh["id"]))
        return retired

    async def _apply_runtime_updates(
        self, schedule_id: str, updates: Mapping[str, Any]
    ) -> None:
        """Commit preflight runtime kv writes inside the occurrence transaction."""
        now = self.clock.now().isoformat()
        for key, value in updates.items():
            text = value if isinstance(value, str) else _dump(value)
            await db.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                "updated_at=excluded.updated_at",
                (f"schedule.runtime:{schedule_id}:{key}", text, now),
            )

    async def _existing_keyed_task(self, keys: list[str]) -> TaskRecord | None:
        """Return the task already claimed under any idempotency key, if live."""
        for key in keys:
            row = await db.fetchone(
                "SELECT value FROM kv WHERE key=?", (f"task:idempotency:{key}",)
            )
            if row is None:
                continue
            task_id = str(row["value"] or "")
            if not task_id:
                continue
            task = await self.engine.get(task_id)
            if task is not None:
                return task
            # A stale claim whose task row is gone must not block a fresh one.
            await db.execute(
                "DELETE FROM kv WHERE key=? AND value=?",
                (f"task:idempotency:{key}", task_id),
            )
        return None

    async def _existing_occurrence_task(
        self, schedule_id: str, name: str, scheduled_for: str
    ) -> TaskRecord | None:
        return await self._existing_keyed_task(
            [
                f"schedule:{schedule_id}:{scheduled_for}",
                # Legacy name-keyed claim: adopt it instead of creating a
                # second task for the same in-flight occurrence.
                f"schedule:{name}:{scheduled_for}",
            ]
        )

    async def _record_occurrence_aliases(
        self, schedule_id: str, name: str, scheduled_for: str, task_id: str
    ) -> None:
        """Write both the schedule-ID key and the legacy name key.

        The dual keys make a downgrade/upgrade or an in-flight pre-migration
        occurrence resolve to the same task; neither key can mint a duplicate.
        """
        now = self.clock.now().isoformat()
        for key in (
            f"task:idempotency:schedule:{schedule_id}:{scheduled_for}",
            f"task:idempotency:schedule:{name}:{scheduled_for}",
        ):
            await db.execute(
                "INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
                (key, task_id, now),
            )

    async def _claim_occurrence(
        self,
        row: Mapping[str, Any],
        cursor: datetime,
        objective: str,
        occurrence_payload: dict[str, Any],
        create_kwargs: dict[str, Any],
    ) -> tuple[TaskRecord | None, bool]:
        """Atomically admit and create one occurrence.

        Runs inside the caller's ``db.transaction``. Returns ``(task, created)``
        where ``created`` is False when a retry adopted the task from a durable
        claim marker or a legacy idempotency key. ``(None, False)`` means the
        finite repeat budget is exhausted and the schedule was retired.
        """
        schedule_id = str(row["id"])
        name = str(row["name"])
        scheduled_for = cursor.isoformat()
        now = self.clock.now().isoformat()
        marker = f"schedule:occurrence:{schedule_id}:{scheduled_for}"

        def _adopt(task: TaskRecord | None) -> tuple[TaskRecord | None, bool]:
            return task, False

        claimed = await db.execute(
            "INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
            (marker, "", now),
        )
        if int(getattr(claimed, "rowcount", 0) or 0) < 1:
            row_marker = await db.fetchone(
                "SELECT value FROM kv WHERE key=?", (marker,)
            )
            task_id = str(row_marker["value"] or "") if row_marker else ""
            if task_id:
                task = await self.engine.get(task_id)
                if task is not None:
                    await self._record_occurrence_aliases(
                        schedule_id, name, scheduled_for, task.id
                    )
                    return _adopt(task)
            # Stale marker (its task is gone): take the occurrence over.
            await db.execute("DELETE FROM kv WHERE key=?", (marker,))
            claimed = await db.execute(
                "INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
                (marker, "", now),
            )
            if int(getattr(claimed, "rowcount", 0) or 0) < 1:
                return _adopt(None)

        # Another process may have retired the row between this tick's scan and
        # its transaction; never resurrect it with a task or a duplicate
        # tombstone.
        exists = await db.fetchone(
            "SELECT 1 AS present FROM schedules WHERE id=?", (schedule_id,)
        )
        if exists is None:
            await db.execute("DELETE FROM kv WHERE key=?", (marker,))
            return _adopt(None)

        limit = self._repeat_limit(row)
        if limit is not None:
            admitted = await db.execute(
                "UPDATE schedules SET claimed_count=claimed_count+1 "
                "WHERE id=? AND claimed_count < ?",
                (schedule_id, limit),
            )
            if int(getattr(admitted, "rowcount", 0) or 0) < 1:
                # No repeat slot left. The durable marker we just wrote must not
                # survive the retirement, or a tombstoned name could not be
                # inspected by its old schedule ID.
                await db.execute("DELETE FROM kv WHERE key=?", (marker,))
                still_there = await db.fetchone(
                    "SELECT 1 AS present FROM schedules WHERE id=?", (schedule_id,)
                )
                if still_there is not None:
                    await self._retire(row, reason="repeat limit reached")
                return _adopt(None)
        else:
            admitted = await db.execute(
                "UPDATE schedules SET claimed_count=claimed_count+1 WHERE id=?",
                (schedule_id,),
            )
            if int(getattr(admitted, "rowcount", 0) or 0) < 1:
                await db.execute("DELETE FROM kv WHERE key=?", (marker,))
                return _adopt(None)

        existing = await self._existing_occurrence_task(
            schedule_id, name, scheduled_for
        )
        if existing is not None:
            task = existing
            created = False
        else:
            metadata = {
                "schedule": name,
                "schedule_id": schedule_id,
                "scheduled_for": scheduled_for,
                "schedule_payload": occurrence_payload,
            }
            task = await self.engine.create(
                objective,
                metadata=metadata,
                idempotency_key=f"schedule:{schedule_id}:{scheduled_for}",
                **create_kwargs,
            )
            created = True
        await db.execute(
            "UPDATE kv SET value=?, updated_at=? WHERE key=?",
            (task.id, now, marker),
        )
        await self._record_occurrence_aliases(
            schedule_id, name, scheduled_for, task.id
        )
        return task, created

    async def tick(self, now: datetime | str | None = None) -> list[TaskRecord]:
        """Create tasks for every enabled schedule due at ``now`` and persist next_run_at.

        Occurrences are anchored to ``scheduled_for`` (not the late tick
        moment), bounded missed occurrences are caught up, and a global
        ``max_concurrent_tasks`` gate defers bursts without losing the due
        occurrence (next_run_at is left untouched when deferred).

        For each schedule every durable mutation - repeat admission, the
        occurrence claim marker, task creation, monitor baseline, cursor and
        counter update, and the aggregate ``schedule.triggered`` event - is one
        ``db.transaction``. The event bus defers delivery until that commit, so
        a rollback leaves neither a phantom event nor a second task.
        """
        moment = as_utc(now) if now is not None else self.clock.now()
        # Only the lease holder fires jobs. A lost/expired lease returns an
        # empty tick (never an exception); drain() is gated the same way, so a
        # second scheduler can neither fire nor dispatch this database's jobs.
        if not await self.lease_held():
            _LOG.warning(
                "scheduler tick skipped: lease not held",
                extra={"owner": self.lease.owner},
            )
            return []
        due: list[TaskRecord] = []
        limit = self._concurrency_limit()
        backlog = await self._scheduled_backlog() if limit else 0
        await self._retire_exhausted()
        rows = await db.fetchall(
            "SELECT * FROM schedules WHERE enabled=1 AND next_run_at IS NOT NULL ORDER BY created_at"
        )
        for row in rows:
            scheduled_for = as_utc(row["next_run_at"])
            if scheduled_for > moment:
                continue
            one_shot = self._is_one_shot_row(row)
            objective, payload, create_kwargs = self._occurrence_payload(row)
            grace_seconds = self._grace_seconds(row)

            # Plan every occurrence first. Preflight is the only network step
            # and must stay outside the write transaction; its monitor baseline
            # is returned as a deferred write and committed with the task.
            cursor = scheduled_for
            skipped = 0
            missed_one_shot = False
            plans: list[tuple[str, datetime, Any]] = []
            baseline_cache: dict[str, Any] = {}
            # ``catch_up: false`` means one occurrence at most: the operator
            # asked not to replay a backlog after downtime. The default keeps
            # the bounded catch-up contract unchanged.
            catch_up = payload.get("catch_up")
            occurrences = (
                1 if one_shot or catch_up is False else _MAX_CATCHUP
            )
            for _ in range(occurrences):
                if cursor > moment:
                    break
                if (
                    grace_seconds is not None
                    and (moment - cursor).total_seconds() > grace_seconds
                ):
                    # Operator late-run policy: an occurrence older than grace
                    # is skipped (not replayed) and the cursor advances. A
                    # one-shot has no recurrence: it is retired as missed
                    # below instead of being dispatched arbitrarily late.
                    plans.append(("skip", cursor, grace_seconds / 60.0))
                    if one_shot:
                        missed_one_shot = True
                        cursor = None  # type: ignore[assignment]
                        break
                    cursor = next_run(
                        row["kind"], row["expression"], cursor, row["timezone"]
                    )
                    continue

                occurrence_objective = objective
                occurrence_payload = dict(payload)
                decision = await self._preflight_occurrence(
                    row,
                    occurrence_payload,
                    cursor,
                    baseline_override=baseline_cache.get(str(row["id"])),
                )
                if decision is not None and decision.baseline_candidate:
                    baseline_cache[str(row["id"])] = decision.baseline_candidate
                if decision is not None:
                    if decision.suppress:
                        plans.append(("suppress", cursor, decision))
                        if one_shot:
                            cursor = None  # type: ignore[assignment]
                            break
                        cursor = next_run(
                        row["kind"], row["expression"], cursor, row["timezone"]
                    )
                        continue
                    if decision.objective:
                        occurrence_objective = str(decision.objective)
                    if decision.worker:
                        occurrence_payload["worker"] = decision.worker
                    if decision.payload_updates:
                        occurrence_payload.update(decision.payload_updates)
                plans.append(
                    ("claim", cursor, (occurrence_objective, occurrence_payload, decision))
                )
                if not one_shot:
                    # A once schedule has no recurrence to compute. Migrated
                    # rows use kind='once', which next_run() cannot parse.
                    cursor = next_run(
                        row["kind"], row["expression"], cursor, row["timezone"]
                    )

            created = 0
            claimed_any = False
            first_task: TaskRecord | None = None
            deferred = False
            retired = False
            async with db.transaction():
                for kind, at, data in plans:
                    if limit and backlog >= limit:
                        await self.events.emit(
                            "schedule.deferred",
                            name=row["name"],
                            scheduled_for=at.isoformat(),
                            reason="max_concurrent_tasks reached",
                        )
                        deferred = True
                        break
                    if kind == "skip":
                        skipped += 1
                        await self.events.emit(
                            "schedule.skipped",
                            name=row["name"],
                            schedule_id=row["id"],
                            scheduled_for=at.isoformat(),
                            reason="outside grace window",
                            grace_minutes=data,
                        )
                        continue
                    if kind == "suppress":
                        decision = data
                        if decision.runtime_updates:
                            await self._apply_runtime_updates(
                                str(row["id"]), decision.runtime_updates
                            )
                        if decision.event_topic:
                            await self.events.emit(
                                decision.event_topic, **decision.event_payload
                            )
                        continue

                    occurrence_objective, occurrence_payload, decision = data
                    if decision is not None:
                        if decision.runtime_updates:
                            await self._apply_runtime_updates(
                                str(row["id"]), decision.runtime_updates
                            )
                        if decision.event_topic:
                            await self.events.emit(
                                decision.event_topic, **decision.event_payload
                            )
                    task, was_created = await self._claim_occurrence(
                        row,
                        at,
                        occurrence_objective,
                        occurrence_payload,
                        create_kwargs,
                    )
                    if task is None:
                        retired = True
                        break
                    due.append(task)
                    claimed_any = True
                    if first_task is None:
                        first_task = task
                    if was_created:
                        created += 1
                        if limit:
                            backlog += 1

                if deferred or retired:
                    # Keep next_run_at so a deferred occurrence is retried; a
                    # retired row no longer exists to update.
                    continue
                if one_shot:
                    # A one-shot schedule exists to fire once. Leaving it
                    # enabled made a delivered reminder repeat on the next due
                    # slot. A suppressed or stale occurrence is still consumed.
                    reason = (
                        "one-shot occurrence created"
                        if claimed_any
                        else "stale one-shot missed"
                        if missed_one_shot
                        else "one-shot occurrence suppressed"
                    )
                    if missed_one_shot:
                        await self.events.emit(
                            "schedule.missed",
                            name=row["name"],
                            schedule_id=row["id"],
                            scheduled_for=scheduled_for.isoformat(),
                            reason="outside grace window",
                        )
                    await self._retire(row, reason=reason)
                    continue
                if cursor is not None and cursor <= moment:
                    # More occurrences were missed than the cap: skip the rest
                    # and record the truncation instead of replaying history.
                    cursor, more = _advance_past_due(
                        row["kind"], row["expression"], cursor, moment, row["timezone"],
                    )
                    skipped += more
                    await self.events.emit(
                        "schedule.catchup_truncated",
                        name=row["name"],
                        skipped=more,
                        next_run_at=cursor.isoformat(),
                    )
                # The occurrence event is persisted inside this same transaction.
                # On retry the durable occurrence marker suppresses a second task
                # and the deterministic event id suppresses a second event.
                if created:
                    await self.events.publish(
                        Event(
                            id=f"schedule-triggered:{row['id']}:{scheduled_for.isoformat()}",
                            topic="schedule.triggered",
                            payload={
                                "name": row["name"],
                                "task_id": first_task.id if first_task else None,
                                "task_count": created,
                                "scheduled_for": scheduled_for.isoformat(),
                                "next_run_at": cursor.isoformat() if cursor else None,
                                "skipped": skipped,
                            },
                        )
                    )
                if cursor is not None:
                    await db.execute(
                        "UPDATE schedules SET last_run_at=?, next_run_at=? WHERE id=?",
                        (moment.isoformat(), cursor.isoformat(), row["id"]),
                    )
        return due

    async def _preflight_occurrence(
        self,
        row: Mapping[str, Any],
        payload: dict[str, Any],
        cursor: datetime,
        *,
        baseline_override: Any = None,
    ) -> Any:
        """Ask the optional execution registry what to do, fail-closed on error."""
        if self.execution is None:
            return None
        preflight = getattr(self.execution, "preflight", None)
        if not callable(preflight):
            return None
        kwargs: dict[str, Any] = {
            "schedule_id": str(row["id"]),
            "name": str(row["name"]),
            "payload": payload,
            "scheduled_for": cursor,
        }
        try:
            parameters = inspect.signature(preflight).parameters
        except (TypeError, ValueError):
            parameters = {}
        if "baseline_override" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            kwargs["baseline_override"] = baseline_override
        try:
            return await preflight(**kwargs)
        except Exception as exc:  # noqa: BLE001 - preflight must not stop the tick
            await self.events.emit(
                "schedule.execution_error",
                name=row["name"],
                schedule_id=row["id"],
                scheduled_for=cursor.isoformat(),
                error=f"{type(exc).__name__}: {exc}",
            )
            return None

    @staticmethod
    def _grace_seconds(row: Mapping[str, Any]) -> float | None:
        """Operator grace window in seconds, or None when unset."""
        try:
            keys = row.keys() if hasattr(row, "keys") else ()
        except TypeError:  # pragma: no cover - defensive
            return None
        if "grace_minutes" not in keys:
            return None
        value = row["grace_minutes"]
        if value is None:
            return None
        try:
            minutes = float(value)
        except (TypeError, ValueError):
            return None
        if minutes < 0:
            return None
        return minutes * 60.0

    async def trigger(
        self, name: str, now: datetime | str | None = None
    ) -> list[TaskRecord]:
        """Create exactly one occurrence of the named schedule at ``now``.

        This API exists for manual, per-schedule triggers. It never runs a
        global tick, so no other schedule can fire as a side effect, and the
        occurrence is anchored to the requested time rather than to a future
        ``next_run_at``. The schedule cursor never moves backwards; normal
        occurrences keep their original cadence after a manual trigger.
        """
        row = await db.fetchone("SELECT * FROM schedules WHERE name=?", (name,))
        if row is None:
            raise KeyError(f"unknown schedule: {name}")
        if not row["enabled"]:
            raise ValueError(f"schedule is disabled: {name}")

        moment = as_utc(now) if now is not None else self.clock.now()
        limit = self._concurrency_limit()
        if limit and await self._scheduled_backlog() >= limit:
            await self.events.emit(
                "schedule.deferred", name=name, scheduled_for=moment.isoformat(),
                reason="max_concurrent_tasks reached",
            )
            return []

        objective, payload, create_kwargs = self._occurrence_payload(row)
        scheduled_for = moment.isoformat()
        one_shot = self._is_one_shot_row(row)
        if one_shot:
            # No recurrence for a migrated/legacy one-shot; it is retired below.
            cursor = moment
        else:
            following = next_run(
                row["kind"], row["expression"], moment, row["timezone"]
            )
            cursor = as_utc(row["next_run_at"]) if row["next_run_at"] else following
            if following > cursor:
                cursor = following
        keys = [
            f"schedule:{row['id']}:manual:{scheduled_for}",
            f"schedule:{row['name']}:manual:{scheduled_for}",
            # Pre-Phase-7 manual triggers used the bare name/instant key.
            f"schedule:{row['name']}:{scheduled_for}",
        ]
        async with db.transaction():
            task = await self._existing_keyed_task(keys)
            if task is None:
                metadata = {
                    "schedule": row["name"],
                    "schedule_id": row["id"],
                    "scheduled_for": scheduled_for,
                    "schedule_payload": payload,
                    # A manual trigger never spends a repeat slot or cadence.
                    "manual_run": True,
                }
                task = await self.engine.create(
                    objective,
                    metadata=metadata,
                    idempotency_key=keys[0],
                    **create_kwargs,
                )
            now = self.clock.now().isoformat()
            for key in keys:
                await db.execute(
                    "INSERT OR IGNORE INTO kv(key,value,updated_at) VALUES(?,?,?)",
                    (f"task:idempotency:{key}", task.id, now),
                )
            await self.events.publish(
                Event(
                    id=f"schedule-triggered:{row['id']}:{scheduled_for}",
                    topic="schedule.triggered",
                    payload={
                        "name": row["name"],
                        "task_id": task.id,
                        "task_count": 1,
                        "scheduled_for": scheduled_for,
                        "next_run_at": cursor.isoformat(),
                        "skipped": 0,
                        "manual_run": True,
                    },
                )
            )
            await db.execute(
                "UPDATE schedules SET last_run_at=?, next_run_at=? WHERE id=?",
                (moment.isoformat(), cursor.isoformat(), row["id"]),
            )
            if one_shot:
                # A manual trigger of a one-shot consumes it, exactly like a
                # scheduled occurrence would.
                await self._retire(row, reason="one-shot triggered manually")
        return [task]

    # ------------------------------------------------------------------
    # Dispatch / delivery drain
    # ------------------------------------------------------------------
    @staticmethod
    def _call_hook(hook: Any, limit: int | None) -> Any:
        """Call an engine hook, passing ``limit`` only when it accepts it."""
        try:
            parameters = inspect.signature(hook).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_limit = "limit" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        return hook(limit=limit) if accepts_limit and limit is not None else hook()

    async def _replay_terminal_events(self, limit: int) -> list[Event]:
        """Emit replay-safe terminal events for scheduled tasks.

        Task lifecycle events are emitted when a worker finishes, but a
        delivery subscriber may be attached later (or the process may restart
        between completion and delivery). These durable, deterministic events
        let the delivery path reconstruct terminal results without replaying
        the task itself. No task state is changed here.
        """
        rows = await db.fetchall(
            """SELECT id,status,metadata,result,completed_at,updated_at FROM tasks
               WHERE status IN ('completed','failed','cancelled')
                 AND json_extract(metadata, '$.schedule') IS NOT NULL
               ORDER BY updated_at DESC LIMIT ?""",
            (max(1, min(int(limit), 1000)),),
        )
        replayed: list[Event] = []
        for row in rows:
            event_id = f"schedule-terminal:{row['id']}:{row['status']}"
            if event_id in self._terminal_events_emitted:
                continue
            metadata = _load(row["metadata"])
            payload = {
                "task_id": row["id"],
                "status": row["status"],
                "schedule": metadata.get("schedule"),
                "scheduled_for": metadata.get("scheduled_for"),
                "schedule_payload": metadata.get("schedule_payload", {}),
                "result": _load(row["result"]),
                "completed_at": row["completed_at"],
            }
            event = Event(id=event_id, topic="schedule.terminal", payload=payload)
            await self.events.publish(event)
            self._terminal_events_emitted.add(event_id)
            replayed.append(event)
        return replayed

    async def _redeliver_terminal(self, limit: int) -> list[str]:
        """Retry delivery for terminal scheduled tasks that still need it.

        ``dispatch_ready`` delivers results immediately after a worker finishes;
        a restart between completion and delivery (or a delivery handler that
        was not registered yet) would otherwise lose the result. Engine
        delivery APIs persist their own receipts, so repeated drains are safe.
        """
        deliver = getattr(self.engine, "deliver_terminal", None) or getattr(
            self.engine, "_deliver_result", None
        )
        if not callable(deliver):
            return []
        rows = await db.fetchall(
            """SELECT id FROM tasks
               WHERE status IN ('completed','failed')
                 AND json_extract(metadata, '$.schedule') IS NOT NULL
               ORDER BY updated_at DESC LIMIT ?""",
            (max(1, min(int(limit), 1000)),),
        )
        redelivered: list[str] = []
        for row in rows:
            task = await self.engine.get(row["id"])
            if task is None:
                continue
            receipts = task.metadata.get("task.delivery") or {}
            if receipts and all(
                isinstance(receipt, Mapping) and receipt.get("status") == "sent"
                for receipt in receipts.values()
            ):
                continue
            try:
                parameters = inspect.signature(deliver).parameters
            except (TypeError, ValueError):
                parameters = {}
            if "task" in parameters or (parameters and "limit" not in parameters):
                await deliver(task)
            else:
                await self._call_hook(deliver, limit)
            redelivered.append(task.id)
        return redelivered

    async def recover_cancelled(self, limit: int = 100) -> list[str]:
        """Settle scheduled tasks whose cancellation outlived a restart.

        A cancellation requested while a worker owned the task leaves the flag
        durable. After a restart there is no in-process claim to observe it, so
        the task would otherwise sit non-terminal forever (and could be
        reclaimed). Finalizing it here makes cancellation absorbing: terminal
        replay may re-emit its event, but nothing resurrects or reruns it.
        """
        rows = await db.fetchall(
            """SELECT id FROM tasks
               WHERE cancellation_requested=1
                 AND status NOT IN ('completed','failed','cancelled')
                 AND json_extract(metadata, '$.schedule') IS NOT NULL
               ORDER BY updated_at LIMIT ?""",
            (max(1, min(int(limit), 1000)),),
        )
        active = getattr(self.engine, "_active_claims", None) or {}
        settled: list[str] = []
        for row in rows:
            task_id = str(row["id"])
            if task_id in active:
                continue  # a live local worker still owns the flag
            try:
                await self.engine.cancel(task_id)
            except (KeyError, ValueError):
                continue
            settled.append(task_id)
        return settled

    async def drain(self, limit: int | None = None) -> dict[str, Any]:
        """Dispatch ready tasks and deliver terminal results via the engine.

        This is the public hook for the scheduler loop and manual run-now
        endpoints. It delegates all task mutation and delivery receipts to the
        task engine's registered worker/delivery APIs: creating or queueing a
        task NEVER completes it, and this method never calls ``complete``.

        Dispatch is gated on the lease exactly like :meth:`tick`: a scheduler
        that lost the lease must not adopt or deliver the holder's tasks. The
        return value keeps its shape with empty work, so callers need no
        special case.
        """
        if not await self.lease_held():
            _LOG.warning(
                "scheduler drain skipped: lease not held",
                extra={"owner": self.lease.owner},
            )
            return {
                "recovered_cancellations": [],
                "dispatch": None,
                "delivery": None,
                "redelivered": [],
                "terminal_events": [],
            }
        dispatch = getattr(self.engine, "dispatch_ready", None)
        if not callable(dispatch):
            raise RuntimeError("task engine has no registered-worker dispatch API (dispatch_ready)")
        batch = limit or 100
        outcome: dict[str, Any] = {
            "recovered_cancellations": await self.recover_cancelled(batch),
            "dispatch": await self._call_hook(dispatch, limit),
            "delivery": None,
            "redelivered": [],
            "terminal_events": [],
        }
        deliver = getattr(self.engine, "deliver_terminal", None)
        if callable(deliver) and deliver is not dispatch:
            outcome["delivery"] = await self._call_hook(deliver, limit)
        else:
            outcome["redelivered"] = await self._redeliver_terminal(batch)
        outcome["terminal_events"] = await self._replay_terminal_events(batch)
        return outcome

    # ------------------------------------------------------------------
    # Event triggers
    # ------------------------------------------------------------------
    def register_event(
        self, topic: str, objective: str, payload: dict[str, Any] | None = None, name: str | None = None
    ) -> Any:
        """Subscribe to a bus topic; each event creates one deduplicated task."""
        trigger_name = name or f"event:{topic}"

        async def handler(event: Event) -> TaskRecord:
            metadata = {
                "event_topic": topic,
                "event_id": event.id,
                "trigger": trigger_name,
                "event_payload": event.payload,
            }
            create_kwargs: dict[str, Any] = {}
            for key in ("owner_agent", "resource_limits"):
                if payload and key in payload:
                    create_kwargs[key] = payload[key]
            task = await self.engine.create(
                objective,
                metadata=metadata,
                idempotency_key=f"event:{topic}:{event.id}",
                **create_kwargs,
            )
            await self.events.emit("schedule.event_triggered", name=trigger_name, topic=topic, task_id=task.id)
            return task

        self.events.subscribe(topic, handler)
        self._event_handlers.append((topic, handler))
        return handler

    # Aliases for callers that prefer the shorter names.
    on_event = register_event
    subscribe_event = register_event

    def unregister_event(self, handler: Any, topic: str | None = None) -> None:
        for registered_topic, registered_handler in list(self._event_handlers):
            if registered_handler is handler and (topic is None or topic == registered_topic):
                self.events.unsubscribe(registered_topic, handler)
                self._event_handlers.remove((registered_topic, handler))


def _dump(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))


def _load(value: Any) -> dict[str, Any]:
    try:
        loaded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _row_to_schedule(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "expression": row["expression"],
        "payload": _load(row["payload"]),
        "enabled": bool(row["enabled"]),
        "next_run_at": row["next_run_at"],
        "last_run_at": row["last_run_at"],
        "created_at": row["created_at"],
        # Removal ownership (service and /schedule) needs the recorded owner.
        "created_by": row["created_by"] if "created_by" in row.keys() else None,
    }
