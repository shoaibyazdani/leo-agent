"""A minimal real MCP server over stdio for tests.

Speaks newline-delimited JSON-RPC like the MCP stdio transport: initialize
handshake, tools/list, tools/call. Deliberately small — it exists so the
client is tested against a real child process, not a mock of itself.
"""

from __future__ import annotations

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo the text back with a marker.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "number"},
                "b": {"type": "number"},
            },
            "required": ["a", "b"],
        },
    },
]


def handle(name: str, args: dict) -> dict:
    if name == "echo":
        return {"content": [{"type": "text", "text": f"echo:{args.get('text', '')}"}]}
    if name == "add":
        return {"content": [{"type": "text", "text": str(args["a"] + args["b"])}]}
    return {"content": [{"type": "text", "text": "unknown"}], "isError": True}


def main() -> None:
    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        if message.get("method") == "initialize":
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fixture", "version": "0.1.0"},
                },
            }), flush=True)
        elif message.get("method") == "tools/list":
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"], "result": {"tools": TOOLS}
            }), flush=True)
        elif message.get("method") == "tools/call":
            params = message.get("params", {})
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": handle(params.get("name", ""), params.get("arguments", {})),
            }), flush=True)
        elif "id" in message:
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "error": {"code": -32601, "message": "unknown method"},
            }), flush=True)


if __name__ == "__main__":
    main()
