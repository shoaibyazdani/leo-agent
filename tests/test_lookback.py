"""Conversation look-back (issue #424): silence unless worth carrying."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from leo import db
from leo.config import LookbackConfig, Settings
from leo.lookback import LookbackService, find_carry_forward

# 10:00 PKT on 23 Dec 2026 (UTC+5), inside the 09:00-21:30 window.
NOW = datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)


def _service(*, enabled=True, **cfg):
    settings = Settings()
    settings.automation.lookback = LookbackConfig(enabled=enabled, **cfg)
    sent = []

    async def send(channel, target, text, *, idempotency_key=None):
        sent.append((channel, target, text))

    return LookbackService(settings, send), sent


def _seed_chat(conv_id="c1", *, updated_at, messages, channel="telegram",
               subject="123"):
    async def seed():
        await db.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (conv_id, channel, subject, updated_at.isoformat(),
             updated_at.isoformat()),
        )
        for role, content in messages:
            await db.execute(
                "INSERT INTO messages(conversation_id,role,content,created_at) "
                "VALUES(?,?,?,?)",
                (conv_id, role, content, updated_at.isoformat()),
            )

    asyncio.run(seed())


_OFFER_CHAT = [
    ("user", "The report is nearly ready"),
    ("assistant", "Draft saved. The charts still need labels."),
    ("user", "Labels can wait until tomorrow"),
    ("assistant", "Want me to finish the labels and send the report tonight?"),
]


def test_default_off_and_silence_when_nothing_worthwhile(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "hi"), ("assistant", "hello"),
        ("user", "nice weather"), ("assistant", "it is sunny"),
    ])
    service, sent = _service(enabled=False)
    assert asyncio.run(service.maybe_run(NOW))["reason"] == "disabled"
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["reviewed"] == 1 and outcome["sent"] == 0
    assert sent == []
    # Same quiet period again: not reviewed twice.
    assert asyncio.run(service.maybe_run(NOW))["reviewed"] == 0


def test_idle_trigger_sends_once_to_same_chat(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(minutes=50), messages=_OFFER_CHAT)
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 1
    channel, target, text = sent[0]
    assert (channel, target) == ("telegram", "123")
    assert text.startswith("Look-back")
    # Restart survival: a fresh service over the same DB does not resend.
    service2, sent2 = _service()
    assert asyncio.run(service2.maybe_run(NOW + timedelta(hours=1)))["sent"] == 0
    assert sent2 == []


def test_new_message_resets_idle_clock(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(minutes=10), messages=_OFFER_CHAT)
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["reviewed"] == 0 and sent == []


def test_quiet_hours_hold_then_send_in_window(isolated_db):
    night = datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc)  # 00:00 PKT
    _seed_chat(updated_at=night - timedelta(hours=2), messages=_OFFER_CHAT)
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(night))
    assert outcome["sent"] == 0 and sent == []
    morning = datetime(2026, 12, 24, 5, 0, tzinfo=timezone.utc)  # 10:00 PKT
    outcome = asyncio.run(service.maybe_run(morning))
    assert outcome["sent"] == 1 and len(sent) == 1


def test_open_thread_prepared_silently_as_goal(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "Migration is mostly done"),
        ("assistant", "Backfill finished."),
        ("user", "Still need to update the docs, that is the next step"),
        ("assistant", "Noted."),
    ])
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["prepared"] == 1 and sent == []

    async def goals():
        return await db.fetchall(
            "SELECT text FROM goals WHERE conversation_id='c1' AND status='active'")

    rows = asyncio.run(goals())
    assert len(rows) == 1 and "Open thread" in rows[0]["text"]


def test_dedup_shared_with_proactive_look(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OFFER_CHAT)
    item = find_carry_forward(
        [{"role": r, "content": c} for r, c in _OFFER_CHAT])
    assert item is not None

    async def seed_seen():
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
            ("proactive_look:seen",
             json.dumps({item.fingerprint: NOW.isoformat()}),
             NOW.isoformat()),
        )

    asyncio.run(seed_seen())
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 0 and sent == []


def test_trivial_chat_skipped_and_status_command(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=3), messages=[
        ("user", "hi"), ("assistant", "hello"),
    ])
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["reviewed"] == 0 and sent == []
    status = asyncio.run(service.status())
    assert status["enabled"] is True and status["idle_minutes"] == 45
    asyncio.run(service.set_enabled(False))
    assert asyncio.run(service.status())["enabled"] is False
    assert asyncio.run(service.maybe_run(NOW))["reason"] == "disabled"
