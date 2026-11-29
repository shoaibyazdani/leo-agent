"""/restart must confirm that the process actually came back.

The command replies before the process dies, so from the chat a clean restart and
a crash loop look identical. The marker is what closes that gap: written before
the restart, answered by the next boot, and silent when nobody asked.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from leo import db
from leo.core.restart_notice import (
    LAST_BOOT_KEY,
    RESTART_ANNOUNCEMENT,
    RESTART_MARKER_KEY,
    announce_restart_if_pending,
    mark_restart_pending,
    record_boot,
)


class _Adapter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send(self, target: str, text: str, **kwargs: Any) -> dict[str, Any]:
        self.sent.append((str(target), str(text)))
        return {"ok": True}


def _app(adapter: _Adapter | None = None, channel: str = "telegram") -> SimpleNamespace:
    adapters = {channel: adapter} if adapter is not None else {}
    return SimpleNamespace(gateway=SimpleNamespace(adapters=adapters))


def _app_with_notify(
    adapter: _Adapter | None = None,
    channel: str = "telegram",
    *,
    notify_channel: str = "telegram",
    notify_target: str = "525083981",
    enabled: bool = True,
) -> SimpleNamespace:
    notify = SimpleNamespace(
        enabled=enabled, channel=notify_channel, target=notify_target
    )
    return SimpleNamespace(
        gateway=SimpleNamespace(adapters={channel: adapter} if adapter is not None else {}),
        settings=SimpleNamespace(security=SimpleNamespace(notify=notify)),
    )


async def _add_conversation(channel: str, subject: str, minutes_ago: int) -> None:
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (f"conv-{subject}-{channel}", channel, subject, stamp, stamp),
    )


@pytest.fixture
async def notice_db(tmp_path):
    db.set_db_path(tmp_path / "restart.db")
    await db.initialize()
    yield db


@pytest.mark.asyncio
async def test_a_requested_restart_is_announced_once(notice_db) -> None:
    adapter = _Adapter()
    await mark_restart_pending("telegram", "525083981", units=["leo-agent"])

    text = await announce_restart_if_pending(_app(adapter))

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]
    # the marker is consumed: a later boot stays quiet
    assert await announce_restart_if_pending(_app(adapter)) is None
    assert len(adapter.sent) == 1


@pytest.mark.asyncio
async def test_a_cold_start_says_nothing(notice_db) -> None:
    adapter = _Adapter()
    assert await announce_restart_if_pending(_app(adapter)) is None
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_the_configured_notify_target_wins_over_the_recent_chat(notice_db) -> None:
    """A shell restart goes to the operator's own address, not the newest row.

    security.notify names the operator; a recent conversation on some other
    subject must not outrank it.
    """
    adapter = _Adapter()
    await _add_conversation("telegram", "-5110336023", minutes_ago=1)

    text = await announce_restart_if_pending(
        _app_with_notify(adapter, notify_target="525083981")
    )

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_task_scoped_subject_is_never_used_as_a_chat(notice_db) -> None:
    """Task deliveries store subject="task:<id>", which is not an address.

    Handing it to the adapter earns "chat not found" while the real chat sits
    one row below.
    """
    adapter = _Adapter()
    await _add_conversation("telegram", "task:task_4d23c7ddfa0a41a7a673dff34e4a07c7", minutes_ago=1)
    await _add_conversation("telegram", "525083981", minutes_ago=600)

    text = await announce_restart_if_pending(_app(adapter))

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_stale_marker_is_dropped_instead_of_announced(notice_db) -> None:
    """A marker from a crashed boot must not announce hours later."""
    adapter = _Adapter()
    stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (RESTART_MARKER_KEY, f'{{"channel": "telegram", "subject": "525083981", "at": "{stale}"}}',
         stale),
    )

    assert await announce_restart_if_pending(_app(adapter)) is None
    assert adapter.sent == []
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (RESTART_MARKER_KEY,))
    assert row is None, "a stale marker must not survive to fire on the next boot"


@pytest.mark.asyncio
async def test_a_missing_adapter_does_not_leave_the_marker_behind(notice_db) -> None:
    await mark_restart_pending("telegram", "525083981", units=["leo-agent"])
    assert await announce_restart_if_pending(_app(None)) is None
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (RESTART_MARKER_KEY,))
    assert row is None


@pytest.mark.asyncio
async def test_the_marker_records_who_asked(notice_db) -> None:
    await mark_restart_pending("telegram", "525083981", units=["leo-agent", "leo-gateway"])
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (RESTART_MARKER_KEY,))
    assert row is not None
    import json

    payload = json.loads(str(row["value"]))
    assert payload["channel"] == "telegram"
    assert payload["subject"] == "525083981"
    assert payload["units"] == ["leo-agent", "leo-gateway"]


@pytest.mark.asyncio
async def test_the_notice_waits_for_an_adapter_that_registers_late(notice_db) -> None:
    """Boot registers adapters after initialize(); the notice must not give up."""
    adapter = _Adapter()
    late = SimpleNamespace(gateway=SimpleNamespace(adapters={}))
    await mark_restart_pending("telegram", "525083981", units=["leo-agent"])

    async def _deliver_later() -> None:
        import asyncio

        await asyncio.sleep(0.05)
        late.gateway.adapters["telegram"] = adapter

    import asyncio

    task = asyncio.create_task(_deliver_later())
    text = await announce_restart_if_pending(late, wait_seconds=2.0, poll_seconds=0.05)
    await task

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_restart_without_a_request_still_reports(notice_db) -> None:
    """systemd bouncing the unit is a restart too — the operator wants to know."""
    adapter = _Adapter()
    # a previous boot two minutes ago: this boot is a restart, not a cold start
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (LAST_BOOT_KEY, (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
         datetime.now(timezone.utc).isoformat()),
    )
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t1", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )

    text = await announce_restart_if_pending(_app(adapter), restarted=True)

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_cold_boot_without_a_marker_or_history_is_silent(notice_db) -> None:
    adapter = _Adapter()
    assert await announce_restart_if_pending(_app(adapter), restarted=False) is None
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_every_start_reports_when_there_is_a_chat(notice_db) -> None:
    """The operator restarts LEO from the shell too, not only with /restart."""
    adapter = _Adapter()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t2", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (LAST_BOOT_KEY, (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat(),
         datetime.now(timezone.utc).isoformat()),
    )

    text = await announce_restart_if_pending(_app(adapter))

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_crash_loop_second_start_stays_quiet(notice_db) -> None:
    """Two boots inside a minute is a loop, not news — one notice is enough."""
    adapter = _Adapter()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t3", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (LAST_BOOT_KEY, (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(),
         datetime.now(timezone.utc).isoformat()),
    )

    assert await announce_restart_if_pending(_app(adapter)) is None
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_the_age_is_measured_before_the_stamp_is_overwritten(notice_db) -> None:
    """The live bug: after record_boot() the fresh stamp read as a crash loop.

    Booting stamps `runtime:last_boot` at initialize(); the notice runs later as a
    task. Reading the stamp inside the task therefore always saw "0 s ago", so
    every notice was suppressed as a crash loop.
    """
    adapter = _Adapter()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t4", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )
    await record_boot()  # this boot just overwrote the stamp

    text = await announce_restart_if_pending(_app(adapter), previous_boot_age=300.0)

    assert text == RESTART_ANNOUNCEMENT, "a 5-minute-old previous boot is a restart"
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


class _FlakyAdapter(_Adapter):
    """Registers before its transport can carry a message, like the bridge."""

    def __init__(self, failures: int = 1) -> None:
        super().__init__()
        self.failures = failures
        self.attempts = 0

    async def send(self, target: str, text: str, **kwargs: Any) -> dict[str, Any]:
        self.attempts += 1
        if self.attempts <= self.failures:
            raise RuntimeError("The WhatsApp bridge rejected the request.")
        return await super().send(target, text, **kwargs)


@pytest.mark.asyncio
async def test_a_transport_that_is_not_ready_yet_is_retried(notice_db) -> None:
    """The live bug: the adapter existed, the bridge behind it had not connected.

    The notice was dropped on the first rejection, so the chat that asked for the
    restart heard nothing even though the restart had worked.
    """
    adapter = _FlakyAdapter(failures=1)
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t5", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )

    text = await announce_restart_if_pending(
        _app(adapter), previous_boot_age=300.0, poll_seconds=0.01
    )

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.attempts == 2
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]


@pytest.mark.asyncio
async def test_a_transport_that_never_accepts_gives_up_without_raising(notice_db) -> None:
    adapter = _FlakyAdapter(failures=99)
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        ("conv_t6", "telegram", "525083981",
         datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
    )

    assert await announce_restart_if_pending(
        _app(adapter), previous_boot_age=300.0, poll_seconds=0.01
    ) is None
    assert adapter.attempts == 3, "bounded: a boot must not retry forever"
    assert adapter.sent == []

