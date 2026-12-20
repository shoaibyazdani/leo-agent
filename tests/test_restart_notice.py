"""/restart must confirm that the process actually came back.

The command replies before the process dies, so from the chat a clean restart and
a crash loop look identical. The marker is what closes that gap: written before
the restart, answered by the next boot, and silent when nobody asked.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from leo import db
from leo.core.restart_notice import (
    LAST_BOOT_KEY,
    RESTART_ANNOUNCEMENT,
    RESTART_MARKER_KEY,
    _seconds_since_previous_boot,
    announce_restart_if_pending,
    boot_context_line,
    build_boot_info,
    mark_restart_pending,
    read_boot_info,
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


async def _marker_exists() -> bool:
    return await db.fetchone(
        "SELECT 1 FROM kv WHERE key=?", (RESTART_MARKER_KEY,)
    ) is not None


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
async def test_a_missing_adapter_leaves_the_marker_for_the_process_that_hosts_it(
    notice_db,
) -> None:
    """The marker is the only record of what to say to whom.

    This test used to demand the opposite — that a boot without the adapter delete
    the marker — which is exactly what silenced every WhatsApp restart notice: the
    agent hosts no whatsapp_web adapter, spent the claim, and the serve loop that
    could have sent it found nothing left. The TTL, not the deletion, is what
    stops a stale notice from firing on a later boot (see the stale test above).
    """
    await mark_restart_pending("telegram", "525083981", units=["leo-agent"])
    assert await announce_restart_if_pending(_app(None)) is None
    assert await _marker_exists(), "an expired-but-unread marker is dropped, not deleted here"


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


@pytest.mark.asyncio
async def test_a_boot_without_the_channel_leaves_the_marker_for_its_sibling(notice_db) -> None:
    """The live bug: the agent hosts no WhatsApp adapter and spent the claim.

    The marker was deleted before the adapter check, so the boot that could not
    deliver also destroyed the only record of what to say, and the serve loop
    that does host whatsapp_web had nothing left to send.
    """
    adapter = _Adapter()  # telegram only: this process cannot reach WhatsApp
    await mark_restart_pending("whatsapp_web", "923066163246", units=["leo-agent.service"])

    text = await announce_restart_if_pending(_app(adapter, channel="telegram"))

    assert text is None
    assert adapter.sent == []
    assert await _marker_exists(), "the claim must survive a boot that cannot deliver"


@pytest.mark.asyncio
async def test_the_sibling_that_hosts_the_channel_delivers_it(notice_db) -> None:
    """The serve loop shares the database and does host the adapter."""
    await mark_restart_pending("whatsapp_web", "923066163246", units=["leo-agent.service"])
    adapter = _Adapter()

    text = await announce_restart_if_pending(
        _app(adapter, channel="whatsapp_web"),
        ignore_boot_age=True,
        only_marker_channel="whatsapp_web",
    )

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("923066163246", RESTART_ANNOUNCEMENT)]
    assert not await _marker_exists(), "a delivered notice spends the claim"


@pytest.mark.asyncio
async def test_one_marker_is_announced_once_across_two_processes(notice_db) -> None:
    """Both processes run this at boot; the operator must not get two notices."""
    await mark_restart_pending("whatsapp_web", "923066163246", units=["leo-agent.service"])
    app = _app(_Adapter(), channel="whatsapp_web")

    first = await announce_restart_if_pending(
        app, ignore_boot_age=True, only_marker_channel="whatsapp_web"
    )
    second = await announce_restart_if_pending(
        app, ignore_boot_age=True, only_marker_channel="whatsapp_web"
    )

    assert first == RESTART_ANNOUNCEMENT
    assert second is None
    assert app.gateway.adapters["whatsapp_web"].sent == [
        ("923066163246", RESTART_ANNOUNCEMENT)
    ]


@pytest.mark.asyncio
async def test_the_sibling_ignores_a_marker_for_another_channel(notice_db) -> None:
    """A Telegram restart is not the serve loop's to answer."""
    await mark_restart_pending("telegram", "525083981", units=["leo-agent.service"])

    assert await announce_restart_if_pending(
        _app(_Adapter(), channel="whatsapp_web"),
        ignore_boot_age=True,
        only_marker_channel="whatsapp_web",
    ) is None
    assert await _marker_exists(), "another process's marker must not be spent"


