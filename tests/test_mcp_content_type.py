"""Content-Type matching must be case-insensitive.

Header values are case-insensitive, but the original code compared the raw
string to ``text/event-stream`` — a server sending ``Text/Event-Stream`` fell
through to the JSON parser and failed with "non-JSON reply".
"""

from __future__ import annotations

from leo.tools.mcp_client import MCPHttpClient


def _content_type(value: str) -> str:
    class _Response:
        headers = {"Content-Type": value}

    return MCPHttpClient._content_type(_Response())


def test_a_lowercase_content_type_matches() -> None:
    assert "text/event-stream" in _content_type("text/event-stream")


def test_a_mixed_case_content_type_matches() -> None:
    assert "text/event-stream" in _content_type("Text/Event-Stream")


def test_an_upper_case_content_type_matches() -> None:
    assert "text/event-stream" in _content_type("TEXT/EVENT-STREAM; charset=utf-8")


def test_a_json_content_type_does_not_match() -> None:
    assert "text/event-stream" not in _content_type("application/json")
