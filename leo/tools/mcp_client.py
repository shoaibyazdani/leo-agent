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
        text_parts: list[str] = []
        for block in result.get("content", []) or []:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
        return {
            "server": self.name,
            "tool": tool,
            "text": "\n".join(text_parts),
            "is_error": bool(result.get("isError", False)),
        }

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
    "MCPConfig",
    "MCPError",
    "MCPManager",
    "MCPServerConfig",
    "make_handler",
    "register_mcp_tools",
    "sanitize_tool_name",
]