@pytest.mark.asyncio
async def test_a_failed_send_hands_the_claim_back(notice_db) -> None:
    """If nothing can deliver, a later boot should still try.

    The marker's own TTL stops that from announcing a restart long after the fact.
    """
    await mark_restart_pending("whatsapp_web", "923066163246", units=["leo-agent.service"])
    broken = _FlakyAdapter(failures=99)

    assert await announce_restart_if_pending(
        _app(broken, channel="whatsapp_web"),
        ignore_boot_age=True, only_marker_channel="whatsapp_web", poll_seconds=0.01,
    ) is None
    assert await _marker_exists(), "an undelivered claim is restored, not lost"

    working = _Adapter()
    text = await announce_restart_if_pending(
        _app(working, channel="whatsapp_web"),
        ignore_boot_age=True, only_marker_channel="whatsapp_web",
    )
    assert text == RESTART_ANNOUNCEMENT
    assert working.sent == [("923066163246", RESTART_ANNOUNCEMENT)]


# --- Enriched boot marker: restart awareness from context, not tools ---


def _settings(default_model: str = "subq-savant-1.4-free") -> SimpleNamespace:
    return SimpleNamespace(models=SimpleNamespace(default=default_model))


@pytest.mark.asyncio
async def test_record_boot_stores_the_enriched_marker(
    notice_db, tmp_path, monkeypatch
) -> None:
    """The stamp now says what this process loaded, and when."""
    cfg = tmp_path / "leo.yaml"
    cfg.write_text("models:\n  default: subq-savant-1.4-free\n", encoding="utf-8")
    monkeypatch.setenv("LEO_CONFIG", str(cfg))

    stored = await record_boot(build_boot_info(_settings()))

    assert stored["pid"] == os.getpid()
    assert stored["config_path"] == str(cfg.resolve())
    assert stored["config_mtime"] is not None
    assert stored["default_model"] == "subq-savant-1.4-free"
    assert await read_boot_info() == stored


@pytest.mark.asyncio
async def test_previous_boot_age_reads_the_json_marker(notice_db) -> None:
    """The age check that gates the restart notice understands the new stamp."""
    two_minutes_ago = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    marker = {
        "started_at": two_minutes_ago,
        "pid": 123,
        "config_path": "/root/.config/leo/leo.yaml",
        "config_mtime": two_minutes_ago,
        "default_model": "subq-savant-1.4-free",
    }
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (LAST_BOOT_KEY, json.dumps(marker), datetime.now(timezone.utc).isoformat()),
    )

    age = await _seconds_since_previous_boot()

    assert age is not None and 110 <= age <= 130


@pytest.mark.asyncio
async def test_previous_boot_age_still_reads_a_bare_timestamp(notice_db) -> None:
    """Old stamps (a bare ISO timestamp) keep working after the format change."""
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (
            LAST_BOOT_KEY,
            (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(),
            datetime.now(timezone.utc).isoformat(),
        ),
    )

    age = await _seconds_since_previous_boot()

    assert age is not None and 170 <= age <= 190


@pytest.mark.asyncio
async def test_a_corrupt_boot_marker_is_ignored(notice_db) -> None:
    """Garbage in runtime:last_boot must not crash the boot or fake an age."""
    await db.execute(
        "INSERT INTO kv(key, value, updated_at) VALUES(?,?,?)",
        (LAST_BOOT_KEY, "not-a-timestamp", datetime.now(timezone.utc).isoformat()),
    )

    assert await _seconds_since_previous_boot() is None
    assert await read_boot_info() is None


