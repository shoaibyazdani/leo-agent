"""A cron schedule advances in its own timezone, not in UTC.

Unit tests pin ``next_run``; the scheduler-level test drives a real due tick so
the wiring (row["timezone"] reaching the advance) is proven, not assumed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from leo import db
from leo.config import Settings
from leo.events import EventBus
from leo.schedules.clock import FrozenClock
from leo.tasks import DurableTaskEngine, Scheduler
from leo.tasks.scheduler import next_run

KARACHI = ZoneInfo("Asia/Karachi")
NEW_YORK = ZoneInfo("America/New_York")


def test_cron_advances_in_the_schedule_timezone() -> None:
    """19:00 PKT means 14:00 UTC, not 19:00 UTC."""
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)  # 00:00 PKT
    nxt = next_run("cron", "0 19 * * *", after, "Asia/Karachi")

    assert nxt.astimezone(timezone.utc) == datetime(
        2026, 12, 4, 14, 0, tzinfo=timezone.utc
    )


def test_a_naive_after_is_read_as_utc_not_host_local() -> None:
    """A naive stamp is a UTC instant; astimezone() alone would use the host zone."""
    naive = datetime(2026, 12, 3, 19, 0, 10)
    nxt = next_run("cron", "0 19 * * *", naive, "Asia/Karachi")

    assert nxt.astimezone(timezone.utc) == datetime(
        2026, 12, 4, 14, 0, tzinfo=timezone.utc
    )


def test_the_same_expression_without_a_zone_stays_utc() -> None:
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)
    assert next_run("cron", "0 19 * * *", after) == datetime(
        2026, 12, 4, 19, 0, tzinfo=timezone.utc
    )


def test_a_daily_job_keeps_its_local_wall_clock() -> None:
    cursor = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
    for _ in range(5):
        cursor = next_run("cron", "0 19 * * *", cursor, "Asia/Karachi")
        assert cursor.astimezone(KARACHI).strftime("%H:%M") == "19:00"


def test_a_weekday_job_matches_the_local_weekday() -> None:
    """0 9 * * 1 is Monday 09:00 PKT = 04:00 UTC."""
    after = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)
    nxt = next_run("cron", "0 9 * * 1", after, "Asia/Karachi")
    assert nxt.astimezone(timezone.utc) == datetime(
        2026, 12, 7, 4, 0, tzinfo=timezone.utc
    )


def test_a_dst_fold_offers_both_01_30_occurrences() -> None:
    """On 2026-11-01 New York repeats 01:30 (EDT then EST); both must be reachable.

    Before the fix only fold=0 existed, so a 01:30 job never ran the second
    occurrence and the next one was a day away.
    """
    # 05:45 UTC = 01:45 EDT, i.e. just after the first 01:30 local pass.
    after = datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc)
    nxt = next_run("cron", "30 1 * * *", after, "America/New_York")

    # The second pass is 01:30 EST = 06:30 UTC, 45 minutes later.
    assert nxt == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)


def test_a_dst_fold_with_multiple_minutes_picks_earliest_instant() -> None:
    """Inside the fall-back fold, wall-clock minute order differs from instant order."""
    # 05:40 UTC = 01:40 EDT on 2026-11-01.
    first = next_run(
        "cron",
        "30,45 1 * * *",
        datetime(2026, 11, 1, 5, 40, tzinfo=timezone.utc),
        "America/New_York",
    )
    assert first == datetime(2026, 11, 1, 5, 45, tzinfo=timezone.utc)

    second = next_run("cron", "30,45 1 * * *", first, "America/New_York")
    assert second == datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)

    third = next_run("cron", "30,45 1 * * *", second, "America/New_York")
    assert third == datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)


def test_a_spring_gap_resolves_to_the_next_real_instant() -> None:
    """02:30 does not exist on 2026-03-08 in New York; nothing is invented."""
    after = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)  # 00:00 EST
    nxt = next_run("cron", "30 2 * * *", after, "America/New_York")

    local = nxt.astimezone(NEW_YORK)
    # Either the job lands at 03:30 EDT-equivalent wall time or the following
    # day; it must never jump backward into 01:30 EST or claim a skipped 02:30.
    assert nxt == datetime(2026, 3, 8, 7, 30, tzinfo=timezone.utc)
    assert local.hour != 2 or local.day != 8
    assert nxt > after


def test_an_unknown_zone_falls_back_to_utc_and_warns(caplog) -> None:
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)
    with caplog.at_level("WARNING"):
        nxt = next_run("cron", "0 19 * * *", after, "Not/AZone")

    assert nxt == datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)
    assert any("not a valid IANA" in record.message for record in caplog.records)


def test_interval_and_every_kinds_ignore_the_zone() -> None:
    after = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)
    assert next_run("interval", "60", after, "Asia/Karachi") == after + timedelta(minutes=1)
    assert next_run("cron", "@every 2h", after, "Asia/Karachi") == after + timedelta(hours=2)


# --------------------------------------------------------------------------
# Scheduler-level: the row's timezone must reach the advance, or the unit
# tests above would still pass while the live tick fired at the wrong hour.
# --------------------------------------------------------------------------
NOW_UTC = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)  # 00:00 PKT


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "tz.db")
    await db.initialize()
    settings = Settings()
    events = EventBus()
    clock = FrozenClock(NOW_UTC)
    engine = DurableTaskEngine(settings, events)
    scheduler = Scheduler(engine, settings, events, clock=clock)
    return SimpleNamespace(
        settings=settings, events=events, clock=clock, engine=engine, scheduler=scheduler
    )


async def _insert_cron(name: str, expression: str, zone: str, due: datetime) -> None:
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,payload,enabled,next_run_at,"
        "schedule_type,timezone,created_at,updated_at) "
        "VALUES(?,?,?,?,?,1,?,?,?,?,?)",
        (
            f"sch_{name}", name, "cron", expression, "{}", due.isoformat(),
            "cron", zone, NOW_UTC.isoformat(), NOW_UTC.isoformat(),
        ),
    )


async def test_a_due_tick_advances_in_the_rows_timezone(env) -> None:
    """A 19:00 PKT job that just fired must next run at 14:00 UTC tomorrow."""
    await _insert_cron("walk", "0 19 * * *", "Asia/Karachi", NOW_UTC)
    created = await env.scheduler.tick(now=NOW_UTC)

    assert created, "the due occurrence should have produced a task"
    row = await db.fetchone("SELECT next_run_at FROM schedules WHERE name='walk'")
    advanced = datetime.fromisoformat(row["next_run_at"])
    assert advanced.astimezone(timezone.utc) == datetime(
        2026, 12, 4, 14, 0, tzinfo=timezone.utc
    ), "advance ignored the row timezone and used UTC wall clock"


async def test_catch_up_truncation_also_uses_the_row_timezone(env) -> None:
    """The truncation path calls _advance_past_due; it needs the zone too."""
    stale = datetime(2026, 11, 1, 14, 0, tzinfo=timezone.utc)  # 19:00 PKT
    await _insert_cron("walk", "0 19 * * *", "Asia/Karachi", stale)
    await env.scheduler.tick(now=NOW_UTC)

    row = await db.fetchone("SELECT next_run_at FROM schedules WHERE name='walk'")
    advanced = datetime.fromisoformat(row["next_run_at"])
    assert advanced.astimezone(KARACHI).strftime("%H:%M") == "19:00"
