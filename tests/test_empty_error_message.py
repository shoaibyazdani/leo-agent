"""An empty exception message must not become an empty answer.

Live evidence (2026-12-07, conv_6b6936fe):

    assistant row 37844  content: "The model could not produce an answer for this
                                  turn. (code: model_error)"
                         error:   {"code": "model_error", "message": ""}
    model_usage  17325    input_tokens 282,822 · output 0 · 28s · error ""

The turn died on a provider stream that produced no output, and the exception's
own text was empty — `httpx.ReadError('')` and `RemoteProtocolError('')` do
exactly that when a connection dies between chunks. The operator saw the same
canned sentence whether the stream was dropped, timed out, or the provider
returned nothing usable.
"""

from __future__ import annotations

import httpx
import pytest

from leo.core.app import LeoApp, _exception_label
from leo.models.provider import ModelError


@pytest.mark.parametrize(
    "exc, expected",
    [
        (httpx.ReadError(""), "connection dropped mid-response"),
        (httpx.RemoteProtocolError(""), "connection dropped mid-response"),
        (httpx.WriteError(""), "connection dropped mid-response"),
        (httpx.ReadTimeout(""), "provider stopped responding"),
        (httpx.ConnectTimeout(""), "provider stopped responding"),
        (httpx.ConnectError(""), "could not reach the provider"),
    ],
)
def test_well_known_transport_failures_are_named(exc, expected) -> None:
    assert expected in _exception_label(exc)


def test_an_unknown_empty_exception_names_its_type() -> None:
    class _Weird(Exception):
        pass

    label = _exception_label(_Weird())
    assert "_Weird" in label
    assert "no message" in label


def test_a_cause_is_reported_when_the_outer_message_is_empty() -> None:
    outer = ModelError("")
    outer.__cause__ = ValueError("socket closed by peer")

    label = _exception_label(outer)
    assert "ValueError" in label
    assert "socket closed by peer" in label


def test_the_user_facing_message_is_never_just_the_canned_sentence() -> None:
    """The bug: an empty exception produced no cause at all in the reply."""
    code, content = LeoApp._model_error_content(httpx.ReadError(""))

    assert code == "ReadError"
    assert "could not produce an answer" in content
    assert "connection dropped mid-response" in content
    # The old behaviour was the canned sentence followed by the code and nothing
    # else; the cause must now sit between them.
    assert " - ReadError: the connection dropped" in content


def test_a_provider_message_still_wins_over_the_fallback() -> None:
    _code, content = LeoApp._model_error_content(ModelError("HTTP 500 from provider"))
    assert "HTTP 500 from provider" in content


def test_a_detail_attribute_still_wins() -> None:
    exc = ModelError("outer")
    exc.detail = "quota exceeded"  # type: ignore[attr-defined]

    _code, content = LeoApp._model_error_content(exc)
    assert "quota exceeded" in content


def test_the_usage_row_records_the_exception_type_when_text_is_empty() -> None:
    """model_usage rows carried error "": the row must say what failed."""
    from leo.models import router as router_module

    source = open(router_module.__file__, encoding="utf-8").read()
    # The recorded value must fall back to the type name, not an empty string.
    assert 'described or f"{type(error).__name__}: no message"' in source
