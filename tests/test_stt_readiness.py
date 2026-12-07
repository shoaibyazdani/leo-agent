"""Voice-note readiness: the diagnosis, not just a shrug.

The old fallback said only "transcription is disabled", so a closed switch and
an unusable provider produced the same sentence, and neither told the operator
what to change. These tests pin the four states and the exact advice each
produces — the four replies an operator actually receives.
"""

from __future__ import annotations

import pytest

from leo.integrations.transcription import (
    stt_status,
    voice_transcription_enabled,
    voice_unavailable_note,
)


@pytest.fixture(autouse=True)
def clean_stt_env(monkeypatch):
    for name in ("LEO_STT_ENABLED", "LEO_STT_MODEL", "LEO_STT_AUDIO_BLOCK"):
        monkeypatch.delenv(name, raising=False)
    yield


def _provider(monkeypatch, *, kind: str, base_url: str, key_env: str = "LEO_TEST_KEY",
              key: str = "test-key"):
    """Point Settings.load at one configured provider without touching a file."""
    from leo.config import ModelProviderConfig, Settings

    settings = Settings()
    settings.models.default = "test"
    settings.models.providers = {
        "test": ModelProviderConfig(kind=kind, model="m", base_url=base_url,
                                    api_key_env=key_env),
    }
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls, path=None: settings))
    monkeypatch.setattr(Settings, "current", settings, raising=False)
    if key:
        monkeypatch.setenv(key_env, key)
    else:
        monkeypatch.delenv(key_env, raising=False)
    return settings


# -- the four states -----------------------------------------------------------


def _doctor_settings():
    """The settings object the current test configured via Settings.load()."""
    from leo.config import Settings

    return Settings.load()


def test_disabled_names_the_exact_switch(monkeypatch) -> None:
    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1")
    assert voice_transcription_enabled() is False
    status = stt_status()
    assert status["ready"] is False
    assert "LEO_STT_ENABLED=true" in status["reason"]
    note = voice_unavailable_note()
    assert "LEO_STT_ENABLED=true" in note, "the reply must name the switch to flip"
    assert "Send text instead" in note


def test_enabled_with_an_openai_provider_is_ready(monkeypatch) -> None:
    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    status = stt_status()
    assert status["ready"] is True
    assert status["endpoint"] == "https://gw.test/v1"
    assert status["reason"] == ""
    # A ready setup never produces the "not available" note; a failure here is
    # a transient HTTP/download problem and the note says so.
    assert "transcription failed" in voice_unavailable_note()


def test_anthropic_surface_is_mapped_to_its_openai_root(monkeypatch) -> None:
    _provider(
        monkeypatch, kind="anthropic-compatible",
        base_url="https://opencode.ai/inference/go/anthropic",
    )
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    status = stt_status()
    assert status["endpoint"] == "https://opencode.ai/inference/go"
    assert status["ready"] is True


def test_enabled_with_an_unmappable_provider_says_why(monkeypatch) -> None:
    _provider(monkeypatch, kind="custom-weird", base_url="https://gw.test/api")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    status = stt_status()
    assert status["ready"] is False
    assert "no OpenAI-compatible surface" in status["reason"]
    assert "kind=custom-weird" in status["reason"]
    assert "no OpenAI-compatible surface" in voice_unavailable_note()


def test_enabled_without_a_credential_says_so(monkeypatch) -> None:
    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1",
              key=None)
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    status = stt_status()
    assert status["ready"] is False
    assert "no credential" in status["reason"]


def test_model_and_block_mode_are_reported(monkeypatch) -> None:
    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    monkeypatch.setenv("LEO_STT_MODEL", "gemini-4-argon")
    monkeypatch.setenv("LEO_STT_AUDIO_BLOCK", "image_url")
    status = stt_status()
    assert status["model"] == "gemini-4-argon"
    assert status["audio_block"] == "image_url"


# -- the doctor row ------------------------------------------------------------

def test_doctor_reports_a_closed_switch_as_deliberate(monkeypatch) -> None:
    from leo.doctor import _stt_check

    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1")
    ok, detail = _stt_check(_doctor_settings()).run()
    assert ok is True, "a disabled switch is a choice, not a defect"
    assert "disabled (deliberate)" in detail
    assert "enabled=False" in detail


def test_doctor_fails_a_broken_enabled_setup(monkeypatch) -> None:
    from leo.doctor import _stt_check

    _provider(monkeypatch, kind="custom-weird", base_url="https://gw.test/api")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    ok, detail = _stt_check(_doctor_settings()).run()
    assert ok is False
    assert "no OpenAI-compatible surface" in detail


def test_doctor_passes_a_ready_setup(monkeypatch) -> None:
    from leo.doctor import _stt_check

    _provider(monkeypatch, kind="openai-compatible", base_url="https://gw.test/v1")
    monkeypatch.setenv("LEO_STT_ENABLED", "true")
    ok, detail = _stt_check(_doctor_settings()).run()
    assert ok is True
    # The doctor must not claim more than it checked: the configuration is
    # complete, but whether the selected model accepts audio was not verified.
    assert "audio route not verified" in detail
    assert "will be transcribed" not in detail
