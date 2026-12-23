"""Conversation look-back (issue #424): silence unless worth carrying."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from leo import db
from leo.config import LookbackConfig, Settings
from leo.lookback import LookbackService, find_carry_forward
from leo.proactive_look import Candidate, select_candidate

# 10:00 PKT on 23 Dec 2026 (UTC+5), inside the 09:00-21:30 window.
NOW = datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)


def _service(*, enabled=True, judge=None, **cfg):
    settings = Settings()
    settings.automation.lookback = LookbackConfig(enabled=enabled, **cfg)
    sent = []

    async def send(channel, target, text, *, idempotency_key=None,
                   thread_id=None):
        sent.append((channel, target, text, thread_id))

    return LookbackService(settings, send, judge=judge), sent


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
    channel, target, text, thread_id = sent[0]
    assert (channel, target, thread_id) == ("telegram", "123", None)
    assert text.startswith("Coming back to our chat") and "/" not in text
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
    # A later held tick (past the scan throttle) does not re-review the
    # conversation or rewrite state: the item is cached as pending.
    outcome = asyncio.run(service.maybe_run(night + timedelta(minutes=5)))
    assert outcome["reviewed"] == 0 and outcome["sent"] == 0 and sent == []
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
    # The trivial claim is persisted: a fresh service (restart) over the
    # same DB does not rescan the chat.
    service2, sent2 = _service()
    outcome = asyncio.run(service2.maybe_run(NOW + timedelta(minutes=2)))
    assert outcome["reviewed"] == 0 and sent2 == []

    async def state():
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key='lookback:state'")
        return json.loads(row["value"])

    assert asyncio.run(state())["c1"]["outcome"] == "trivial"
    status = asyncio.run(service.status())
    assert status["enabled"] is True and status["idle_minutes"] == 45
    asyncio.run(service.set_enabled(False))
    assert asyncio.run(service.status())["enabled"] is False
    assert asyncio.run(service.maybe_run(NOW))["reason"] == "disabled"


def test_scan_pages_past_fifty_claimed_conversations(isolated_db):
    # 55 old conversations already claimed for their quiet periods must
    # not fill the scan and starve a newer quiet chat.
    claimed_at = NOW - timedelta(days=2)
    for i in range(55):
        _seed_chat(f"old{i}", updated_at=claimed_at + timedelta(minutes=i),
                   messages=_OFFER_CHAT)
    _seed_chat("fresh", updated_at=NOW - timedelta(hours=2),
               messages=_OFFER_CHAT, subject="999")

    async def seed_state():
        state = {
            f"old{i}": {
                "looked_back_for": (
                    claimed_at + timedelta(minutes=i)).isoformat(),
                "outcome": "silence",
            }
            for i in range(55)
        }
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
            ("lookback:state", json.dumps(state), NOW.isoformat()))

    asyncio.run(seed_state())
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 1
    assert sent[0][1] == "999"


def test_scan_throttled_between_scheduler_ticks(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "hi"), ("assistant", "hello"),
        ("user", "nice weather"), ("assistant", "it is sunny"),
    ])
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["reviewed"] == 1
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(seconds=10)))
    assert outcome["ran"] is False and outcome["reason"] == "throttled"
    assert outcome["reviewed"] == 0 and sent == []


def test_forum_topic_delivery_keeps_thread(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OFFER_CHAT,
               subject="123:topic:456")
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 1
    channel, target, _text, thread_id = sent[0]
    assert (channel, target, thread_id) == ("telegram", "123", "456")


_OPEN_CHAT = [
    ("user", "Migration is mostly done"),
    ("assistant", "Backfill finished."),
    ("user", "Still need to update the docs, that is the next step"),
    ("assistant", "Noted."),
]


def _proactive_stale_candidate(goal_id, goal_text):
    return Candidate(
        topic="stale_goals", key=goal_id,
        title=f"Goal gone quiet: {' '.join(goal_text.split())[:160]}",
        why_now="no movement for 9 days",
        next_step="pick it back up", score=55)


def test_prepared_goal_records_proactive_fingerprint(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OPEN_CHAT)
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["prepared"] == 1

    async def goal_and_seen():
        goal = await db.fetchone(
            "SELECT id, text FROM goals WHERE conversation_id='c1'")
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key='proactive_look:seen'")
        return goal, json.loads(row["value"])

    goal, seen = asyncio.run(goal_and_seen())
    candidate = _proactive_stale_candidate(goal["id"], goal["text"])
    # The fingerprint proactive look generates for this goal is already
    # in the shared seen set, so it cannot raise the same item again.
    assert candidate.fingerprint in seen
    assert select_candidate([candidate], disabled_topics=set(),
                            seen=seen) is None


def test_proactive_raised_goal_not_prepared_again(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OPEN_CHAT)
    item = find_carry_forward(
        [{"role": r, "content": c} for r, c in _OPEN_CHAT])
    assert item is not None
    candidate = _proactive_stale_candidate("goal-1", item.title)

    async def seed_goal_and_seen():
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,status,metadata,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("goal-1", "c1", item.title, "active", "{}",
             NOW.isoformat(), NOW.isoformat()))
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
            ("proactive_look:seen",
             json.dumps({candidate.fingerprint: NOW.isoformat()}),
             NOW.isoformat()))

    asyncio.run(seed_goal_and_seen())
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["prepared"] == 0 and outcome["sent"] == 0 and sent == []


def test_resolved_reminder_and_open_thread_stay_silent(isolated_db):
    _seed_chat("reminded", updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "Please remind me to send the invoice"),
        ("assistant", "Done — I sent the invoice just now."),
        ("user", "Thanks"),
        ("assistant", "Anytime."),
    ])
    _seed_chat("opened", updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "Still need to update the docs, that is the next step"),
        ("assistant", "Noted."),
        ("user", "All done now, thanks"),
        ("assistant", "Great."),
    ], subject="456")
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["reviewed"] == 2
    assert outcome["sent"] == 0 and outcome["prepared"] == 0 and sent == []


def test_assistant_reminder_phrasing_is_not_a_request(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "The report is nearly ready"),
        ("assistant", "I will follow up on this tomorrow."),
        ("user", "ok"),
        ("assistant", "Noted."),
    ])
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 0 and outcome["prepared"] == 0 and sent == []


def test_not_done_yet_is_not_a_resolution(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=[
        ("user", "Docs are not done yet, still need updating"),
        ("assistant", "Noted."),
        ("user", "After lunch"),
        ("assistant", "Sure."),
    ])
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["prepared"] == 1 and sent == []


def test_daily_cap_holds_item_for_next_day(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OFFER_CHAT)

    async def seed_shared_history():
        # NOW is 10:00 PKT on 2026-12-23; the shared cap is spent today.
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
            ("proactive_look:history",
             json.dumps({"2026-12-23": 2}), NOW.isoformat()))

    asyncio.run(seed_shared_history())
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 0 and sent == []
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(days=1)))
    assert outcome["sent"] == 1 and len(sent) == 1


def test_stale_claim_retried_fresh_claim_waits(isolated_db):
    quiet_since = NOW - timedelta(hours=2)
    _seed_chat(updated_at=quiet_since, messages=_OFFER_CHAT)

    async def seed_claim(claimed_at):
        state = {"c1": {"looked_back_for": quiet_since.isoformat(),
                        "claimed_at": claimed_at.isoformat()}}
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("lookback:state", json.dumps(state), NOW.isoformat()))

    # A recent outcome-less claim may still be in flight: wait.
    asyncio.run(seed_claim(NOW - timedelta(minutes=1)))
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["sent"] == 0 and sent == []
    # Once the claim is stale (crash mid-review), the quiet period is
    # retried instead of lost.
    service2, sent2 = _service()
    outcome = asyncio.run(service2.maybe_run(NOW + timedelta(minutes=10)))
    assert outcome["sent"] == 1 and len(sent2) == 1


def test_judge_failure_holds_item_for_later_day(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OFFER_CHAT)
    calls = []

    async def judge(items, prefs):
        calls.append(items)
        if len(calls) == 1:
            return None  # provider failure/timeout, not a verdict
        return {"surface": items[0]["id"],
                "message": "Coming back to the report labels."}

    service, sent = _service(judge=judge)
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] == 0 and sent == []
    # Same day: held, not re-judged on every scan.
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(hours=1)))
    assert outcome["sent"] == 0 and sent == [] and len(calls) == 1
    # A later day retries the held item instead of it being closed as
    # judgment silence for this quiet period.
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(days=1)))
    assert outcome["sent"] == 1 and len(sent) == 1 and len(calls) == 2


def test_judge_explicit_silence_closes_quiet_period(isolated_db):
    _seed_chat(updated_at=NOW - timedelta(hours=2), messages=_OFFER_CHAT)
    calls = []

    async def judge(items, prefs):
        calls.append(items)
        return {"surface": None, "message": ""}

    service, sent = _service(judge=judge)
    assert asyncio.run(service.maybe_run(NOW))["sent"] == 0
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(days=1)))
    assert outcome["sent"] == 0 and sent == [] and len(calls) == 1


def test_timezone_must_be_a_real_zone():
    with pytest.raises(ValueError):
        LookbackConfig(timezone="Not/AZone")
    assert LookbackConfig(timezone="Asia/Karachi").timezone == "Asia/Karachi"
