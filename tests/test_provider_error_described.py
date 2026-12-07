"""The provider layer must never wrap an exception into an empty message.

This is the actual origin of "⚠️ the model did not return an answer": httpx
raises transport failures with an empty ``str()``, and both catch sites did

    ModelError(self._redact(str(exc)))

which produces ``ModelError('')`` — an exception with no message at all. The
router recorded ``error: ""`` and the operator got the canned sentence.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from leo.models.provider import ModelError, OpenAIProvider


def _provider() -> OpenAIProvider:
    """A provider with no client, only the redaction/description surface."""
    provider = OpenAIProvider.__new__(OpenAIProvider)
    provider.name = "deepseek-v4.1-flash"
    provider._token = ""
    provider.config = SimpleNamespace(extra_header_env={})
    return provider


@pytest.mark.parametrize(
    "exc, expected",
    [
        (httpx.ReadError(""), "connection dropped mid-response"),
        (httpx.RemoteProtocolError(""), "connection dropped mid-response"),
        (httpx.ReadTimeout(""), "provider stopped responding"),
        (httpx.ConnectError(""), "could not reach the provider"),
    ],
)
def test_an_empty_httpx_error_still_names_what_happened(exc, expected) -> None:
    described = _provider()._describe_transport_error(exc)

    assert described, "the wrap must never be empty"
    assert expected in described
    assert "deepseek-v4.1-flash" in described


def test_a_normally_messaged_error_is_kept() -> None:
    described = _provider()._describe_transport_error(
        httpx.ConnectError("Name or service not known")
    )
    assert described == "Name or service not known"


def test_no_wrap_site_can_produce_an_empty_model_error() -> None:
    """Guard the exact line that caused the bug."""
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "leo/models/provider.py"
    text = source.read_text(encoding="utf-8")
    assert "ModelError(self._redact(str(exc)))" not in text
    assert text.count("self._describe_transport_error(exc)") >= 2


def test_the_wrapped_error_is_a_model_error_with_text() -> None:
    described = _provider()._describe_transport_error(httpx.ReadError(""))
    error = ModelError(described)

    assert isinstance(error, ModelError)
    assert str(error).strip()
