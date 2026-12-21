"""Skill read notice: "📚 Reading skill <name>" on the asking chat only."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo.config import Settings
from leo.contracts import TurnContext, reset_turn_context, set_turn_context
from leo.skills.read_notice import SkillReadNotice


class FakeAdapter:
    channel = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.fail = False
        self.plain_text = False

    async def send(self, target: str, text: str, *, silent: bool = False,
                   plain_text: bool = False):
        if self.fail:
            raise RuntimeError("network down")
        self.sent.append((target, text, silent))
        self.plain_text = plain_text
        return {"message_id": "1"}


class FakeGateway:
    def __init__(self, adapters: dict) -> None:
        self.adapters = adapters

    def _adapter(self, channel: str):
        if channel not in self.adapters:
            raise RuntimeError("no adapter")
        return self.adapters[channel]


@pytest.fixture
def env():
    # No enabling here: the notice is on by default, and the fixture proves
    # the shipped default is what announces.
    settings = Settings()
    adapter = FakeAdapter()
    gateway = FakeGateway({"telegram": adapter})
    notice = SkillReadNotice(gateway, settings)
    return SimpleNamespace(notice=notice, adapter=adapter, settings=settings,
                           gateway=gateway)


async def test_a_skill_read_is_announced_on_the_asking_chat(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.announce("graphify", {}) is True
    finally:
        reset_turn_context(token)
    target, text, silent = env.adapter.sent[0]
    assert target == "525083981"
    assert text == "📚 Reading skill Graphify"
    assert silent is True
    # Underscores in a skill name must not be read as Markdown emphasis, so the
    # notice is sent as literal text.
    assert env.adapter.plain_text is True


async def test_an_underscored_name_stays_literal(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.announce("approval_friction_analysis", {}) is True
    finally:
        reset_turn_context(token)
    text = env.adapter.sent[0][1]
    assert text == "📚 Reading skill Approval Friction Analysis"
    assert env.adapter.plain_text is True


async def test_a_repeat_read_is_held_back(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.announce("graphify", {}) is True
        assert await env.notice.announce("graphify", {}) is False
    finally:
        reset_turn_context(token)
    assert len(env.adapter.sent) == 1


async def test_a_background_review_is_never_announced(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.announce("graphify", {"actor": "review:engine"}) is False
    finally:
        reset_turn_context(token)
    assert env.adapter.sent == []


async def test_no_chat_means_no_message(env) -> None:
    env.gateway.adapters.clear()
    assert await env.notice.announce("graphify", {}) is False
    assert env.adapter.sent == []


async def test_a_failed_send_is_counted_not_raised(env) -> None:
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    env.adapter.fail = True
    try:
        assert await env.notice.announce("graphify", {}) is False
    finally:
        reset_turn_context(token)
    assert env.notice.failed == 1


async def test_disabled_by_config(env) -> None:
    env.settings.skills.read_notice.enabled = False
    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        assert await env.notice.announce("graphify", {}) is False
    finally:
        reset_turn_context(token)
    assert env.adapter.sent == []


def test_the_notice_is_on_by_default() -> None:
    """Hermes always shows the skill read; LEO shipped it off, so the
    operator never saw it. The switch stays as a headless opt-out only."""
    assert Settings().skills.read_notice.enabled is True


async def test_a_recommended_skill_load_announces_on_the_asking_chat(env) -> None:
    """Regression: the pre-turn recommendation called ``skill_read`` with
    ``services={"skills": ...}`` only, omitting ``skill_read_notice``, so the
    common load path never announced even with the notice enabled (the VPS
    had it enabled in leo.yaml and still saw nothing). The explicit model
    ``skill_read`` path was fine: the executor passes the full services."""
    from leo.core.app import LeoApp
    from leo.events import EventBus

    class _Skills:
        def index_entries(self):
            return [{
                "name": "cron-pipeline-operator",
                "description": "operate and switch cron pipelines",
                "category": "ops",
            }]

        async def get(self, name):
            return {
                "name": name,
                "documentation": "STEP 1: inspect systemd.",
                "has_handler": False,
            }

        async def files(self, name):
            return []

        async def bump_usage(self, name, kind):
            return None

    app = LeoApp.__new__(LeoApp)
    app.skills = _Skills()
    app.skill_read_notice = env.notice
    app.settings = env.settings
    app.events = EventBus()
    app.progress = SimpleNamespace(note=lambda *args, **kwargs: None)

    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        block = await app._recommended_skill_block(
            "switch all crons which are using the free model"
        )
    finally:
        reset_turn_context(token)
    assert "RECOMMENDED SKILL: cron-pipeline-operator" in block
    assert env.adapter.sent == [
        ("525083981", "📚 Reading skill Cron Pipeline Operator", True)
    ]


async def test_an_explicit_skill_read_announces(env) -> None:
    """The model-called path: the executor passes the full services mapping,
    notice included, and the handler announces from it."""
    from leo.tools.skill_tools import skill_read

    class _Skills:
        async def get(self, name):
            return {"name": name, "documentation": "Do it.", "has_handler": False}

        async def files(self, name):
            return []

        async def bump_usage(self, name, kind):
            return None

    turn = TurnContext(principal="chat", channel="telegram", target="525083981")
    token = set_turn_context(turn)
    try:
        result = await skill_read(
            {"name": "graphify"},
            {"services": {"skills": _Skills(), "skill_read_notice": env.notice},
             "actor": "assistant"},
        )
    finally:
        reset_turn_context(token)
    assert result["found"] is True
    assert env.adapter.sent == [("525083981", "📚 Reading skill Graphify", True)]