def test_build_boot_info_without_a_config_file(tmp_path, monkeypatch) -> None:
    """A missing config file leaves config_mtime unknown instead of failing."""
    monkeypatch.setenv("LEO_CONFIG", str(tmp_path / "missing.yaml"))

    info = build_boot_info(_settings())

    assert info["config_mtime"] is None
    assert info["default_model"] == "subq-savant-1.4-free"


def test_boot_context_line_states_the_rule() -> None:
    """The line carries start, config, model — and how to judge liveness."""
    line = boot_context_line(
        {
            "started_at": "2026-12-07T20:05:47+00:00",
            "pid": 3292377,
            "config_path": "/root/.config/leo/leo.yaml",
            "config_mtime": "2026-12-07T19:57:30+00:00",
            "default_model": "subq-savant-1.4-free",
        }
    )

    assert line is not None
    assert "2026-12-07T20:05:47+00:00" in line
    assert "3292377" in line
    assert "/root/.config/leo/leo.yaml" in line
    assert "2026-12-07T19:57:30+00:00" in line
    assert "subq-savant-1.4-free" in line
    assert "AFTER the config file was written" in line


@pytest.mark.parametrize("payload", [None, {}, {"pid": 1, "default_model": "x"}])
def test_boot_context_line_is_none_without_boot_info(payload: Any) -> None:
    assert boot_context_line(payload) is None


def test_system_prompt_carries_the_boot_line_when_boot_info_exists() -> None:
    """The turn path sees the restart context; an uninitialized app adds none."""
    from leo.config import Settings
    from leo.core import LeoApp

    app = LeoApp(Settings())
    assert "BOOT:" not in app._conversation_system_prompt()

    app._boot_info = {
        "started_at": "2026-12-07T20:05:47+00:00",
        "pid": 3292377,
        "config_path": "/root/.config/leo/leo.yaml",
        "config_mtime": "2026-12-07T19:57:30+00:00",
        "default_model": "subq-savant-1.4-free",
    }
    prompt = app._conversation_system_prompt()

    assert "BOOT: this process started 2026-12-07T20:05:47+00:00 (PID 3292377)" in prompt
    assert "subq-savant-1.4-free" in prompt
    assert "AFTER the config file was written" in prompt


# ---------------------------------------------------------------------------
# local surfaces (desktop app, web dashboard): no gateway adapter to push
# through, so the notice is written into the conversation transcript


class _Events:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(self, topic: str, **payload: Any) -> None:
        self.emitted.append((topic, payload))


async def _add_conversation_row(conversation_id: str, channel: str) -> None:
    stamp = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (conversation_id, channel, None, stamp, stamp),
    )


@pytest.mark.asyncio
async def test_a_desktop_restart_is_announced_in_the_conversation(notice_db) -> None:
    """The desktop app has no gateway adapter: the notice joins its transcript."""
    await _add_conversation_row("conv_desktop", "desktop")
    events = _Events()
    app = SimpleNamespace(gateway=SimpleNamespace(adapters={}), events=events)
    await mark_restart_pending(
        "desktop", "", units=["com.leo.agent"], conversation_id="conv_desktop",
    )

    text = await announce_restart_if_pending(app)

    assert text == RESTART_ANNOUNCEMENT
    rows = await db.fetchall(
        "SELECT role, content, metadata FROM messages WHERE conversation_id=?",
        ("conv_desktop",),
    )
    assert len(rows) == 1
    assert rows[0]["role"] == "assistant"
    assert rows[0]["content"] == RESTART_ANNOUNCEMENT
    assert json.loads(rows[0]["metadata"])["restart_notice"] is True
    assert not await _marker_exists()
    # A distinct topic: evolution subscribers count chat.completed as a real
    # turn, and a system notice has no user turn behind it.
    assert [topic for topic, _ in events.emitted] == ["restart.announced"]
    assert events.emitted[0][1]["conversation_id"] == "conv_desktop"
    assert events.emitted[0][1]["channel"] == "desktop"
    # one boot answers once
    assert await announce_restart_if_pending(app) is None
    rows = await db.fetchall("SELECT 1 FROM messages WHERE conversation_id=?", ("conv_desktop",))
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_a_local_restart_marker_for_an_unknown_conversation_is_not_written(notice_db) -> None:
    await mark_restart_pending("desktop", "", conversation_id="conv_missing")
    app = SimpleNamespace(gateway=SimpleNamespace(adapters={}))

    assert await announce_restart_if_pending(app) is None
    row = await db.fetchone("SELECT 1 FROM messages WHERE conversation_id=?", ("conv_missing",))
    assert row is None
    # The same database owns both rows, so a missing conversation is
    # definitive: the marker is dropped, not retried on every boot.
    assert not await _marker_exists()


