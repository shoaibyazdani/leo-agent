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
