"""Judgment-driven proactive look (issue #417): silence unless worth it."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

from leo import db
from leo.config import ProactiveLookConfig, Settings
from leo.proactive_look import Candidate, ProactiveLookService, select_candidate

# 10:00 PKT on 23 Dec 2026 (UTC+5), inside the 09:00-21:30 window.
NOW = datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)


def _service(*, enabled=True, **cfg):
    settings = Settings()
    settings.automation.proactive_look = ProactiveLookConfig(
        enabled=enabled, channel="telegram", target="123", **cfg
    )
    sent = []

    async def send(channel, target, text):
        sent.append((channel, target, text))

    return ProactiveLookService(settings, send), sent


def _seed_deadline_goal(due: datetime) -> None:
    async def seed():
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,status,metadata,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("g1", "c1", "Pay the LESCO bill", "active",
             json.dumps({"deadline": due.isoformat()}),
             NOW.isoformat(), NOW.isoformat()),
        )

    asyncio.run(seed())


def test_default_off_and_nothing_worthwhile_sends_nothing(isolated_db):
    service, sent = _service(enabled=False)
    assert asyncio.run(service.maybe_run(NOW))["reason"] == "disabled"
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome == {"ran": True, "sent": False, "reason": "nothing worthwhile"}
    assert sent == []


def test_deadline_tomorrow_surfaces_once_with_next_step(isolated_db):
    _seed_deadline_goal(NOW + timedelta(hours=20))
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] is True and outcome["topic"] == "deadlines"
    assert len(sent) == 1
    channel, target, text = sent[0]
    assert (channel, target) == ("telegram", "123")
    assert text.startswith("Proactive look")
    assert "Why now:" in text and "Prepared next step:" in text
    # Same slot again: no second message.
    assert asyncio.run(service.maybe_run(NOW))["ran"] is False
    # Later slot, same unchanged item: dedup keeps silence.
    later = NOW + timedelta(hours=4)
    outcome = asyncio.run(service.maybe_run(later))
    assert outcome["sent"] is False and len(sent) == 1


def test_outside_allowed_window_is_silent(isolated_db):
    _seed_deadline_goal(NOW + timedelta(hours=2))
    service, sent = _service()
    night = datetime(2026, 12, 23, 19, 0, tzinfo=timezone.utc)  # 00:00 PKT
    assert asyncio.run(service.maybe_run(night))["reason"] == "outside allowed window"
    assert sent == []


def test_per_topic_and_global_disable_take_effect_immediately(isolated_db):
    _seed_deadline_goal(NOW + timedelta(hours=5))
    service, sent = _service()
    asyncio.run(service.set_topic("deadlines", False, now=NOW))
    assert asyncio.run(service.maybe_run(NOW))["sent"] is False
    asyncio.run(service.set_topic("deadlines", True, now=NOW))
    asyncio.run(service.set_enabled(False, now=NOW))
    assert asyncio.run(service.maybe_run(NOW + timedelta(hours=4)))["reason"] == "disabled"
    assert sent == []
    status = asyncio.run(service.status())
    assert status["enabled"] is False and status["disabled_topics"] == []


def test_pending_approval_and_failed_task_candidates(isolated_db):
    async def seed():
        await db.execute(
            "INSERT INTO approvals(id,created_at,status,action,risk) VALUES(?,?,?,?,?)",
            ("a1", (NOW - timedelta(hours=6)).isoformat(), "pending",
             "send email", "high"),
        )
        await db.execute(
            "INSERT INTO tasks(id,objective,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            ("t1", "render reel", "failed", NOW.isoformat(), NOW.isoformat()),
        )

    asyncio.run(seed())
    service, sent = _service()
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] is True and outcome["topic"] == "approvals"
    assert "nothing runs until you decide" in sent[0][2]


def test_select_candidate_bar_and_dedup():
    weak = Candidate("stale_goals", "k", "t", "w", "n", score=10)
    strong = Candidate("deadlines", "k2", "t", "w", "n", score=90)
    assert select_candidate([weak], disabled_topics=set(), seen={}) is None
    assert select_candidate([weak, strong], disabled_topics=set(), seen={}) is strong
    assert select_candidate(
        [strong], disabled_topics={"deadlines"}, seen={}) is None
    assert select_candidate(
        [strong], disabled_topics=set(), seen={strong.fingerprint: "x"}) is None