@pytest.mark.asyncio
async def test_a_local_restart_marker_without_a_conversation_is_dropped(notice_db) -> None:
    await mark_restart_pending("desktop", "local-subject")
    app = SimpleNamespace(gateway=SimpleNamespace(adapters={}))

    assert await announce_restart_if_pending(app) is None
    assert not await _marker_exists()


@pytest.mark.asyncio
async def test_a_failed_transcript_write_restores_the_claim(notice_db, monkeypatch) -> None:
    """The claim is handed back when the insert fails so a later boot can retry."""
    await _add_conversation_row("conv_desktop", "desktop")
    await mark_restart_pending("desktop", "", conversation_id="conv_desktop")
    original = db.execute

    async def failing_execute(sql: str, *args: Any, **kwargs: Any) -> Any:
        if str(sql).lstrip().upper().startswith("INSERT INTO MESSAGES"):
            raise RuntimeError("disk full")
        return await original(sql, *args, **kwargs)

    monkeypatch.setattr(db, "execute", failing_execute)
    app = SimpleNamespace(gateway=SimpleNamespace(adapters={}))

    assert await announce_restart_if_pending(app) is None
    rows = await db.fetchall("SELECT 1 FROM messages WHERE conversation_id=?", ("conv_desktop",))
    assert rows == []
    assert await _marker_exists()

    monkeypatch.undo()
    assert await announce_restart_if_pending(app) == RESTART_ANNOUNCEMENT
    assert not await _marker_exists()


@pytest.mark.asyncio
async def test_a_gateway_channel_still_announces_through_its_adapter(notice_db) -> None:
    """Carrying a conversation id must not reroute a real channel's notice."""
    adapter = _Adapter()
    await _add_conversation_row("conv_tg", "telegram")
    await mark_restart_pending(
        "telegram", "525083981", units=["leo-agent"], conversation_id="conv_tg",
    )

    text = await announce_restart_if_pending(_app(adapter))

    assert text == RESTART_ANNOUNCEMENT
    assert adapter.sent == [("525083981", RESTART_ANNOUNCEMENT)]
    rows = await db.fetchall("SELECT 1 FROM messages WHERE conversation_id=?", ("conv_tg",))
    assert rows == []


@pytest.mark.asyncio
async def test_restart_command_records_the_conversation_for_a_local_surface(
    monkeypatch, notice_db,
) -> None:
    from leo.commands import builtins
    from leo.commands.registry import CommandContext, CommandRegistry

    await _add_conversation_row("conv_desktop", "desktop")
    monkeypatch.setattr(builtins, "_restart_targets", lambda: (["LEO desktop backend"], "test"))
    monkeypatch.setattr(builtins, "_can_restart_on", lambda platform=None: (True, "desktop"))
    monkeypatch.setattr(builtins, "_spawn_restart", lambda units, delay: True)
    ctx = CommandContext(
        app=None, principal="chat", surface="chat", channel="desktop",
        argv=[], raw="/restart", registry=CommandRegistry(), conversation_id="conv_desktop",
    )

    result = await builtins.restart_command(ctx)

    assert result.data["scheduled"] is True
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (RESTART_MARKER_KEY,))
    assert row is not None
    payload = json.loads(str(row["value"]))
    assert payload["channel"] == "desktop"
    assert payload["conversation_id"] == "conv_desktop"
