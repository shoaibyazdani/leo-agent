"""Readiness must not accept another provider's credential.

Regression from PR review: `_transport()` fell back to ANTHROPIC_AUTH_TOKEN
whenever the configured provider's own key env was unset. An enabled
openai-compatible provider with no key could therefore report ready:True and
then send the Anthropic token to the OpenAI endpoint.
"""

from __future__ import annotations

import pytest

from leo.config import ModelProviderConfig, Settings
from leo.integrations import transcription


@pytest.fixture
def provider(monkeypatch):
    def _install(kind: str, *, key_env: str | None = None, base_url: str = "https://gw.test/v1"):
        settings = Settings()
        settings.models.default = "test"
        kwargs = {"kind": kind, "model": "m", "base_url": base_url}
        if key_env:
            kwargs["api_key_env"] = key_env
        settings.models.providers = {"test": ModelProviderConfig(**kwargs)}
        monkeypatch.setattr(Settings, "load", classmethod(lambda cls, path=None: settings))
        monkeypatch.setattr(
            transcription, "_transport_settings", None, raising=False
        )
        return settings

    return _install


def test_an_openai_provider_does_not_borrow_the_anthropic_token(
    monkeypatch, provider
) -> None:
    provider("openai-compatible", key_env="LEO_OPENAI_KEY")
    monkeypatch.delenv("LEO_OPENAI_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "anthropic-secret")

    endpoint, token, _headers = transcription._transport()

    assert endpoint, "the endpoint should still resolve"
    assert token is None, "an openai-compatible provider must not use the Anthropic token"


def test_an_anthropic_provider_may_use_the_anthropic_token(
    monkeypatch, provider
) -> None:
    provider("anthropic-compatible", key_env="")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "anthropic-secret")

    _endpoint, token, headers = transcription._transport()

    assert token == "anthropic-secret"
    assert headers.get("Authorization") == "Bearer anthropic-secret"


def test_readiness_is_false_when_the_key_is_missing(monkeypatch, provider) -> None:
    """A missing provider key must not read as ready on another provider's key."""
    provider("openai-compatible", key_env="LEO_OPENAI_KEY")
    monkeypatch.delenv("LEO_OPENAI_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "anthropic-secret")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")

    status = transcription.stt_status()

    assert status["ready"] is False
