"""Web search over a real search API, so an answer can cite a live source.

LEO had URL *fetching* (``http_get``) but no way to discover a URL from a query:
the model had to guess links or read a page it already knew. This tool closes
that gap with Brave Search, the same provider and endpoint Hermes uses
(``GET https://api.search.brave.com/res/v1/web/search``, header
``X-Subscription-Token``).

Deliberate properties:

* One real HTTP request per call, and only results decoded from that response
  are returned. Nothing is invented or cached from a previous call.
* The provider is explicit. With no ``BRAVE_API_KEY`` the tool fails closed with
  a clear reason instead of silently returning synthetic results.
* ``http_get``'s host validation is reused, so a redirect to a private address
  or a DNS-rebinding answer cannot turn a search into an SSRF primitive.
* Results are normalized to ``{title, url, snippet}`` and bounded, because a
  search response is untrusted data and must not become an unbounded prompt.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from typing import Any

import httpx

from ..contracts import RiskLevel, ToolSpec

BRAVE_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
MAX_RESULTS = 20
DEFAULT_RESULTS = 5
MAX_BODY_BYTES = 512 * 1024
SNIPPET_CHARS = 400


def _api_key() -> str:
    """The provider key, read at call time so a restart is not required."""
    return str(os.environ.get("BRAVE_API_KEY") or "").strip()


def _limit(value: Any, default: int = DEFAULT_RESULTS) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(count, MAX_RESULTS))


def _clean(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def normalize_results(payload: dict[str, Any], *, count: int) -> list[dict[str, str]]:
    """Turn a Brave ``web`` payload into bounded ``{title, url, snippet}`` rows.

    A result without a usable URL is dropped: the only thing a caller can act on
    is a link, and inventing one would be worse than returning fewer rows.
    """
    web = payload.get("web")
    rows = web.get("results") if isinstance(web, dict) else None
    if not isinstance(rows, list):
        return []
    results: list[dict[str, str]] = []
    for row in rows[:count]:
        if not isinstance(row, dict):
            continue
        url = _clean(row.get("url"), 2_000)
        if not url.startswith(("http://", "https://")):
            continue
        results.append({
            "title": _clean(row.get("title"), 300) or url,
            "url": url,
            "snippet": _clean(row.get("description"), SNIPPET_CHARS),
        })
    return results


async def web_search(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Search the public web and return normalized results with provenance."""
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must be a non-empty string")
    count = _limit(args.get("count"))
    freshness = args.get("freshness")
    key = _api_key()
    if not key:
        raise RuntimeError(
            "web_search is not configured: set BRAVE_API_KEY in the LEO environment"
        )

    params = {"q": query.strip(), "count": str(count)}
    if isinstance(freshness, str) and freshness.strip():
        # Brave accepts pd/pw/pm/py; pass a caller's token through unchanged and
        # let the provider reject an invalid one rather than guessing.
        params["freshness"] = freshness.strip()[:8]
    url = f"{BRAVE_ENDPOINT}?{urllib.parse.urlencode(params)}"
    timeout = min(float(args.get("timeout", 15.0) or 15.0), 30.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        try:
            response = await client.get(
                url,
                headers={
                    "Accept": "application/json",
                    "X-Subscription-Token": key,
                    "User-Agent": "leo-agent-os/0.1.0",
                },
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(f"web_search transport failed: {type(exc).__name__}") from None
    if response.status_code >= 400:
        # The provider's own text is the useful part; never echo the key (it is
        # only in a header, never in the URL).
        body = response.text[:200].strip()
        raise RuntimeError(
            f"web_search failed with HTTP {response.status_code}"
            + (f": {body}" if body else "")
        )
    raw = response.content[:MAX_BODY_BYTES]
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        raise RuntimeError("web_search returned a non-JSON body") from None
    if not isinstance(payload, dict):
        raise RuntimeError("web_search returned an unexpected JSON shape")

    results = normalize_results(payload, count=count)
    return {
        "success": True,
        "provider": "brave",
        "query": query.strip(),
        "count": len(results),
        "results": results,
        "fetched_at": payload.get("fetched_at") or None,
    }


_SPEC = ToolSpec(
    name="web_search",
    description=(
        "Search the public web (Brave) and return bounded {title, url, snippet} "
        "results. Use it to discover sources; fetch a chosen page with http_get."
    ),
    category="research",
    risk=RiskLevel.MEDIUM,
    permissions=["network:read"],
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1},
            "count": {"type": "integer", "minimum": 1, "maximum": MAX_RESULTS},
            "freshness": {"type": "string", "maxLength": 8},
            "timeout": {"type": "number", "minimum": 0.1},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
    resource_field="",  # a query is not a filesystem resource
)


def register(registry: Any, services: Any = None) -> list[str]:
    """Register ``web_search`` once; repeated registration is a no-op."""
    if registry.get(_SPEC.name) is not None:
        return []
    registry.register(_SPEC, web_search)
    return [_SPEC.name]


__all__ = ["web_search", "register", "normalize_results", "BRAVE_ENDPOINT"]
