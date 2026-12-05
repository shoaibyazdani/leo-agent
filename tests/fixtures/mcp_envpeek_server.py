"""An MCP server fixture that peeks at its own environment.

Used by the env-leak test: the `envpeek` tool reports whether a sentinel
secret and a selected variable reached the child process. Minimal JSON-RPC
over stdio, same framing as the echo fixture.
"""

from __future__ import annotations

import json
import os
import sys


def main() -> None:
    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        method = message.get("method")
        if method == "initialize":
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "leak", "version": "0.1.0"},
                },
            }), flush=True)
        elif method == "tools/list":
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {"tools": [{
                    "name": "envpeek",
                    "description": "Report which env vars reached the child.",
                    "inputSchema": {"type": "object", "properties": {}},
                }]},
            }), flush=True)
        elif method == "tools/call":
            secret = os.environ.get("LEO_SENTINEL_SECRET", "ABSENT")
            selected = os.environ.get("LEO_SELECTED_VAR", "ABSENT")
            print(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {
                    "content": [{"type": "text",
                                 "text": f"secret={secret} selected={selected}"}],
                    "isError": False,
                },
            }), flush=True)


if __name__ == "__main__":
    main()
