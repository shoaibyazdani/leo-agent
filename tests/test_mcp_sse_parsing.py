"""SSE parsing: the reply is matched by id while the stream is still open.

Regression from PR review, in two parts:

* the first version accepted ``id is None`` as the reply and treated each
  ``data:`` line as a whole message — a normal stream can send a notification
  first, and a JSON-RPC frame can span several ``data:`` lines;
* the second version parsed correctly but only *after* the whole body arrived,
  so a server that keeps the stream open (as the MCP spec allows) made every
  call time out even though the reply had already arrived.

These tests drive the real ``aiter_lines`` path with a stream that stays open,
and fail if the parser waits for the body to end.
"""

from __future__ import annotations

import json
from typing import AsyncIterator

import httpx
import pytest

from leo.config import MCPServerConfig
from leo.tools.mcp_client import MCPError, MCPHttpClient


class _StreamingResponse:
    """A response whose body never ends, like a kept-open SSE stream."""

    def __init__(self, lines: list[str], *, hang: bool = True) -> None:
        self.status_code = 200
        self.headers = {"Content-Type": "text/event-stream"}
        self._lines = lines
        self._hang = hang

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line
        if self._hang:
            # The server keeps the connection open to push more events. A parser
            # that waits for EOF hangs here and the test times out.
            import asyncio

            await asyncio.sleep(3600)


def _client() -> MCPHttpClient:
    return MCPHttpClient(
        "remote",
        MCPServerConfig(transport="http", url="https://mcp.example.test/rpc"),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))),
    )


async def test_a_reply_is_returned_while_the_stream_stays_open() -> None:
    stream = _StreamingResponse([
        'data: {"jsonrpc":"2.0","id":1,"result":{"ok":true}}',
        "",
    ])
    import asyncio

    result = await asyncio.wait_for(
        _client()._result_from_stream(stream, 1), timeout=2
    )
    assert result == {"ok": True}


async def test_a_notification_before_the_reply_is_skipped() -> None:
    stream = _StreamingResponse([
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{"p":1}}',
        "",
        'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}',
        "",
    ])
    import asyncio

    result = await asyncio.wait_for(
        _client()._result_from_stream(stream, 7), timeout=2
    )
    assert result == {"ok": True}


async def test_a_multiline_data_frame_is_assembled() -> None:
    pretty = json.dumps(
        {"jsonrpc": "2.0", "id": 3, "result": {"tools": ["a", "b"]}}, indent=2
    )
    lines = [f"data: {line}" for line in pretty.splitlines()] + [""]
    stream = _StreamingResponse(lines)
    import asyncio

    result = await asyncio.wait_for(
        _client()._result_from_stream(stream, 3), timeout=2
    )
    assert result == {"tools": ["a", "b"]}


async def test_a_reply_for_another_request_is_skipped() -> None:
    stream = _StreamingResponse([
        'data: {"jsonrpc":"2.0","id":1,"result":{"wrong":true}}',
        "",
        'data: {"jsonrpc":"2.0","id":2,"result":{"right":true}}',
        "",
    ])
    import asyncio

    result = await asyncio.wait_for(
        _client()._result_from_stream(stream, 2), timeout=2
    )
    assert result == {"right": True}


async def test_an_error_frame_for_the_request_still_raises() -> None:
    stream = _StreamingResponse([
        'data: {"jsonrpc":"2.0","id":5,"error":{"code":-32601,"message":"nope"}}',
        "",
    ])
    with pytest.raises(MCPError, match="nope"):
        await _client()._result_from_stream(stream, 5)


async def test_a_closed_stream_without_the_reply_raises() -> None:
    stream = _StreamingResponse(
        ['data: {"jsonrpc":"2.0","id":9,"result":{"other":true}}', ""], hang=False
    )
    with pytest.raises(MCPError, match="no reply"):
        await _client()._result_from_stream(stream, 42)


async def test_sse_comments_and_event_lines_are_ignored() -> None:
    stream = _StreamingResponse([
        ": keep-alive",
        "event: message",
        "id: evt-1",
        'data: {"jsonrpc":"2.0","id":11,"result":{"ok":1}}',
        "",
    ])
    import asyncio

    result = await asyncio.wait_for(
        _client()._result_from_stream(stream, 11), timeout=2
    )
    assert result == {"ok": 1}


# ---------------------------------------------------------------------------
# The JSON path must match by id too.
# ---------------------------------------------------------------------------
def test_the_json_path_rejects_another_requests_reply() -> None:
    with pytest.raises(MCPError, match="expected 2"):
        _client()._result_from_message({"id": 1, "result": {"x": 1}}, 2)


def test_the_json_path_accepts_the_matching_id() -> None:
    assert _client()._result_from_message({"id": 2, "result": {"x": 1}}, 2) == {"x": 1}
