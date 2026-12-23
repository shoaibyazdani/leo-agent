"""Judgment pass (issue #426): silence default, natural messages."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from leo import db
from leo.config import ProactiveLookConfig, Settings
from leo.judgment import (
    ModelJudge, classify_natural_reply, load_preferences, parse_decision,
    sanitize_user_text,
)
from leo.lookback import CarryForward, render_message as lookback_render
from leo.proactive_look import Candidate, ProactiveLookService
from leo.proactive_look import render_message as proactive_render

NOW = datetime(2026, 12, 23, 5, 0, tzinfo=timezone.utc)


def test_sanitize_strips_commands_ids_and_menus():
    dirty = ("Task failed (deleg_abc123def456). Reply or "
             "/proactive-look dismiss and I won't raise it. "
             "(/proactive-look topic failures off stops this topic; "
             "/proactive-look off stops proactive messages.)")
    clean = sanitize_user_text(dirty)
    assert "/" not in clean and "deleg_" not in clean
    assert "stops" not in clean


def test_renders_have_no_command_menu():
    cand = Candidate(topic="failures", key="t1", title="Task failed: x",
                     why_now="it ended", next_step="tell me to retry it",
                     score=80)
    assert "/" not in proactive_render(cand)
    item = CarryForward(kind="reminder", title="Follow-up from our chat: hi",
                        score=85)
    assert "/" not in lookback_render(item)


def test_parse_decision_rejects_unknown_and_dirty():
    items = [{"id": "a"}]
    assert parse_decision('{"surface": null, "message": ""}', items) == {
        "surface": None, "message": ""}
    assert parse_decision('{"surface": "zzz", "message": "hi"}', items) is None
    out = parse_decision(
        '{"surface": "a", "message": "Bill due. /proactive-look dismiss"}',
        items)
    assert out["surface"] == "a" and "/" not in out["message"]


def test_classify_natural_reply():
    assert classify_natural_reply("drop it") == "drop"
    assert classify_natural_reply("not now") == "drop"
    assert classify_natural_reply("stop telling me about this") == "stop_topic"
    assert classify_natural_reply("retry it") == "engage"
    assert classify_natural_reply("what is the weather today") is None
    assert classify_natural_reply("/proactive-look dismiss") is None


def _service(judge=None):
    settings = Settings()
    settings.automation.proactive_look = ProactiveLookConfig(
        enabled=True, channel="telegram", target="123")
    sent = []

    async def send(channel, target, text, *, idempotency_key=None):
        sent.append(text)

    return ProactiveLookService(settings, send, judge=judge), sent


def _seed():
    async def seed():
        await db.execute(
            "INSERT INTO goals(id,conversation_id,text,status,metadata,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            ("g1", "c1", "Pay the bill", "active",
             json.dumps({"deadline": (NOW + timedelta(hours=20)).isoformat()}),
             NOW.isoformat(), NOW.isoformat()))
    asyncio.run(seed())


def test_judge_silence_sends_nothing(isolated_db):
    _seed()

    async def judge(items, prefs):
        return {"surface": None, "message": ""}

    service, sent = _service(judge)
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] is False and sent == []


def test_judge_message_is_sanitised(isolated_db):
    _seed()

    async def judge(items, prefs):
        return {"surface": items[0]["id"],
                "message": "Bill is due tomorrow. /proactive-look dismiss"}

    service, sent = _service(judge)
    assert asyncio.run(service.maybe_run(NOW))["sent"] is True
    assert "/" not in sent[0]


def test_natural_dismissal_persists_and_mutes(isolated_db):
    _seed()
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["sent"] is True
    action = asyncio.run(
        service.handle_natural_reply("stop telling me about this"))
    assert action == "stop_topic"
    prefs = asyncio.run(load_preferences())
    assert "deadlines" in prefs["muted_topics"] and prefs["dismissed"]
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(days=1)))
    assert outcome["sent"] is False and len(sent) == 1


def test_model_judge_failure_is_silence():
    class Boom:
        async def complete(self, request):
            raise RuntimeError("down")

    judge = ModelJudge(Boom())
    assert asyncio.run(judge([{"id": "a"}], {})) is None


def test_research_agents_have_web_tools():
    from leo.agents.registry import SPECIALIST_SPECS

    by_id = {spec["id"]: spec for spec in SPECIALIST_SPECS}
    assert "research" in by_id["research"]["tool_permissions"]
    from leo.tools.agent_tools import _RESEARCH_OBJECTIVE

    assert _RESEARCH_OBJECTIVE.search("research best practices, cite sources")
    assert not _RESEARCH_OBJECTIVE.search("rename this file")
