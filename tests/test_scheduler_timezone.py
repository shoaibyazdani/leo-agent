"""A cron schedule advances in its own timezone, not in UTC.

Regression: a 19:00 Asia/Karachi job fired at 19:00 UTC (midnight locally)
after its first run, because the advance path ignored the stored zone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from leo.tasks.scheduler import next_run


def test_cron_advances_in_the_schedule_timezone() -> None:
    """19:00 PKT means 14:00 UTC, and the next one is 24h later."""
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)  # 00:00 PKT
    nxt = next_run("cron", "0 19 * * *", after, "Asia/Karachi")

    assert nxt.tzinfo is not None
    assert nxt.astimezone(timezone.utc) == datetime(
        2026, 12, 4, 14, 0, tzinfo=timezone.utc
    )


def test_the_same_expression_without_a_zone_stays_utc() -> None:
    """Legacy rows have no zone; their behaviour must not change."""
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)
    nxt = next_run("cron", "0 19 * * *", after)

    assert nxt == datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)


def test_a_daily_job_keeps_its_local_wall_clock() -> None:
    """Every advance lands on 19:00 local, not on a drifting UTC hour."""
    cursor = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)
    for _ in range(5):
        cursor = next_run("cron", "0 19 * * *", cursor, "Asia/Karachi")
        assert cursor.astimezone(timezone.utc).astimezone(
            __import__("zoneinfo").ZoneInfo("Asia/Karachi")
        ).strftime("%H:%M") == "19:00"


def test_a_weekday_job_matches_the_local_weekday() -> None:
    """0 9 * * 1 is Monday 09:00 locally, which is 04:00 UTC in Karachi."""
    # Friday 2026-12-04 00:00 PKT == Thursday 19:00 UTC.
    after = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)
    nxt = next_run("cron", "0 9 * * 1", after, "Asia/Karachi")

    assert nxt.astimezone(timezone.utc) == datetime(
        2026, 12, 7, 4, 0, tzinfo=timezone.utc
    )


def test_an_unknown_zone_falls_back_to_utc_instead_of_raising() -> None:
    after = datetime(2026, 12, 3, 19, 0, 10, tzinfo=timezone.utc)
    nxt = next_run("cron", "0 19 * * *", after, "Not/AZone")

    assert nxt == datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)


def test_interval_and_every_kinds_ignore_the_zone() -> None:
    after = datetime(2026, 12, 3, 19, 0, tzinfo=timezone.utc)
    assert next_run("interval", "60", after, "Asia/Karachi") == after + timedelta(minutes=1)
    assert next_run("cron", "@every 2h", after, "Asia/Karachi") == after + timedelta(hours=2)
