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
    assert "proactive-look" not in clean and "deleg_" not in clean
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
    assert out["surface"] == "a" and "proactive-look" not in out["message"]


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


def test_judge_failure_leaves_item_for_later_slot(isolated_db):
    _seed()
    calls = []

    async def judge(items, prefs):
        calls.append(items)
        if len(calls) == 1:
            return None  # provider failure/timeout, not a verdict
        return {"surface": items[0]["id"], "message": "Bill is due soon."}

    service, sent = _service(judge)
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] is False and sent == []
    assert outcome["reason"] == "judgment: unavailable"
    # Same slot again: consumed, no re-judge.
    assert asyncio.run(service.maybe_run(NOW))["ran"] is False
    assert len(calls) == 1
    # A later slot still sees the item: failure did not mark it seen.
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(hours=4)))
    assert outcome["sent"] is True and len(sent) == 1


def test_judge_explicit_silence_is_terminal(isolated_db):
    _seed()
    calls = []

    async def judge(items, prefs):
        calls.append(items)
        return {"surface": None, "message": ""}

    service, sent = _service(judge)
    assert asyncio.run(service.maybe_run(NOW))["sent"] is False
    outcome = asyncio.run(service.maybe_run(NOW + timedelta(hours=4)))
    assert outcome["sent"] is False and sent == []
    assert len(calls) == 1  # unchanged item is not re-judged


def test_judge_message_is_sanitised(isolated_db):
    _seed()

    async def judge(items, prefs):
        return {"surface": items[0]["id"],
                "message": "Bill is due tomorrow. /proactive-look dismiss"}

    service, sent = _service(judge)
    assert asyncio.run(service.maybe_run(NOW))["sent"] is True
    assert "proactive-look" not in sent[0]


def test_natural_dismissal_persists_and_mutes(isolated_db):
    _seed()
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["sent"] is True
    action = asyncio.run(
        service.handle_natural_reply(
        "stop telling me about this", channel="telegram", target="123",
        now=NOW))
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


def test_sanitize_preserves_urls_paths_prices():
    assert sanitize_user_text(
        "See https://example.com/pricing for details") == \
        "See https://example.com/pricing for details"
    assert sanitize_user_text("File at ~/workspace/report.md is ready") == \
        "File at ~/workspace/report.md is ready"
    assert sanitize_user_text("The and/or choice is due") == \
        "The and/or choice is due"
    assert sanitize_user_text("Price is $10/month, renews soon") == \
        "Price is $10/month, renews soon"
    assert sanitize_user_text("stop this leak now") == "stop this leak now"


def test_unrelated_reply_records_nothing(isolated_db):
    _seed()
    service, sent = _service()
    assert asyncio.run(service.maybe_run(NOW))["sent"] is True
    # Wrong conversation: not bound to the raised message.
    assert asyncio.run(service.handle_natural_reply(
        "not now", channel="telegram", target="999", now=NOW)) is None
    # First matching turn consumes the marker even when unrelated...
    assert asyncio.run(service.handle_natural_reply(
        "what is the weather", channel="telegram", target="123",
        now=NOW)) is None
    # ...so a later "not now" records nothing.
    assert asyncio.run(service.handle_natural_reply(
        "not now", channel="telegram", target="123", now=NOW)) is None
    prefs = asyncio.run(load_preferences())
    assert prefs["dismissed"] == [] and prefs["muted_topics"] == []



def test_judge_cannot_surface_disabled_topic(isolated_db):
    _seed()

    async def judge(items, prefs):
        return {"surface": items[0]["id"], "message": "Bill due."}

    service, sent = _service(judge)
    asyncio.run(service.set_topic("deadlines", False))
    outcome = asyncio.run(service.maybe_run(NOW))
    assert outcome["sent"] is False and sent == []


def test_judgment_category_is_recognised():
    from leo.models.router import TASK_CATEGORIES, classify_task
    from leo.contracts import ChatMessage, ModelRequest

    assert "judgment" in TASK_CATEGORIES
    request = ModelRequest(
        messages=[ChatMessage(role="user", content="hi")],
        task_category="judgment")
    assert classify_task(request) == "judgment"


def test_research_reroute_and_fallback(isolated_db):
    from leo.tools import agent_tools

    class Registry:
        def __init__(self, research_enabled=True):
            self.research_enabled = research_enabled

        async def get(self, agent_id):
            if agent_id == "research" and not self.research_enabled:
                return SimpleNamespace(id=agent_id, enabled=False)
            return SimpleNamespace(id=agent_id, enabled=True)

    class Engine:
        def __init__(self):
            self.agent_id = "unset"

        async def delegate(self, objective, agent_id=None, context=None,
                           verify=True):
            self.agent_id = agent_id
            await db.execute(
                "INSERT INTO tasks (id, objective, status, owner_agent, "
                "created_at, updated_at) VALUES (?, ?, 'completed', ?, "
                "'2026-12-23', '2026-12-23')",
                (f"task-{agent_id}-{objective[:12]}", objective, agent_id or "general"))
            return SimpleNamespace(
                task_id=f"task-{agent_id}-{objective[:12]}", agent_id=agent_id or "general",
                success=True, output="ok", error=None, evidence=[])

    async def run(registry, objective):
        engine = Engine()
        ctx = {"services": {"agent_registry": registry,
                            "agent_engine": engine}}
        await agent_tools.agent_delegate(
            {"objective": objective, "wait": True}, ctx)
        return engine.agent_id

    assert asyncio.run(run(
        Registry(), "research current best practices, cite sources")) == "research"
    # Research disabled: fall back instead of hard-failing.
    assert asyncio.run(run(
        Registry(research_enabled=False),
        "research current best practices")) is None
    # Bare "latest" no longer reroutes development work.
    assert asyncio.run(run(
        Registry(), "fix the latest failing test")) is None
