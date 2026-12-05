"""The MCP client: real child process, registry routing, reload command.

The client is tested against a real stdio MCP server (tests/fixtures/
mcp_echo_server.py), not a mock: the handshake, tools/list and tools/call all
cross an actual pipe. The security property asserted directly is that MCP
tools enter the ordinary registry with an mcp_ prefix — the same permissions,
scoped-tools and audit path as native tools, no bypass.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from leo.config import MCPConfig, MCPServerConfig, ModelConfig, ModelProviderConfig, Settings
from leo.tools.mcp_client import (
    MCPClient,
    MCPError,
    MCPManager,
    make_handler,
    register_mcp_tools,
    sanitize_tool_name,
)

SERVER = str(Path(__file__).parent / "fixtures" / "mcp_echo_server.py")


def server_config(**overrides) -> MCPServerConfig:
    defaults = {
        "command": sys.executable,
        "args": [SERVER],
        "env": ["PATH", "HOME"],
    }
    defaults.update(overrides)
    return MCPServerConfig(**defaults)


def tool_names(registry) -> list[str]:
    return [spec.name for spec in registry.list_specs()]


# -- the client against a real process ----------------------------------------

async def test_handshake_list_and_call_over_a_real_pipe() -> None:
    client = MCPClient("fixture", server_config())
    try:
        await client.start()
        tools = await client.list_tools()
        assert {t["name"] for t in tools} == {"echo", "add"}
        result = await client.call_tool("echo", {"text": "hello"})
        assert result["text"] == "echo:hello"
        assert result["is_error"] is False
        result = await client.call_tool("add", {"a": 2, "b": 3})
        assert result["text"] == "5"
    finally:
        await client.stop()


async def test_timeout_fails_the_request_and_marks_unhealthy() -> None:
    # A process that never answers the initialize handshake: the request must
    # fail with a timeout error and the client must report itself unhealthy,
    # so the next reload restarts it instead of reusing a wedged pipe.
    slow = MCPClient("slow", MCPServerConfig(
        command=sys.executable,
        args=["-c", "import time; time.sleep(5)"],
        timeout_seconds=0.1,
    ))
    try:
        with pytest.raises(MCPError, match="timed out"):
            await slow.start()
        assert slow.healthy is False
    finally:
        await slow.stop()


async def test_missing_command_is_a_clean_error() -> None:
    client = MCPClient("ghost", server_config(command="/does/not/exist"))
    with pytest.raises(MCPError, match="cannot spawn"):
        await client.start()


# -- names and registration ---------------------------------------------------

def test_sanitize_tool_name_is_registry_safe() -> None:
    assert sanitize_tool_name("GitHub API", "create/issue") == "mcp_github_api_create_issue"


async def test_manager_reload_registers_through_the_executor_path() -> None:
    from leo.security import PermissionManagerImpl
    from leo.tools import ToolRegistry

    events = __import__("leo.events", fromlist=["EventBus"]).EventBus()
    settings = Settings()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()

    manager = MCPManager(MCPConfig(servers={"fixture": server_config()}))
    descriptors, problems = await manager.reload()
    assert problems == []
    registered = register_mcp_tools(registry, manager)
    assert "mcp_fixture_echo" in registered
    assert "mcp_fixture_add" in registered

    # The tool is a first-class spec: ordinary category metadata, MCP risk.
    spec = registry.get("mcp_fixture_echo").spec
    assert spec.category == "mcp"
    assert str(spec.risk.value) == "medium"
    assert spec.input_schema["properties"]["text"] == {"type": "string"}

    # The handler goes through make_handler -> manager.call; same signature
    # as a native handler.
    handler = registry.get("mcp_fixture_echo").handler
    assert handler.__name__ == "handler"
    result = await handler({"text": "x"}, {})
    assert result["text"] == "echo:x"
    await manager.stop_all()


async def test_unreachable_server_is_a_problem_not_a_crash() -> None:
    manager = MCPManager(MCPConfig(servers={
        "fixture": server_config(),
        "ghost": server_config(command="/does/not/exist"),
    }))
    descriptors, problems = await manager.reload()
    assert "mcp_fixture_echo" in {d["registry_name"] for d in descriptors}
    assert any("ghost" in problem for problem in problems)
    await manager.stop_all()


async def test_allowed_and_denied_lists_filter_descriptors() -> None:
    manager = MCPManager(MCPConfig(servers={
        "fixture": server_config(allowed_tools=["add"], denied_tools=["echo"]),
    }))
    descriptors, _ = await manager.reload()
    names = {d["remote_name"] for d in descriptors}
    assert names == {"add"}
    await manager.stop_all()


async def test_reload_reflects_removal_not_stacking() -> None:
    from leo.security import PermissionManagerImpl
    from leo.tools import ToolRegistry

    events = __import__("leo.events", fromlist=["EventBus"]).EventBus()
    settings = Settings()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()

    manager = MCPManager(MCPConfig(servers={"fixture": server_config()}))
    await manager.reload()
    register_mcp_tools(registry, manager)
    first = tool_names(registry)

    # Shrink the server's tool set to add-only and reload: the removed tool
    # must disappear, not linger.
    manager.config.servers["fixture"] = server_config(allowed_tools=["add"])
    await manager.reload()
    register_mcp_tools(registry, manager)
    second = tool_names(registry)
    assert "mcp_fixture_add" in second
    assert "mcp_fixture_echo" not in second
    assert len(second) < len(first) or "mcp_fixture_echo" not in second
    await manager.stop_all()

# -- composition root end-to-end ----------------------------------------------

@pytest.fixture
async def mcp_app(monkeypatch, tmp_path):
    from leo.core import LeoApp

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    settings.mcp = MCPConfig(servers={"fixture": server_config()})
    app = LeoApp(settings)
    await app.initialize()
    yield app
    await app.shutdown()


async def test_boot_loads_mcp_tools_and_executor_executes_one(mcp_app) -> None:
    from leo.contracts import ToolCall

    assert "mcp_fixture_echo" in [s.name for s in mcp_app.registry.list_specs()]
    result = await mcp_app.executor.execute(
        ToolCall(name="mcp_fixture_add", arguments={"a": 20, "b": 22})
    )
    assert result.success is True
    assert result.output["text"] == "42"
    assert result.decision == "allowed"


async def test_reload_mcp_reports_the_not_configured_state(mcp_app) -> None:
    mcp_app.mcp = None
    from leo.commands.builtins import reload_mcp_command
    from leo.commands.registry import CommandContext

    ctx = CommandContext(
        app=mcp_app, principal="operator", surface="cli", channel="cli",
        argv=[], raw="/reload-mcp", registry=None, conversation_id=None,  # type: ignore[arg-type]
    )
    result = await reload_mcp_command(ctx)
    assert "no MCP servers configured" in result.message
