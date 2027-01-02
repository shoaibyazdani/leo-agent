"""Resolve catalog and inference URLs using the same configured API root."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

_VERSION_SEGMENT = re.compile(
    r"v[0-9]+(?:\.[0-9]+)*(?:(?:alpha|beta|rc)[0-9]*)?", re.IGNORECASE
)
# These OpenAI Chat Completions presets use a bare (unversioned) service
# root. Limit the exception to their exact HTTPS origins, not arbitrary custom
# hosts or explicit paths. GitHub Models is its legacy configured endpoint.
_UNVERSIONED_CHAT_HOSTS = {"api.perplexity.ai", "models.inference.ai.azure.com"}


def provider_endpoint(base_url: str, path: str, kind: str) -> str:
    """Append a conventional /v1 operation to the configured API root.

    Explicit version path components (including /v1beta/openai or /v3/openai)
    already identify the API root; append only the operation. Retain /v1 for
    legacy host-root and custom gateway configs that omit a version. Parse the
    path separately so query parameters cannot masquerade as path segments.
    """
    base = base_url.strip()
    parts = urlsplit(base)
    # Inspect the same normalized path that HTTPX will send (for example,
    # /v1/../gateway becomes /gateway). Keep the raw encoded path spelling;
    # decode individual components only to recognize an explicit version.
    # In particular, an escaped slash must not create another path segment.
    try:
        wire_path = httpx.URL(base).raw_path.partition(b"?")[0].decode("ascii")
    except httpx.InvalidURL:
        # Leave unrelated malformed URL handling to the existing caller.
        wire_path = parts.path
    root = wire_path.rstrip("/")
    versioned = any(
        _VERSION_SEGMENT.fullmatch(unquote(segment)) for segment in root.split("/")
    )
    unversioned_chat = (
        kind == "openai-compatible"
        and not root
        and parts.scheme == "https"
        and parts.hostname in _UNVERSIONED_CHAT_HOSTS
        and parts.port in (None, 443)
    )
    suffix = path.removeprefix("/v1") if versioned or unversioned_chat else path
    return urlunsplit((parts.scheme, parts.netloc, root + suffix, parts.query, parts.fragment))
