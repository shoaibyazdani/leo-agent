"""SSE parsing: the reply must be matched by id, across multi-line frames.

Regression from PR review: `_result_from_sse` accepted `id is None` as the reply
and treated each `data:` line as a whole message. A normal MCP stream can send a
notification (no id) first, and a JSON-RPC frame can span several `data:` lines;
either case made `start()` fail with "bad result" even though the real reply was
later in the same stream.
"""

from __future__ import annotations

import json

import httpx
import pytest

from leo.config import MCPServerConfig
from leo.tools.mcp_client import MCPError, MCPHttpClient


def _client() -> MCPHttpClient:
    return MCPHttpClient(
        "remote",
        MCPServerConfig(transport="http", url="https://mcp.example.test/rpc"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))),
    )


def test_a_notification_before_the_reply_is_skipped() -> None:
    """A notification has no id; it must not be mistaken for the answer."""
    body = (
        'data: {"jsonrpc":"2.0","method":"notifications/progress",'
        '"params":{"progress":1}}\n\n'
        'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n\n'
    )
    assert _client()._result_from_sse(body, 7) == {"ok": True}


def test_a_multiline_data_frame_is_assembled() -> None:
    """SSE payload is every data: line in the block, joined by newlines."""
    payload = {"jsonrpc": "2.0", "id": 3, "result": {"tools": ["a", "b"]}}
    pretty = json.dumps(payload, indent=2)
    body = "".join(f"data: {line}\n" for line in pretty.splitlines()) + "\n"

    assert _client()._result_from_sse(body, 3) == {"tools": ["a", "b"]}


def test_a_reply_for_another_request_is_skipped() -> None:
    body = (
        'data: {"jsonrpc":"2.0","id":1,"result":{"wrong":true}}\n\n'
        'data: {"jsonrpc":"2.0","id":2,"result":{"right":true}}\n\n'
    )
    assert _client()._result_from_sse(body, 2) == {"right": True}


def test_an_error_frame_for_the_request_still_raises() -> None:
    body = 'data: {"jsonrpc":"2.0","id":5,"error":{"code":-32601,"message":"nope"}}\n\n'
    with pytest.raises(MCPError, match="nope"):
        _client()._result_from_sse(body, 5)


def test_a_stream_without_the_matching_reply_raises() -> None:
    body = 'data: {"jsonrpc":"2.0","id":9,"result":{"other":true}}\n\n'
    with pytest.raises(MCPError, match="no reply"):
        _client()._result_from_sse(body, 42)


def test_sse_comments_and_event_lines_are_ignored() -> None:
    body = (
        ": keep-alive\n"
        "event: message\n"
        "id: evt-1\n"
        'data: {"jsonrpc":"2.0","id":11,"result":{"ok":1}}\n\n'
    )
    assert _client()._result_from_sse(body, 11) == {"ok": 1}
