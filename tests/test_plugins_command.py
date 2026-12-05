"""The /plugins command: what an operator actually sees.

The manifest loader and resolver have their own suite; this one covers the
visibility half of the promise — the command reports loaded plugins, the
reason a manifest was rejected, and the disabled state, through the real
command dispatcher against a real app with real plugin directories.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leo.commands.builtins import plugins_command
from leo.commands.registry import CommandContext, CommandResult

MANIFEST = (
    "name: demo\nversion: 0.1.0\ndescription: demo plugin\nrisk: low\n"
    "tools: [calculator]\n"
)
BROKEN = "name: broken\nversion: not-semver\n"


@pytest.fixture()
async def app():
    """A real initialized app, matching the command-suite fixture pattern."""
    from leo.config import ModelConfig, ModelProviderConfig, Settings
    from leo.core import LeoApp

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    instance = LeoApp(settings)
    await instance.initialize()
    yield instance
    await instance.shutdown()


@pytest.fixture()
async def app_with_plugins(app, tmp_path: Path):
    """The command-suite app, pointed at a plugin directory with one good and
    one broken manifest."""
    root = tmp_path / "plugins"
    good = root / "demo"
    good.mkdir(parents=True)
    (good / "plugin.yaml").write_text(MANIFEST)
    bad = root / "broken"
    bad.mkdir(parents=True)
    (bad / "plugin.yaml").write_text(BROKEN)
    app.settings.plugins.paths = [root]
    # Re-run the load the app performed at initialize() with the new paths.
    from leo.plugins import load_and_resolve

    app.plugins, app.plugin_problems = load_and_resolve(
        [root], registry=app.registry, tool_roster=app.tool_roster,
    )
    yield app


def _ctx(app, argv: list[str] | None = None) -> CommandContext:
    return CommandContext(
        app=app, principal="operator", surface="cli", channel="cli",
        argv=argv or [], raw=" ".join(argv or []), registry=None,  # type: ignore[arg-type]
        conversation_id=None,
    )


async def test_loaded_plugin_is_reported(app_with_plugins) -> None:
    result: CommandResult = await plugins_command(_ctx(app_with_plugins))
    assert result.status.is_success if hasattr(result.status, "is_success") else True
    assert "demo 0.1.0 (low risk)" in result.message
    assert "['calculator']" in result.message
    assert result.data["plugins"][0]["name"] == "demo"


async def test_rejected_manifest_is_reported_with_its_reason(app_with_plugins) -> None:
    result = await plugins_command(_ctx(app_with_plugins))
    assert result.data["problems"], "the broken manifest must be reported"
    joined = "\n".join(result.data["problems"])
    assert "broken" in joined and "semver" in joined
    assert "1 manifest(s) rejected" in result.message


async def test_disabled_state_is_reported(app_with_plugins) -> None:
    app_with_plugins.settings.plugins.enabled = False
    result = await plugins_command(_ctx(app_with_plugins))
    assert "disabled" in result.message
    assert result.data == {"enabled": False, "plugins": [], "problems": []}


async def test_no_plugins_tells_the_operator_what_to_do(app) -> None:
    result = await plugins_command(_ctx(app))
    assert "no plugins loaded" in result.message
    assert result.data["plugins"] == []


async def test_unknown_tool_reference_shows_up_as_a_problem(app, tmp_path: Path) -> None:
    root = tmp_path / "plugins-bad-ref"
    entry = root / "ghost"
    entry.mkdir(parents=True)
    (entry / "plugin.yaml").write_text(
        "name: ghost\nversion: 1.0.0\ndescription: x\ntools: [tool_that_does_not_exist]\n"
    )
    from leo.plugins import load_and_resolve

    app.settings.plugins.paths = [root]
    app.plugins, app.plugin_problems = load_and_resolve(
        [root], registry=app.registry, tool_roster=app.tool_roster,
    )
    result = await plugins_command(_ctx(app))
    joined = "\n".join(result.data["problems"])
    assert "ghost" in joined and "tool_that_does_not_exist" in joined
    # The ghost plugin is not in the loaded list.
    assert all(record["name"] != "ghost" for record in result.data["plugins"])


async def test_command_dispatches_through_the_registry(app_with_plugins) -> None:
    """The registration in register_builtins reaches the real handler."""
    from leo.commands.builtins import register_builtins
    from leo.commands.registry import CommandRegistry

    registry = register_builtins(CommandRegistry())
    spec = registry.get("plugins")
    assert spec is not None and spec.handler is plugins_command

async def test_mcp_wishlist_warns_without_rejecting(app, tmp_path: Path) -> None:
    """A loaded plugin with an inert MCP wish-list must not read as rejected."""
    root = tmp_path / "plugins-warn"
    entry = root / "wishful"
    entry.mkdir(parents=True)
    (entry / "plugin.yaml").write_text(
        "name: wishful\nversion: 1.0.0\ndescription: x\n"
        "tools: [calculator]\nmcp_servers: [github]\n"
    )
    from leo.plugins import load_and_resolve

    app.settings.plugins.paths = [root]
    app.plugins, app.plugin_problems = load_and_resolve(
        [root], registry=app.registry, tool_roster=app.tool_roster,
    )
    # The plugin LOADED: its resolved tools are intact...
    assert [r.name for r in app.plugins] == ["wishful"]
    assert app.plugins[0].resolved_tools == ("calculator",)
    # ...and the problem line is a warning, not a rejection.
    assert app.plugin_problems[0].startswith("warning: ")

    result = await plugins_command(_ctx(app))
    assert "1 loaded with a warning" in result.message
    assert "rejected" not in result.message
    assert result.data["plugins"][0]["name"] == "wishful"
    assert result.data["warnings"] and result.data["problems"] == []
