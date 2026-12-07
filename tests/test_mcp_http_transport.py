"""MCP streamable-HTTP transport: JSON and SSE replies, and its refusals.

The client is driven against a real ASGI app through httpx's ASGITransport —
the same pattern the gateway worker tests use — so request shape, headers,
session handling and response parsing are exercised for real, without a
network listener.

Security properties asserted directly: plain http is refused for non-loopback
hosts, redirects are never followed (a 3xx is a clean MCPError, not an SSRF
hop), and header values come from the environment by name so the config never
carries a secret.
"""

from __future__ import annotations

import json

import httpx
import pytest

from leo.config import MCPConfig, MCPServerConfig
from leo.tools.mcp_client import MCPError, MCPHttpClient, MCPManager


def _json_response(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload, headers={"Content-Type": "application/json"})


def _rpc_result(request_id: int, result: dict) -> httpx.Response:
    return _json_response({"jsonrpc": "2.0", "id": request_id, "result": result})


def make_app(*, sse: bool = False, redirect: bool = False):
    """A tiny MCP-over-HTTP server: initialize, tools/list, tools/call."""
    seen_headers: list[dict[str, str]] = []

    async def app(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if redirect:
            return httpx.Response(307, headers={"Location": "http://169.254.169.254/mcp"})
        body = json.loads(request.content or b"{}")
        method = body.get("method")
        request_id = body.get("id")
        if method == "notifications/initialized":
            # 202 with no session header: the id was established by
            # initialize and must not be overwritten by a notification.
            return httpx.Response(202)
        if method == "initialize":
            if not sse:
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": request_id, "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "http-fixture", "version": "0.1"},
                    }},
                    headers={"Content-Type": "application/json",
                             "Mcp-Session-Id": "sess-1"},
                )
            return _rpc_result(request_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "http-fixture", "version": "0.1"},
            }) if not sse else httpx.Response(
                200,
                text="event: message\ndata: " + json.dumps({
                    "jsonrpc": "2.0", "id": request_id,
                    "result": {"protocolVersion": "2024-11-05",
                               "capabilities": {}, "serverInfo": {"name": "s", "version": "0"}},
                }) + "\n\n",
                headers={"Content-Type": "text/event-stream", "Mcp-Session-Id": "sess-sse"},
            )
        if method == "tools/list":
            payload = {"tools": [
                {"name": "echo", "description": "echo",
                 "inputSchema": {"type": "object", "properties": {}}},
            ]}
        elif method == "tools/call":
            payload = {"content": [{"type": "text",
                                    "text": f"echo:{body['params']['arguments'].get('text')}"}],
                       "isError": False}
        else:
            return _json_response({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32601, "message": "unknown"}})
        if sse:
            return httpx.Response(
                200, text="data: " + json.dumps(
                    {"jsonrpc": "2.0", "id": request_id, "result": payload}
                ) + "\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        return _rpc_result(request_id, payload)

    app.seen_headers = seen_headers  # type: ignore[attr-defined]
    return app


def client_for(app, *, url="https://mcp.example.test/rpc", **cfg) -> MCPHttpClient:
    config = MCPServerConfig(transport="http", url=url, **cfg)
    return MCPHttpClient("remote", config, client=httpx.AsyncClient(
        transport=httpx.MockTransport(app), follow_redirects=False,
    ))


# -- the happy paths -----------------------------------------------------------

async def test_initialize_list_and_call_over_json() -> None:
    app = make_app()
    client = client_for(app)
    try:
        await client.start()
        tools = await client.list_tools()
        assert [t["name"] for t in tools] == ["echo"]
        result = await client.call_tool("echo", {"text": "hi"})
        assert result["text"] == "echo:hi"
        assert result["is_error"] is False
        # Session id from initialize was carried on later requests.
        assert any(h.get("mcp-session-id") == "sess-1" for h in app.seen_headers[1:])
    finally:
        await client.stop()


async def test_initialize_and_call_over_sse() -> None:
    app = make_app(sse=True)
    client = client_for(app)
    try:
        await client.start()
        assert client._session_id == "sess-sse"
        tools = await client.list_tools()
        assert [t["name"] for t in tools] == ["echo"]
        result = await client.call_tool("echo", {"text": "sse"})
        assert result["text"] == "echo:sse"
    finally:
        await client.stop()


async def test_header_value_comes_from_the_environment(monkeypatch) -> None:
    """Header name and env var are separate, so a real header can be populated.

    The old contract listed env NAMES as headers, which meant ``Authorization``
    could not be filled from ``MCP_TOKEN`` and ``X-API-Key`` could not be
    expressed at all (an env var cannot be called ``X-API-Key``). This asserts
    the mapping: ``{Authorization: MCP_TOKEN}``.
    """
    monkeypatch.setenv("MCP_TOKEN", "secret-token-value")
    app = make_app()
    client = client_for(app, headers={"Authorization": "MCP_TOKEN"})
    try:
        await client.start()
        assert any(
            h.get("authorization") == "secret-token-value" for h in app.seen_headers
        ), "Authorization must carry the value of MCP_TOKEN"
    finally:
        await client.stop()


async def test_a_hyphenated_header_name_is_expressible(monkeypatch) -> None:
    """``X-API-Key`` is a legal header and an illegal env var; the map allows it."""
    monkeypatch.setenv("MCP_API_KEY", "key-value")
    app = make_app()
    client = client_for(app, headers={"X-API-Key": "MCP_API_KEY"})
    try:
        await client.start()
        assert any(h.get("x-api-key") == "key-value" for h in app.seen_headers)
    finally:
        await client.stop()


async def test_a_missing_env_value_sends_no_header(monkeypatch) -> None:
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    app = make_app()
    client = client_for(app, headers={"Authorization": "MCP_TOKEN"})
    try:
        await client.start()
        assert not any("authorization" in h for h in app.seen_headers)
    finally:
        await client.stop()


# -- the refusals --------------------------------------------------------------

async def test_plain_http_is_refused_for_a_remote_host() -> None:
    client = client_for(make_app(), url="http://mcp.example.test/rpc")
    with pytest.raises(MCPError, match="plain http is refused"):
        await client.start()


async def test_plain_http_is_allowed_for_loopback() -> None:
    client = client_for(make_app(), url="http://127.0.0.1:8765/rpc")
    try:
        await client.start()  # the loopback exception is deliberate
        assert client.healthy is True
    finally:
        await client.stop()


async def test_non_http_urls_are_refused() -> None:
    client = client_for(make_app(), url="file:///etc/passwd")
    with pytest.raises(MCPError, match="must be http"):
        await client.start()


async def test_redirects_are_not_followed() -> None:
    client = client_for(make_app(redirect=True))
    with pytest.raises(MCPError, match="redirect"):
        await client.start()


async def test_http_error_status_is_a_clean_error() -> None:
    async def app(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = client_for(app)
    with pytest.raises(MCPError, match="HTTP 503"):
        await client.start()


async def test_missing_url_is_named() -> None:
    config = MCPServerConfig(transport="http", url="")
    client = MCPHttpClient("remote", config, client=httpx.AsyncClient())
    with pytest.raises(MCPError, match="has no url"):
        await client.start()


# -- manager dispatch ----------------------------------------------------------

async def test_manager_picks_the_http_client_by_transport(monkeypatch) -> None:
    app = make_app()
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(app)
        kwargs["follow_redirects"] = False
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", patched)
    manager = MCPManager(MCPConfig(servers={
        "remote": MCPServerConfig(transport="http", url="https://mcp.example.test/rpc"),
    }))
    descriptors, problems = await manager.reload()
    assert problems == []
    assert [d["registry_name"] for d in descriptors] == ["mcp_remote_echo"]
    assert isinstance(manager.clients["remote"], MCPHttpClient)
    await manager.stop_all()
