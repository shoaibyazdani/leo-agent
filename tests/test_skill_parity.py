"""Skill-use parity: mandatory loading, visible use, learned triggers, no drop."""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import SkillManifest
from leo.core import LeoApp
from leo.events import EventBus
from leo.skills.registry import SkillRegistry


@pytest.fixture
async def registry(tmp_path):
    from leo import db

    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    skills = SkillRegistry(events=EventBus(), permissions=None, actor="tester")
    await skills.ready()
    return skills


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    from leo.agents.registry import AgentRegistry

    original_load = AgentRegistry.load_specialists

    async def tolerant_load(self, *, services=None, tool_registry=None):
        try:
            return await original_load(self, services=services, tool_registry=tool_registry)
        except RuntimeError as exc:
            if "declares grants absent" not in str(exc):
                raise
            return await original_load(self, services=services, tool_registry=None)

    monkeypatch.setattr(AgentRegistry, "load_specialists", tolerant_load)
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance
    await instance.shutdown()


async def _add(skills: SkillRegistry, name: str, description: str, **extra) -> None:
    await skills.register(SkillManifest(
        name=name,
        description=description,
        documentation=extra.pop("documentation", "STEP 1: do the work."),
        created_by=extra.pop("created_by", "agent"),
        category=extra.pop("category", "ops"),
        source="native",
        **extra,
    ))


# ------------------------------------------------------------------ index


async def test_index_entries_never_caps_at_fifty(registry):
    for index in range(55):
        await _add(registry, f"skill-{index:02d}", f"Use for parity task {index}")
    entries = registry.index_entries()
    custom = [entry for entry in entries if entry["name"].startswith("skill-")]
    assert len(custom) == 55
    assert {entry["name"] for entry in custom} == {
        f"skill-{index:02d}" for index in range(55)
    }


async def test_prompt_index_keeps_overflow_as_names_only(registry):
    for index in range(20):
        await _add(registry, f"skill-{index:02d}", f"Use for parity task {index}")
    block = registry.index_prompt_block(max_chars=1800)
    assert "names only" in block
    for index in range(20):
        assert f"skill-{index:02d}" in block, "a skill was silently dropped"

    # A budget too small even for names still says how many were omitted.
    tiny = registry.index_prompt_block(max_chars=1)
    assert "more skills omitted" in tiny


async def test_prompt_index_is_mandatory(registry):
    await _add(registry, "cron-pipeline-operator", "operate and switch cron pipelines")
    block = registry.index_prompt_block()
    assert "MUST" in block
    assert "skill_read" in block
    assert "follow its instructions" in block


# ------------------------------------------------------------- recommendation


async def test_recommended_procedure_is_mandatory(app):
    await _add(
        app.skills, "cron-pipeline-operator",
        "operate and switch cron pipelines",
        documentation="STEP 1: inspect systemd. STEP 2: switch the model.",
    )
    block = await app._recommended_skill_block(
        "switch all crons which are using the free model"
    )
    assert "RECOMMENDED SKILL: cron-pipeline-operator" in block
    assert "Follow this procedure" in block
    assert "STEP 1: inspect systemd" in block


async def test_learned_workflow_matches_by_tool_scope(app):
    await _add(
        app.skills, "learned-tool-sequence-abcdef12",
        "Recurring workflow using shell, read_file",
        category="learned-workflows",
        origin={
            "learned_by": "self_improvement",
            "tools": ["shell", "read_file"],
            "kind": "recurring_workflow",
        },
        documentation="Learned: run the shell step, then read the result.",
    )
    block = await app._recommended_skill_block("run the tests")
    assert "RECOMMENDED SKILL: learned-tool-sequence-abcdef12" in block
    assert "Learned: run the shell step" in block

    # A plain conversational turn has no tool scope, so nothing is injected.
    assert await app._recommended_skill_block("hello there") == ""


async def test_legacy_learned_skill_derives_tools_from_documented_pattern(app):
    await _add(
        app.skills, "learned-tool-sequence-22222222",
        "Recurring work with read_file, shell",
        category="learned-workflows",
        origin={"learned_by": "self_improvement", "kind": "recurring_workflow"},
        documentation=(
            "Recurring workflow learned from LEO's own completed turns.\n"
            "Pattern: read_file, shell\n"
            "Use when the task matches this tool pattern."
        ),
    )
    block = await app._recommended_skill_block("run the tests")
    assert "RECOMMENDED SKILL: learned-tool-sequence-22222222" in block


async def test_single_tool_learned_skill_does_not_match_every_scope_turn(app):
    await _add(
        app.skills, "learned-tool-sequence-11111111",
        "Recurring workflow using shell",
        category="learned-workflows",
        origin={
            "learned_by": "self_improvement",
            "tools": ["shell"],
            "kind": "recurring_workflow",
        },
        documentation="Generic single-tool workflow.",
    )
    assert await app._recommended_skill_block("run the tests") == ""


async def test_recommendation_emits_a_visible_event(app):
    await _add(
        app.skills, "cron-pipeline-operator",
        "operate and switch cron pipelines",
        documentation="STEP 1: inspect systemd.",
    )
    captured: list[dict] = []

    async def capture(event) -> None:
        captured.append(event.payload)

    app.events.subscribe("skill.recommended", capture)
    await app._recommended_skill_block("switch all crons now")
    assert captured
    assert captured[-1]["name"] == "cron-pipeline-operator"
    assert captured[-1]["match"] == "text"
