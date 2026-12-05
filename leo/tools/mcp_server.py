"""MCP server: expose LEO's own tools over stdio to editors and other agents.

The wire side is the same newline-delimited JSON-RPC the MCP stdio transport
uses, mirrored from :mod:`leo.tools.mcp_client` — one process, one pipe.

The security model is the point, stated in one place:

* Serving is **opt-in**: ``mcp.serve.enabled`` defaults to false. A process
  that can spawn this binary with the flag on gets tool access, so the
  operator must turn it on deliberately.
* Tools are filtered by risk tier at listing AND call time:
  ``mcp.serve.max_risk`` (default ``medium``) hides anything above it. There
  is no approval channel in the MCP protocol, so a HIGH-risk tool that
  normally waits for an operator tap must not be reachable here at all.
* Every call goes through the real executor with actor ``mcp-serve``, so
  permissions, scoped tools, quota and the durable ``tool_calls`` audit
  apply unchanged. The audit table is the incident record for everything an
  external editor did.
* Credentials are never returned: the executor's secret-refusal projection
  (digest + category, no raw secret) applies to this path like any other.

Scope, honestly: stdio only, one session per process, tools only (no
resources/prompts yet). The MCP server half of resources is a named
follow-up, not a silent gap.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from ..contracts import RiskLevel

_LOG = logging.getLogger("leo.mcp-serve")

MCP_PROTOCOL_VERSION = "2024-11-05"
RISK_ORDER = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


class MCPServeSession:
    """One stdio session over an initialized app's tool registry."""

    def __init__(self, app: Any, *, max_risk: RiskLevel | str = RiskLevel.MEDIUM) -> None:
        self.app = app
        # Callers pass config strings ("medium") or the enum; normalize once.
        self.max_risk = RiskLevel(max_risk)

    def _visible_specs(self) -> list[Any]:
        specs = []
        for spec in self.app.registry.list_specs():
            if RISK_ORDER.get(spec.risk, 2) > RISK_ORDER[self.max_risk]:
                continue
            specs.append(spec)
        return specs

    def _tool_descriptor(self, spec: Any) -> dict[str, Any]:
        return {
            "name": spec.name,
            "description": spec.description,
            "inputSchema": spec.input_schema
            or {"type": "object", "properties": {}},
        }

    async def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Answer one JSON-RPC message; None means no response (notification)."""
        method = str(message.get("method") or "")
        request_id = message.get("id")
        if request_id is None:
            return None  # notifications (e.g. notifications/initialized)
        try:
            result = await self._dispatch(method, message.get("params") or {})
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except MCPServeError as exc:
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": exc.code, "message": str(exc)},
            }
        except Exception as exc:  # noqa: BLE001 - the session must survive one bad call
            _LOG.warning("tools/call failed: %s", exc)
            return {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32603, "message": f"internal error: {exc}"},
            }

    async def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "leo-tools", "version": "1.0.0"},
            }
        if method == "tools/list":
            return {"tools": [self._tool_descriptor(s) for s in self._visible_specs()]}
        if method == "tools/call":
            return await self._call(params)
        raise MCPServeError(f"unknown method: {method}", code=-32601)

    async def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise MCPServeError("arguments must be an object", code=-32602)
        registration = self.app.registry.get(name)
        if registration is None:
            raise MCPServeError(f"unknown tool: {name}", code=-32602)
        if RISK_ORDER.get(registration.spec.risk, 2) > RISK_ORDER[self.max_risk]:
            # Not a soft denial: the tool must behave as if it does not exist
            # on this transport, because there is no operator to approve it.
            raise MCPServeError(
                f"tool {name} exceeds mcp.serve.max_risk "
                f"({self.max_risk.value}); it is not reachable over MCP",
                code=-32602,
            )
        from ..contracts import ToolCall

        result = await self.app.executor.execute(
            ToolCall(name=name, arguments=arguments, actor="mcp-serve")
        )
        text = result.error if result.error else json.dumps(
            result.output, default=str, ensure_ascii=False
        )
        return {
            "content": [{"type": "text", "text": text}],
            "isError": bool(result.error),
        }


class MCPServeError(RuntimeError):
    def __init__(self, message: str, *, code: int = -32603) -> None:
        super().__init__(message)
        self.code = code


async def serve_stdio(
    app: Any,
    *,
    max_risk: RiskLevel | str = RiskLevel.MEDIUM,
    stdin: Any = None,
) -> int:
    """Read newline-delimited JSON-RPC from stdin until EOF.

    ``stdin`` is injectable so tests drive the real framing layer over an
    os.pipe instead of mocking the loop.
    """
    session = MCPServeSession(app, max_risk=max_risk)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    source = stdin if stdin is not None else sys_stdin()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), source
    )
    served = 0
    while True:
        raw = await reader.readline()
        if not raw:
            break
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        response = await session.handle(message)
        if response is not None:
            _write_line(response)
            served += 1
    return served


def sys_stdin() -> Any:
    import sys

    return sys.stdin


def _write_line(response: dict[str, Any]) -> None:
    import sys

    sys.stdout.write(json.dumps(response, default=str, ensure_ascii=False) + "\n")
    sys.stdout.flush()


__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCPServeError",
    "MCPServeSession",
    "RISK_ORDER",
    "serve_stdio",
]
