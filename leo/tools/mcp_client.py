"""MCP client: stdio transport, routed through LEO's existing executor.

An MCP server is configured in ``leo.yaml`` under ``mcp.servers``; its tools
are registered into the normal ``ToolRegistry`` with an ``mcp_`` prefix so
permissions, scoped tools, quota and the audit table apply unchanged. Nothing
about the MCP path bypasses the executor: the handler is an ordinary tool
handler that happens to speak JSON-RPC to a child process.

Scope, stated honestly in one place: **stdio only**. The streamable-HTTP
transport needs origin, redirect and header-handling decisions that deserve
their own review; a half-configured network transport would be worse than
none. ``mcp/servers`` over HTTP is a named follow-up, not a silent gap.

Framing is newline-delimited JSON (one message per line, per the MCP stdio
transport). Each client owns one child process; a request that outlives its
timeout fails that request and marks the client unhealthy — the next reload
restarts the process rather than leaving a wedged pipe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from ..config import MCPConfig, MCPServerConfig

_LOG = logging.getLogger("leo.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"
INITIALIZE_TIMEOUT_SECONDS = 15.0
_SANITIZE = re.compile(r"[^a-z0-9_]")


class MCPError(RuntimeError):
    """Any MCP transport or protocol failure worth surfacing to the caller."""


def _content_result(server: str, tool: str, result: dict[str, Any]) -> dict[str, Any]:
    """The canonical tool-result shape both transports return."""
    text_parts: list[str] = []
    for block in result.get("content", []) or []:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
    return {
        "server": server,
        "tool": tool,
        "text": "\n".join(text_parts),
        "is_error": bool(result.get("isError", False)),
    }


class MCPClient:
    """One MCP server over stdio: newline-delimited JSON-RPC 2.0."""

    def __init__(self, name: str, config: MCPServerConfig) -> None:
        self.name = name
        self.config = config
        self._process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._next_id = 1
        self.healthy = False

    async def start(self) -> None:
        """Spawn the child process and complete the initialize handshake."""
        # Always an explicit, minimal environment. `env=None` would hand the
        # child LEO's ENTIRE service environment — every API token and DSN —
        # which is exactly the leak the names-only env contract exists to
        # prevent. The selected names plus the bare process essentials go in;
        # nothing else does.
        selected = {
            name: value for name, value in os.environ.items()
            if name in set(self.config.env)
        }
        child_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(Path.home())),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            **selected,
        }
        try:
            self._process = await asyncio.create_subprocess_exec(
                self.config.command, *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=child_env,
            )
        except (OSError, FileNotFoundError) as exc:
            raise MCPError(f"cannot spawn MCP server {self.name!r}: {exc}") from exc
        self._reader_task = asyncio.create_task(self._read_loop())
        result = await self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "leo-agent", "version": "1.0.0"},
            },
            timeout=INITIALIZE_TIMEOUT_SECONDS,
        )
        if not isinstance(result, dict):
            raise MCPError(f"MCP server {self.name!r} returned a bad initialize result")
        await self._notify("notifications/initialized")
        self.healthy = True

    async def stop(self) -> None:
        self.healthy = False
        process, self._process = self._process, None
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MCPError(f"MCP server {self.name!r} stopped"))
        self._pending.clear()
        if process is not None and process.returncode is None:
            try:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=5.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    process.kill()
                except ProcessLookupError:
                    pass

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise MCPError(f"MCP server {self.name!r} returned a bad tools/list result")
        return tools

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self._request(
            "tools/call", {"name": tool, "arguments": arguments}
        )
        if not isinstance(result, dict):
            raise MCPError(f"MCP server {self.name!r} returned a bad tools/call result")
        return _content_result(self.name, tool, result)

    async def _request(
        self, method: str, params: dict[str, Any], *, timeout: float | None = None
    ) -> Any:
        if self._process is None or self._process.stdin is None:
            raise MCPError(f"MCP server {self.name!r} is not running")
        request_id = self._next_id
        self._next_id += 1
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        line = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        try:
            self._process.stdin.write(line.encode() + b"\n")
            await self._process.stdin.drain()
            effective = timeout if timeout is not None else self.config.timeout_seconds
            return await asyncio.wait_for(future, timeout=effective)
        except asyncio.TimeoutError as exc:
            self.healthy = False
            raise MCPError(
                f"MCP server {self.name!r} timed out after {effective:.0f}s on {method}"
            ) from exc
        finally:
            self._pending.pop(request_id, None)

    async def _notify(self, method: str) -> None:
        if self._process is None or self._process.stdin is None:
            raise MCPError(f"MCP server {self.name!r} is not running")
        line = json.dumps({"jsonrpc": "2.0", "method": method})
        self._process.stdin.write(line.encode() + b"\n")
        await self._process.stdin.drain()

    async def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        try:
            while True:
                raw = await self._process.stdout.readline()
                if not raw:
                    # EOF: the child is gone. Fail every pending request now
                    # (not at timeout), clear the map, and mark unhealthy so
                    # the next reload restarts the process.
                    self._fail_pending(f"MCP server {self.name!r} exited")
                    self.healthy = False
                    break
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue  # a bad line is dropped; the protocol is line-based
                if not isinstance(message, dict) or "id" not in message:
                    continue  # notifications are not requested by this client
                future = self._pending.get(message["id"])
                if future is None or future.done():
                    continue
                if "error" in message:
                    future.set_exception(
                        MCPError(f"MCP server {self.name!r}: {message['error']}")
                    )
                else:
                    future.set_result(message.get("result"))
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - the loop must not die silently
            _LOG.warning("MCP reader loop for %r failed: %s", self.name, exc)
            self._fail_pending(f"MCP server {self.name!r} crashed")
            self.healthy = False

    def _fail_pending(self, message: str) -> None:
        """Fail every in-flight request — used for a crashed loop AND for EOF.

        A child that exits makes readline() return b""; without this, an
        in-flight call would hang until its full timeout and later writes
        would raise an uncaught BrokenPipeError instead of an MCPError.
        """
        for future in self._pending.values():
            if not future.done():
                future.set_exception(MCPError(message))
        self._pending.clear()


def sanitize_tool_name(server: str, tool: str) -> str:
    """The registry-facing name: ``mcp_<server>_<tool>``, registry-safe."""
    return "mcp_" + "_".join(
        _SANITIZE.sub("_", part.strip().lower()) for part in (server, tool)
    )


class MCPHttpClient:
    """One MCP server over streamable HTTP (JSON-RPC 2.0, JSON or SSE replies).

    Security decisions live here, in one place:

    * a plain-http URL is refused unless the host is loopback — a remote
      server without TLS is a credential leak waiting to happen;
    * redirects are never followed (``follow_redirects=False``): a 3xx turns
      into a clean MCPError instead of an SSRF hop past the configured URL;
    * header values are read from the environment by NAME at request time, so
      the config never carries a secret.

    Protocol shape: ``initialize`` returns the ``Mcp-Session-Id`` header that
    later requests and the final ``DELETE`` must carry; responses come back as
    ``application/json`` or as an SSE stream whose ``data:`` frames carry the
    JSON-RPC reply.
    """

    def __init__(
        self,
        name: str,
        config: MCPServerConfig,
        *,
        client: Any = None,
    ) -> None:
        self.name = name
        self.config = config
        self._client = client  # injected in tests (an httpx.AsyncClient)
        self._session_id: str | None = None
        self._next_id = 1
        self.healthy = False

    def _validate_url(self) -> str:
        import os
        from urllib.parse import urlparse

        raw = str(self.config.url or "").strip()
        if not raw:
            raise MCPError(f"MCP server {self.name!r} is transport=http but has no url")
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https"):
            raise MCPError(
                f"MCP server {self.name!r}: url must be http(s), got "
                f"{parsed.scheme or 'no scheme'!r}"
            )
        # A URL carrying userinfo (``https://token@host/``) would send a
        # credential as Basic auth from leo.yaml, which the "config never holds a
        # secret" contract forbids. Secrets belong in an env-var-named header.
        if parsed.username or parsed.password:
            raise MCPError(
                f"MCP server {self.name!r}: url must not embed credentials; "
                "put the secret in an env var and name it under headers"
            )
        host = (parsed.hostname or "").strip("[]").lower()
        if parsed.scheme == "http" and host not in ("localhost", "127.0.0.1", "::1"):
            raise MCPError(
                f"MCP server {self.name!r}: plain http is refused for non-loopback "
                f"host {host!r}; use https (a remote server without TLS leaks "
                "credentials to anyone on the path)"
            )
        _ = os  # header values are resolved per request, not here
        return raw

    def _headers(self) -> dict[str, str]:
        import os

        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        for header, env_name in self.config.headers.items():
            header = str(header or "").strip()
            env_name = str(env_name or "").strip()
            if not header or not env_name:
                continue
            value = os.environ.get(env_name)
            if value:
                # The config names header -> env var; the value comes from env.
                headers[header] = value
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def start(self) -> None:
        import httpx

        url = self._validate_url()
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False, timeout=self.config.timeout_seconds
            )
        result = await self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "leo-agent", "version": "1.0.0"},
            },
            url=url,
            timeout=INITIALIZE_TIMEOUT_SECONDS,
        )
        if not isinstance(result, dict):
            raise MCPError(f"MCP server {self.name!r} returned a bad initialize result")
        await self._notify("notifications/initialized", url=url)
        self.healthy = True

    async def stop(self) -> None:
        self.healthy = False
        client, self._client = self._client, None
        if client is None:
            return
        if self._session_id:
            try:
                await client.delete(self._validate_url(), headers=self._headers())
            except Exception:  # noqa: BLE001 - a failed session delete is not fatal
                pass
        closer = getattr(client, "aclose", None)
        if closer is not None:
            try:
                await closer()
            except Exception:  # noqa: BLE001
                pass

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise MCPError(f"MCP server {self.name!r} returned a bad tools/list result")
        return tools

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self._request(
            "tools/call", {"name": tool, "arguments": arguments}
        )
        if not isinstance(result, dict):
            raise MCPError(f"MCP server {self.name!r} returned a bad tools/call result")
        return _content_result(self.name, tool, result)

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        url: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """POST one JSON-RPC request and return its reply.

        The stream is read incrementally, not buffered. The MCP streamable-HTTP
        spec lets a server keep the SSE stream open after the reply (to deliver
        server-initiated messages), so a plain ``post()`` — which waits for the
        body to end — timed out even though the matching frame had already
        arrived.
        """
        if self._client is None:
            raise MCPError(f"MCP server {self.name!r} is not started")
        request_id = self._next_id
        self._next_id += 1
        payload = {
            "jsonrpc": "2.0", "id": request_id, "method": method, "params": params,
        }
        target = url or self._validate_url()
        budget = timeout if timeout is not None else self.config.timeout_seconds
        try:
            return await asyncio.wait_for(
                self._post_and_read(target, payload, request_id, method),
                timeout=budget,
            )
        except asyncio.TimeoutError as exc:
            self.healthy = False
            raise MCPError(
                f"MCP server {self.name!r} timed out after {budget:.0f}s on {method}"
            ) from exc

    async def _post_and_read(
        self, target: str, payload: dict[str, Any], request_id: int, method: str
    ) -> Any:
        """Send the request and stop reading as soon as our reply arrives."""
        import httpx

        try:
            async with self._client.stream(
                "POST", target, json=payload, headers=self._headers()
            ) as response:
                self._check_status(response, method)
                self._capture_session(response)
                if "text/event-stream" in self._content_type(response):
                    return await self._result_from_stream(response, request_id)
                body = await response.aread()
        except MCPError:
            raise
        except Exception as exc:  # noqa: BLE001 - httpx error -> MCPError
            raise MCPError(f"MCP server {self.name!r}: {exc}") from exc
        try:
            message = httpx.Response(200, content=body).json()
        except ValueError as exc:
            raise MCPError(
                f"MCP server {self.name!r} returned a non-JSON reply for {method}"
            ) from exc
        return self._result_from_message(message, request_id)

    def _check_status(self, response: Any, method: str) -> None:
        if response.status_code in (301, 302, 303, 307, 308):
            raise MCPError(
                f"MCP server {self.name!r} answered {response.status_code} (redirect); "
                "redirects are not followed — point the url at the final endpoint"
            )
        if response.status_code >= 400:
            raise MCPError(
                f"MCP server {self.name!r} answered HTTP {response.status_code} "
                f"for {method}"
            )

    def _capture_session(self, response: Any) -> None:
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id

    @staticmethod
    def _content_type(response: Any) -> str:
        # Header values are case-insensitive: a server sending
        # ``Text/Event-Stream`` must not fall through to the JSON parser.
        return str(response.headers.get("Content-Type", "")).lower()

    def _result_from_message(self, message: Any, request_id: int) -> Any:
        """Accept only the reply whose id matches this request.

        A server may answer a batch or send a notification alongside the reply;
        accepting whichever dict arrives first meant an error for *another*
        request could fail this call, and an unrelated ``result`` could be
        returned as ours.
        """
        if not isinstance(message, dict):
            raise MCPError(f"MCP server {self.name!r} returned a bad JSON-RPC reply")
        reply_id = message.get("id")
        if reply_id is not None and reply_id != request_id:
            raise MCPError(
                f"MCP server {self.name!r} replied to request {reply_id}, "
                f"expected {request_id}"
            )
        if "error" in message:
            raise MCPError(f"MCP server {self.name!r}: {message['error']}")
        return message.get("result")

    async def _result_from_stream(self, response: Any, request_id: int) -> Any:
        """Read an SSE response until the frame for ``request_id`` arrives.

        Incremental on purpose: a server may keep the stream open after the
        reply, and waiting for the body to end would time out even though the
        answer is already here. Frames are assembled per SSE event (every
        ``data:`` line in a block, joined by newlines), and a notification or
        another request's reply is skipped rather than mistaken for the answer.
        """
        import json

        data_lines: list[str] = []

        async def handle_frame() -> tuple[bool, Any]:
            """Parse one assembled event. Returns (finished, result)."""
            if not data_lines:
                return False, None
            payload = "\n".join(data_lines)
            data_lines.clear()
            text_payload = payload.strip()
            if not text_payload or text_payload == "[DONE]":
                return False, None
            try:
                message = json.loads(text_payload)
            except ValueError:
                return False, None
            if not isinstance(message, dict):
                return False, None
            if message.get("id") != request_id:
                # A notification (no id) or another request's reply: keep going.
                return False, None
            return True, self._result_from_message(message, request_id)

        async for raw in response.aiter_lines():
            line = raw.rstrip("\r")
            if not line.strip():
                finished, result = await handle_frame()
                if finished:
                    return result
                continue
            if line.startswith(":"):
                continue  # SSE comment / keep-alive
            if line.startswith("data:"):
                chunk = line[len("data:"):]
                if chunk.startswith(" "):
                    chunk = chunk[1:]
                data_lines.append(chunk)
            # ``event:``, ``id:`` and ``retry:`` are framing, not payload.

        finished, result = await handle_frame()
        if finished:
            return result
        raise MCPError(
            f"MCP server {self.name!r} sent an SSE stream with no reply for "
            f"request {request_id}"
        )

    async def _notify(self, method: str, *, url: str | None = None) -> None:
        if self._client is None:
            raise MCPError(f"MCP server {self.name!r} is not started")
        target = url or self._validate_url()
        try:
            response = await self._client.post(
                target, json={"jsonrpc": "2.0", "method": method},
                headers=self._headers(), timeout=self.config.timeout_seconds,
            )
        except Exception as exc:  # noqa: BLE001
            raise MCPError(f"MCP server {self.name!r}: {exc}") from exc
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self._session_id = session_id


class MCPManager:
    """Owns the configured clients and the registry registrations."""

    def __init__(self, config: MCPConfig) -> None:
        self.config = config
        self._clients: dict[str, MCPClient] = {}
        self.descriptors: list[dict[str, Any]] = []
        self.problems: list[str] = []

    @property
    def clients(self) -> dict[str, MCPClient]:
        return dict(self._clients)

    async def reload(self) -> tuple[list[dict[str, Any]], list[str]]:
        """(Re)start every enabled server and return (tool descriptors, problems).

        One unreachable server is a problem line, not a crash: the rest of the
        roster still loads, mirroring the plugin-manifest contract.
        """
        await self.stop_all()
        descriptors: list[dict[str, Any]] = []
        problems: list[str] = []
        claimed_names: set[str] = set()
        for name, server in self.config.servers.items():
            if not server.enabled:
                continue
            client: Any
            if getattr(server, "transport", "stdio") == "http":
                client = MCPHttpClient(name, server)
            else:
                client = MCPClient(name, server)
            try:
                await client.start()
                tools = await client.list_tools()
            except MCPError as exc:
                problems.append(f"server {name!r}: {exc}")
                await client.stop()
                continue
            self._clients[name] = client
            for tool in tools:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
                    continue
                if server.allowed_tools and tool["name"] not in server.allowed_tools:
                    continue
                if tool["name"] in server.denied_tools:
                    continue
                registry_name = sanitize_tool_name(name, tool["name"])
                if registry_name in claimed_names:
                    # Sanitization can collide (a-b vs a_b, create.issue vs
                    # create/issue). replace=True would make the last handler
                    # silently win; instead the later descriptor is dropped
                    # with a problem naming both sides.
                    problems.append(
                        f"server {name!r}: tool {tool['name']!r} sanitizes to "
                        f"{registry_name!r}, which another server's tool "
                        "already claimed; the duplicate is dropped"
                    )
                    continue
                claimed_names.add(registry_name)
                descriptors.append(
                    {
                        "server": name,
                        "remote_name": tool["name"],
                        "description": str(tool.get("description") or ""),
                        "input_schema": tool.get("inputSchema")
                        or {"type": "object", "properties": {}},
                        "registry_name": registry_name,
                        "risk": server.risk,
                    }
                )
        self.descriptors = descriptors
        self.problems = problems
        return descriptors, problems

    async def stop_all(self) -> None:
        for client in self._clients.values():
            await client.stop()
        self._clients.clear()

    async def call(self, server: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        client = self._clients.get(server)
        if client is None:
            raise MCPError(f"MCP server {server!r} is not loaded")
        return await client.call_tool(tool, arguments)


def make_handler(manager: MCPManager, server: str, remote_name: str) -> Any:
    """An ordinary tool handler: same signature, same executor path."""

    async def handler(args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
        return await manager.call(server, remote_name, args)

    return handler


def register_mcp_tools(registry: Any, manager: MCPManager) -> list[str]:
    """Register descriptors (from ``reload``) as first-class tools.

    Returns the registry names registered. Replaces prior ``mcp_`` entries so
    a reload reflects config changes instead of stacking duplicates.
    """
    from .registry import ToolSpec

    # Drop stale mcp_ tools first: a reload must not leave removed servers'
    # tools callable.
    for existing in registry.list_specs():
        if existing.name.startswith("mcp_"):
            registry.unregister(existing.name)

    descriptors = manager.descriptors
    registered: list[str] = []
    for descriptor in descriptors:
        spec = ToolSpec(
            name=descriptor["registry_name"],
            description=descriptor["description"]
            or f"MCP tool {descriptor['remote_name']} from server {descriptor['server']}",
            category="mcp",
            risk=descriptor["risk"],
            input_schema=descriptor["input_schema"],
            supports_dry_run=False,
        )
        handler = make_handler(manager, descriptor["server"], descriptor["remote_name"])
        registry.register(spec, handler, replace=True)
        registered.append(spec.name)
    return registered


__all__ = [
    "INITIALIZE_TIMEOUT_SECONDS",
    "MCPClient",
    "MCPHttpClient",
    "MCPConfig",
    "MCPError",
    "MCPManager",
    "MCPServerConfig",
    "make_handler",
    "register_mcp_tools",
    "sanitize_tool_name",
]
