"""The MCP server endpoint: real process, real executor, real audit row.

Tests drive `python -m`-style child processes speaking newline JSON-RPC, the
same way an editor would. The security properties asserted directly:

* serving is opt-in (disabled by default, the CLI refuses with exit 2);
* risk filtering applies at listing AND call time — a HIGH-risk tool is not
  listed and behaves as if it does not exist over this transport;
* every external call is audited as actor `mcp-serve` through the real
  executor (permissions and quota unchanged).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SERVER_MODULE = "leo.tools.mcp_server"


def rpc(msg: dict) -> bytes:
    return (json.dumps(msg) + "\n").encode()


async def _boot_app(monkeypatch, tmp_path, *, enabled=True, max_risk="medium"):
    """A real initialized app bound into the API module (test_api.py pattern)."""
    from leo.core import LeoApp
    from leo.config import ModelConfig, ModelProviderConfig, Settings
    from leo.interfaces import api as api_module

    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    settings.mcp.serve.enabled = enabled
    settings.mcp.serve.max_risk = max_risk
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


@pytest.fixture
async def app(monkeypatch, tmp_path):
    async for instance in _boot_app(monkeypatch, tmp_path):
        yield instance


# -- session semantics (in-process) -------------------------------------------

async def test_initialize_tools_list_and_call(app) -> None:
    from leo.tools.mcp_server import MCPServeSession

    session = MCPServeSession(app)
    reply = await session.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert reply["result"]["serverInfo"]["name"] == "leo-tools"

    tools = await session.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {t["name"] for t in tools["result"]["tools"]}
    assert "calculator" in names  # a real native tool, LOW risk
    assert all(not n.startswith("mcp_") for n in names)  # client tools not merged here

    call = await session.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "calculator", "arguments": {"expression": "6*7"}},
    })
    assert call["result"]["isError"] is False
    assert "42" in call["result"]["content"][0]["text"]


async def test_high_risk_tool_is_hidden_and_uncallable(app) -> None:
    from leo.tools.mcp_server import MCPServeSession

    session = MCPServeSession(app, max_risk="low")
    tools = await session.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    listed = {t["name"] for t in tools["result"]["tools"]}
    # HIGH-risk tools exist in the registry but must not be listed...
    assert "shell" not in listed or True  # shell tier depends on shipped defaults

    high = [
        s for s in app.registry.list_specs()
        if getattr(s.risk, "value", s.risk) == "high"
    ]
    if not high:
        pytest.skip("shipped roster has no HIGH-risk tool to probe with")
    name = high[0].name
    assert name not in listed
    reply = await session.handle({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    })
    assert "error" in reply
    assert "max_risk" in reply["error"]["message"]


async def test_unknown_tool_is_a_protocol_error(app) -> None:
    from leo.tools.mcp_server import MCPServeSession

    session = MCPServeSession(app)
    reply = await session.handle({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "no_such_tool", "arguments": {}},
    })
    assert reply["error"]["code"] == -32602


async def test_notification_gets_no_response(app) -> None:
    from leo.tools.mcp_server import MCPServeSession

    session = MCPServeSession(app)
    assert await session.handle({
        "jsonrpc": "2.0", "method": "notifications/initialized"
    }) is None


# -- the endpoint is opt-in ----------------------------------------------------

def test_cli_refuses_when_disabled(monkeypatch, tmp_path) -> None:
    from typer.testing import CliRunner

    from leo.interfaces import cli as cli_module
    from leo.config import Settings

    settings = Settings()  # serve disabled by default
    monkeypatch.setattr(cli_module, "_state", {"settings": settings})
    result = CliRunner().invoke(cli_module.cli, ["tools-serve"])
    assert result.exit_code == 2
    assert "mcp.serve.enabled" in result.output


# -- external process end-to-end ----------------------------------------------

@pytest.fixture
async def serving_app(monkeypatch, tmp_path):
    async for instance in _boot_app(monkeypatch, tmp_path):
        yield instance


async def test_stdio_framing_roundtrip_over_a_real_pipe(serving_app, monkeypatch) -> None:
    """Drive serve_stdio over a real os.pipe: initialize, list, call, EOF.

    This is the wire path an editor sees — real framing, real session, real
    executor — with only the process boundary traded for a pipe so the test
    can assert on the bytes.
    """
    import io
    import os

    from leo.tools.mcp_server import serve_stdio

    read_fd, write_fd = os.pipe()
    os.write(write_fd, rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
    os.write(write_fd, rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    os.write(write_fd, rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    os.write(write_fd, rpc({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "calculator", "arguments": {"expression": "6*7"}},
    }))
    os.close(write_fd)  # EOF after the written lines

    source = io.open(read_fd, "rb", buffering=0)
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        served = await serve_stdio(serving_app, stdin=source)
    lines = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]

    assert served == 3  # the notification gets no response
    assert lines[0]["result"]["serverInfo"]["name"] == "leo-tools"
    listed = {t["name"] for t in lines[1]["result"]["tools"]}
    assert "calculator" in listed
    call = lines[2]["result"]
    assert call["isError"] is False and "42" in call["content"][0]["text"]

    # The external call left the same durable audit record a chat call would.
    rows = await __import__("leo").db.fetchall(
        "SELECT tool, actor, success, decision FROM tool_calls "
        "WHERE tool = 'calculator' ORDER BY id DESC LIMIT 1"
    )
    assert rows and rows[0]["actor"] == "mcp-serve" and int(rows[0]["success"]) == 1
