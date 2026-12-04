"""web_search: real Brave HTTP call, privacy guard, strict normalization.

The provider is never mocked into the implementation under test: the transport
is patched at the httpx client boundary, so what these tests exercise is the
real request the tool builds and the real decoding of what a provider returns.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from leo.tools import ToolRegistry
from leo.tools import web_search_tools


class _Response:
    def __init__(self, payload: Any, status_code: int = 200, text: str = "") -> None:
        import json as _json

        self.status_code = status_code
        self.content = _json.dumps(payload).encode() if payload is not None else b""
        self.text = text or self.content.decode("utf-8", "replace")


class _Client:
    """Captures the request the tool builds and returns a canned response."""

    captured: dict[str, Any] = {}
    response: Any = None
    error: Exception | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    async def get(self, url: str, headers: dict[str, str] | None = None):
        _Client.captured = {"url": url, "headers": dict(headers or {})}
        if _Client.error is not None:
            raise _Client.error
        return _Client.response


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    _Client.captured = {}
    _Client.error = None
    monkeypatch.setattr(web_search_tools.httpx, "AsyncClient", _Client)
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "test-brave-key")
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)
    monkeypatch.delenv("LEO_WEB_SEARCH_PRIVATE_TERMS", raising=False)
    return _Client


def _payload(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"web": {"results": list(rows)}}


async def test_a_search_returns_normalized_bounded_results() -> None:
    _Client.response = _Response(_payload(
        {"title": "  DeepSeek V4.1 Flash  ", "url": "https://example.com/a",
         "description": "First   result\nwith newline"},
        {"title": "Second", "url": "https://example.com/b", "description": "b"},
    ))

    out = await web_search_tools.web_search({"query": "deepseek v4.1 flash", "count": 2}, {})

    assert out["provider"] == "brave"
    assert out["count"] == 2
    assert out["privacy_filtered"] == 0
    assert out["results"][0] == {
        "title": "DeepSeek V4.1 Flash",
        "url": "https://example.com/a",
        "snippet": "First result with newline",
    }
    assert out["fetched_at"].endswith("+00:00")
    # The real endpoint and the documented auth header, not an invented one.
    assert _Client.captured["url"].startswith(web_search_tools.BRAVE_ENDPOINT + "?")
    assert "q=deepseek+v4.1+flash" in _Client.captured["url"]
    assert _Client.captured["headers"]["X-Subscription-Token"] == "test-brave-key"


async def test_the_legacy_brave_api_key_name_is_accepted(monkeypatch) -> None:
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.setenv("BRAVE_API_KEY", "legacy-key")
    _Client.response = _Response(_payload(
        {"title": "ok", "url": "https://example.com/ok", "description": "x"},
    ))

    out = await web_search_tools.web_search({"query": "generic query"}, {})

    assert out["count"] == 1
    assert _Client.captured["headers"]["X-Subscription-Token"] == "legacy-key"


async def test_a_result_without_a_usable_url_is_dropped() -> None:
    _Client.response = _Response(_payload(
        {"title": "no url", "description": "x"},
        {"title": "bad scheme", "url": "ftp://example.com", "description": "y"},
        {"title": "good", "url": "https://example.com/ok", "description": "z"},
    ))

    out = await web_search_tools.web_search({"query": "q"}, {})

    assert out["count"] == 1
    assert out["results"][0]["url"] == "https://example.com/ok"


async def test_a_missing_key_fails_closed(monkeypatch) -> None:
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)
    monkeypatch.delenv("BRAVE_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="BRAVE_SEARCH_API_KEY"):
        await web_search_tools.web_search({"query": "q"}, {})


async def test_provider_error_text_is_reported_without_the_key() -> None:
    _Client.response = _Response(None, status_code=401, text="invalid subscription token")

    with pytest.raises(RuntimeError) as caught:
        await web_search_tools.web_search({"query": "q"}, {})

    message = str(caught.value)
    assert "401" in message
    assert "invalid subscription token" in message
    assert "test-brave-key" not in message


async def test_a_transport_error_is_named_not_swallowed() -> None:
    _Client.error = httpx.ConnectError("boom")

    with pytest.raises(RuntimeError, match="ConnectError"):
        await web_search_tools.web_search({"query": "q"}, {})


async def test_an_empty_query_is_rejected_before_any_request() -> None:
    with pytest.raises(ValueError, match="query"):
        await web_search_tools.web_search({"query": "   "}, {})
    assert _Client.captured == {}


async def test_an_email_in_the_query_is_refused_before_any_request() -> None:
    with pytest.raises(ValueError, match="email address"):
        await web_search_tools.web_search({"query": "reach me at person@example.com"}, {})
    assert _Client.captured == {}


async def test_a_phone_number_in_the_query_is_refused_before_any_request() -> None:
    with pytest.raises(ValueError, match="phone number"):
        await web_search_tools.web_search({"query": "call +92 300 1234567"}, {})
    assert _Client.captured == {}


async def test_a_configured_private_term_is_refused(monkeypatch) -> None:
    monkeypatch.setenv("LEO_WEB_SEARCH_PRIVATE_TERMS", "Project Bluebird, Acme Labs")

    with pytest.raises(ValueError, match="configured private term"):
        await web_search_tools.web_search({"query": "Project Bluebird profile"}, {})
    assert _Client.captured == {}


async def test_private_terms_from_settings_are_refused() -> None:
    ctx = {"settings": SimpleNamespace(
        web_search=SimpleNamespace(private_terms=["Secret Project"]),
    )}

    with pytest.raises(ValueError, match="configured private term"):
        await web_search_tools.web_search({"query": "Secret Project details"}, ctx)
    assert _Client.captured == {}


async def test_results_carrying_private_data_are_dropped(monkeypatch) -> None:
    monkeypatch.setenv("LEO_WEB_SEARCH_PRIVATE_TERMS", "Project Bluebird")
    _Client.response = _Response(_payload(
        {"title": "Project Bluebird profile", "url": "https://example.com/secret",
         "description": "private"},
        {"title": "Safe result", "url": "https://example.com/safe", "description": "public"},
    ))

    out = await web_search_tools.web_search({"query": "generic topic"}, {})

    assert out["count"] == 1
    assert out["privacy_filtered"] == 1
    assert out["results"][0]["url"] == "https://example.com/safe"


def test_register_is_idempotent_and_declares_network_risk() -> None:
    registry = ToolRegistry()
    assert web_search_tools.register(registry) == ["web_search"]
    assert web_search_tools.register(registry) == []
    spec = registry.get("web_search")
    assert spec is not None
    assert spec.category == "research"
    assert spec.risk.value == "medium"
    assert spec.permissions == ["network:read"]
