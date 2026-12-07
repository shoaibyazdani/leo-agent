"""A URL must never carry a credential, and the refusal must name the reason.

`_validate_url` accepted `https://token@host/`, which httpx would send as Basic
auth — a secret living in leo.yaml, against the PR's own contract that header
values come from env vars by name.
"""

from __future__ import annotations

import httpx
import pytest

from leo.config import MCPServerConfig
from leo.tools.mcp_client import MCPError, MCPHttpClient


def _client(url: str) -> MCPHttpClient:
    return MCPHttpClient(
        "remote",
        MCPServerConfig(transport="http", url=url),
        client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(204))),
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://token@mcp.example.test/rpc",
        "https://user:password@mcp.example.test/rpc",
        "http://token@127.0.0.1:8080/rpc",
    ],
)
def test_a_url_with_userinfo_is_refused(url: str) -> None:
    with pytest.raises(MCPError, match="must not embed credentials"):
        _client(url)._validate_url()


def test_a_clean_url_still_passes() -> None:
    assert _client("https://mcp.example.test/rpc")._validate_url() == (
        "https://mcp.example.test/rpc"
    )


def test_the_loopback_exception_still_holds() -> None:
    assert _client("http://127.0.0.1:8080/rpc")._validate_url()


def test_plain_http_to_a_remote_host_is_still_refused() -> None:
    with pytest.raises(MCPError, match="plain http is refused"):
        _client("http://mcp.example.test/rpc")._validate_url()
