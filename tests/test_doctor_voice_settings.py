"""The doctor's voice row must describe the config the operator asked about.

`leo doctor --config /elsewhere/leo.yaml` loaded that file for seven checks, but
`_stt_check()` called `stt_status()` with no settings, which re-loaded
`LEO_CONFIG`/`./leo.yaml`. A setup that was broken under the given config could
PASS the voice row.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo.config import Settings
from leo.doctor import _stt_check
from leo.integrations import transcription


def _settings(kind: str, model: str = "stt-test-model") -> Settings:
    settings = Settings()
    settings.models.default = model
    settings.models.providers = {
        model: SimpleNamespace(kind=kind, base_url="https://example.test", model=model)
    }
    return settings


def test_the_voice_row_reports_the_passed_settings(monkeypatch) -> None:
    """The row must name the config it was given, not whatever Settings.load() finds."""
    monkeypatch.setattr(
        transcription, "voice_transcription_enabled", lambda: True
    )
    monkeypatch.setattr(
        transcription, "_transport", lambda: ("https://example.test", "tok", {})
    )

    check = _stt_check(_settings("openai-compatible"))
    ok, detail = check.run()

    assert "stt-test-model" in detail, detail
    assert "openai-compatible" in detail


def test_stt_status_uses_the_given_settings_without_reloading(monkeypatch) -> None:
    """Settings.load() must not be consulted when settings are supplied."""

    def _boom(*_a, **_k):
        raise AssertionError("Settings.load() must not be called")

    monkeypatch.setattr(Settings, "load", classmethod(lambda cls, *a, **k: _boom()))
    monkeypatch.setattr(transcription, "voice_transcription_enabled", lambda: True)
    monkeypatch.setattr(
        transcription, "_transport", lambda: ("https://example.test", "tok", {})
    )

    status = transcription.stt_status(_settings("openai-compatible", "pinned-model"))

    assert status["provider"] == "pinned-model"
    assert status["kind"] == "openai-compatible"


def test_stt_status_still_works_without_settings(monkeypatch) -> None:
    """The default argument keeps existing callers working."""
    monkeypatch.setattr(transcription, "voice_transcription_enabled", lambda: False)

    status = transcription.stt_status()

    assert status["enabled"] is False
