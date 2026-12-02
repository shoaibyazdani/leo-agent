"""The provider's own error text must reach the user, not just the log."""

from __future__ import annotations

from leo.core.app import LeoApp
from leo.models.provider import ModelHTTPError


def test_status_codes_get_their_own_code() -> None:
    cases = {
        400: "model_bad_request",
        401: "model_unauthorized",
        402: "model_payment_required",
        403: "model_unauthorized",
        404: "model_not_found",
        413: "model_context_too_large",
        429: "model_rate_limited",
        503: "model_upstream_error",
    }
    for status, expected in cases.items():
        assert ModelHTTPError(status, "boom").code == expected


def test_detail_is_shown_and_prefixed_http_noise_is_dropped() -> None:
    exc = ModelHTTPError(
        402,
        "provider HTTP 402 for https://opencode.ai/zen/go/v1/chat/completions: "
        "Insufficient balance for this workspace",
    )
    code, content = LeoApp._model_error_content(exc)
    assert code == "model_payment_required"
    assert "Insufficient balance for this workspace" in content
    assert "https://opencode.ai" not in content
    assert "code: model_payment_required" in content


def test_long_detail_is_capped_and_whitespace_collapsed() -> None:
    exc = ModelHTTPError(400, "bad\n\n  model\tname   " + "x" * 500)
    _, content = LeoApp._model_error_content(exc)
    assert "\n" not in content
    assert len(content) < 400


def test_missing_detail_still_gives_a_stable_sentence() -> None:
    exc = ModelHTTPError(400, "")
    _, content = LeoApp._model_error_content(exc)
    assert "could not produce an answer" in content
    assert content.endswith("(code: model_bad_request)")
