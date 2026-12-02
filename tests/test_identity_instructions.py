"""Import USER.md/MEMORY.md directives into the standing-instruction store."""

from __future__ import annotations

import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.core import LeoApp


@pytest.fixture
async def app(monkeypatch: pytest.MonkeyPatch, tmp_path):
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
    home = tmp_path / "leo-home"
    home.mkdir()
    monkeypatch.setenv("LEO_HOME", str(home))
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance, home
    await instance.shutdown()


async def test_identity_directives_become_standing_instructions(app):
    instance, home = app
    (home / "USER.md").write_text(
        "# User\n\n"
        "- Always push back on opinions that look wrong.\n"
        "- Prefer concise answers.\n"
        "- This is just profile prose, not a directive.\n",
        encoding="utf-8",
    )
    (home / "MEMORY.md").write_text(
        "# Memory\n\n"
        "- Never use the lion emoji.\n"
        "- Always push back on opinions that look wrong.\n",
        encoding="utf-8",
    )

    first = await instance.import_identity_instructions()
    assert first == {"scanned": 4, "added": 3, "skipped": 1}
    contents = [item.content for item in await instance.instructions.list()]
    assert "Always push back on opinions that look wrong." in contents
    assert "Prefer concise answers." in contents
    assert "Never use the lion emoji." in contents
    assert len(contents) == 3

    second = await instance.import_identity_instructions()
    assert second["added"] == 0
    assert second["skipped"] == 4
    assert len(await instance.instructions.list()) == 3


async def test_missing_identity_files_are_not_an_error(app):
    instance, _ = app
    counts = await instance.import_identity_instructions()
    assert counts == {"scanned": 0, "added": 0, "skipped": 0}
    assert await instance.instructions.list() == []
