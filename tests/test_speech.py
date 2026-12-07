"""Offline, deterministic tests for the outbound speech (TTS) pipeline.

No network and no audio hardware: the fake provider is the default, playback is
either stubbed or absent, and the only real-``say`` test is skipped unless the
host is macOS with the command installed.
"""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from leo import db
from leo.commands import create_registry
from leo.commands.registry import CommandStatus
from leo.config import Settings
from leo.contracts import RiskLevel, ToolCall
from leo.events import EventBus
from leo.integrations import speech
from leo.integrations.speech import (
    CommandTTSProvider,
    FakeTTSProvider,
    MacOSSayProvider,
    SpeechService,
    SpeechState,
    build_provider,
    truncate_text,
)
from leo.security.permissions import PermissionManagerImpl
from leo.tools import speech_tools
from leo.tools.executor import ToolExecutorImpl
from leo.tools.registry import ToolRegistry


def _console() -> Console:
    return Console(file=io.StringIO(), force_terminal=False, width=120)


@pytest.fixture
def settings(tmp_path):
    value = Settings()
    value.paths.exports = tmp_path / "exports"
    value.paths.workspaces = tmp_path / "workspaces"
    value.security.allowed_roots = [tmp_path]
    value.speech.enabled = True
    value.speech.provider = "fake"
    value.speech.max_chars = 200
    return value


@pytest.fixture
def tool_env(settings):
    events = EventBus()
    permissions = PermissionManagerImpl(settings, events)
    registry = ToolRegistry()
    assert speech_tools.register(registry) == ["text_to_speech"]
    executor = ToolExecutorImpl(registry, permissions, events, settings)
    return SimpleNamespace(
        settings=settings,
        registry=registry,
        permissions=permissions,
        executor=executor,
    )


# ---------------------------------------------------------------------------
# configuration and providers


def test_speech_is_disabled_by_default():
    default = Settings()
    assert default.speech.enabled is False
    service = SpeechService(default)
    assert service.provider() is None
    assert service.available() is False
    result = service.synthesize("hello")
    assert result.ok is False
    assert result.error == "disabled"
    assert result.audio == b""


def test_config_gates_provider_selection(settings):
    service = SpeechService(settings)
    assert isinstance(service.provider(), FakeTTSProvider)
    assert service.available() is True

    settings.speech.provider = "command"
    settings.speech.command = []
    assert build_provider(settings.speech) is None

    settings.speech.command = ["piper", "--output_file", "{output}"]
    provider = build_provider(settings.speech)
    assert isinstance(provider, CommandTTSProvider)
    assert provider.uses_output is True

    settings.speech.enabled = False
    assert build_provider(settings.speech) is None


def test_macos_say_requires_darwin(settings, monkeypatch):
    settings.speech.provider = "macos_say"
    monkeypatch.setattr(speech.sys, "platform", "linux")
    assert build_provider(settings.speech) is None


def test_env_override_is_strict(monkeypatch):
    monkeypatch.setenv("LEO_SPEECH_ENABLED", "true")
    assert Settings.load().speech.enabled is True
    monkeypatch.setenv("LEO_SPEECH_PROVIDER", "not-a-provider")
    with pytest.raises(ValueError, match="LEO_SPEECH_PROVIDER"):
        Settings.load()


# ---------------------------------------------------------------------------
# truncation and fail-soft behaviour


def test_truncate_text_bounds_and_reports():
    assert truncate_text("  hello  ", 20) == ("hello", False)
    text, cut = truncate_text("one two three four", 10)
    assert cut is True
    assert text == "one two"
    assert len(text) <= 10
    assert truncate_text("abcdef", 0) == ("", True)


def test_max_chars_is_enforced_before_synthesis(settings, monkeypatch):
    provider = FakeTTSProvider()
    monkeypatch.setattr(speech, "build_provider", lambda config: provider)
    settings.speech.max_chars = 5
    result = SpeechService(settings).synthesize("abcdefgh")
    assert result.ok is True
    assert result.truncated is True
    assert result.text == "abcde"
    assert provider.calls == ["abcde"]


def test_provider_failure_is_fail_soft(settings, monkeypatch, caplog):
    class Broken:
        name = "broken"
        output_suffix = ".wav"

        def synthesize(self, text: str) -> bytes:
            raise RuntimeError("boom")

    monkeypatch.setattr(speech, "build_provider", lambda config: Broken())
    with caplog.at_level("WARNING", logger="leo.integrations.speech"):
        result = SpeechService(settings).synthesize("hello")
    assert result.ok is False
    assert result.error == "provider_failed"
    assert result.audio == b""
    assert "speech synthesis failed via broken: RuntimeError" in caplog.text


def test_missing_player_is_harmless(settings, monkeypatch):
    monkeypatch.setattr(speech, "_player", lambda: None)
    result = SpeechService(settings).speak("hello")
    assert result.ok is True
    assert result.played is False
    assert result.error == "playback_unavailable"


async def test_spoken_reply_requires_session_opt_in(settings, monkeypatch):
    played: list[int] = []

    def fake_play(data: bytes, *, suffix: str = ".wav") -> bool:
        played.append(len(data))
        return True

    monkeypatch.setattr(speech, "play_audio", fake_play)
    service = SpeechService(settings)
    off = await service.speak_if_enabled("hello", conversation_id="conv-speech")
    assert off.ok is False
    assert off.error == "not_enabled"
    assert played == []

    await service.state.set("conv-speech", True)
    on = await service.speak_if_enabled("hello", conversation_id="conv-speech")
    assert on.ok is True
    assert on.played is True
    assert played and played[0] == len(on.audio)


# ---------------------------------------------------------------------------
# secrets and logging


def test_no_secret_value_reaches_results_or_logs(settings, caplog):
    secret = "sk-live-SENTINEL-1234567890"
    settings.speech.provider = "command"
    settings.speech.command = ["/nonexistent/tts-binary", "--token", secret]
    with caplog.at_level("WARNING", logger="leo.integrations.speech"):
        result = SpeechService(settings).synthesize("hello")
    assert result.ok is False
    assert secret not in caplog.text
    assert secret not in json.dumps(result.summary())
    assert secret not in repr(result)


# ---------------------------------------------------------------------------
# tool registration, permission and audit path


def test_tool_registration_contract(tool_env):
    specs = {spec.name: spec for spec in tool_env.registry.list_specs()}
    spec = specs["text_to_speech"]
    assert spec.category == "media"
    assert spec.risk is RiskLevel.LOW
    assert spec.permissions == ["file:write"]
    assert spec.resource_field == "path"
    assert spec.input_schema["additionalProperties"] is False
    assert tool_env.registry.validate("text_to_speech", {})
    assert speech_tools.register(tool_env.registry) == []  # idempotent


async def test_tool_writes_audio_through_the_executor(tool_env, tmp_path):
    target = tmp_path / "out.wav"
    result = await tool_env.executor.execute(
        ToolCall(name="text_to_speech", arguments={"text": "hello", "path": str(target)})
    )
    assert result.success, result.error
    assert result.decision == "allowed"
    assert target.read_bytes().startswith(b"FAKE-TTS:")
    assert result.output["provider"] == "fake"
    rows = await db.fetchall(
        "SELECT decision FROM audit_log WHERE action='tool:text_to_speech'"
    )
    assert rows and rows[0]["decision"] == "allowed"


async def test_tool_defaults_to_the_exports_directory(tool_env):
    result = await tool_env.executor.execute(
        ToolCall(name="text_to_speech", arguments={"text": "hello"})
    )
    assert result.success, result.error
    path = Path(result.output["path"])
    assert path.parent == tool_env.settings.resolve(tool_env.settings.paths.exports)
    assert path.is_file()
    assert result.output["played"] is False


async def test_tool_permission_denial_blocks_the_write(tool_env, tmp_path):
    tool_env.settings.security.grants = []
    target = tmp_path / "denied.wav"
    result = await tool_env.executor.execute(
        ToolCall(name="text_to_speech", arguments={"text": "hello", "path": str(target)})
    )
    assert result.success is False
    assert result.decision == "permission_denied"
    assert "file:write" in result.error
    assert not target.exists()


async def test_tool_path_escape_is_denied(tool_env, tmp_path):
    outside = tmp_path.parent / "outside.wav"
    result = await tool_env.executor.execute(
        ToolCall(name="text_to_speech", arguments={"text": "hello", "path": str(outside)})
    )
    assert result.success is False
    assert result.decision == "denied"
    assert "outside allowed roots" in result.error.lower()
    assert not outside.exists()


# ---------------------------------------------------------------------------
# /voice command


async def test_voice_command_toggles_session_and_audits(settings):
    app = SimpleNamespace(
        settings=settings,
        permissions=PermissionManagerImpl(settings, EventBus()),
    )
    registry = create_registry()

    async def dispatch(text: str, conversation_id: str | None = "conv-voice"):
        return await registry.dispatch(
            text, app=app, principal="local", surface="cli", channel="cli",
            conversation_id=conversation_id,
        )

    status = await dispatch("/voice status")
    assert status.status is CommandStatus.OK
    assert status.data["spoken"] is False
    assert status.data["provider"] == "fake"
    assert status.data["available"] is True

    turned_on = await dispatch("/voice tts")
    assert turned_on.status is CommandStatus.OK
    assert turned_on.data["spoken"] is True
    assert await SpeechState().get("conv-voice") is True
    rows = await db.fetchall("SELECT action FROM audit_log WHERE action='slash.voice.tts'")
    assert rows

    turned_off = await dispatch("/voice off")
    assert turned_off.data["spoken"] is False
    assert await SpeechState().get("conv-voice") is False

    no_session = await dispatch("/voice tts", conversation_id=None)
    assert no_session.status is CommandStatus.UNSUPPORTED


# ---------------------------------------------------------------------------
# TUI hook


async def test_tui_voice_command_forwards_to_backend(settings):
    from leo.interfaces.tui import ChatTUI

    app = SimpleNamespace(
        settings=settings,
        permissions=PermissionManagerImpl(settings, EventBus()),
        commands=create_registry(),
    )
    console = _console()
    tui = ChatTUI(app, console=console, conversation_id="conv-tui-voice")
    assert await tui.run_command("voice", ["status"]) is True
    assert "spoken replies" in console.file.getvalue()


async def test_tui_schedules_spoken_reply_when_enabled(settings, monkeypatch):
    from leo.interfaces.tui import ChatTUI

    calls: list[tuple[str, str | None]] = []

    async def fake_speak(self, text, *, conversation_id=None):
        calls.append((text, conversation_id))
        return speech.SpeechResult(ok=True)

    monkeypatch.setattr(SpeechService, "speak_if_enabled", fake_speak)
    tui = ChatTUI(SimpleNamespace(settings=settings), console=_console())
    tui.conversation_id = "conv-tui-speech"
    tui._speak_in_background("hello there")
    await asyncio.gather(*tui._speech_tasks)
    assert calls == [("hello there", "conv-tui-speech")]


def test_tui_does_not_speak_when_disabled(settings):
    from leo.interfaces.tui import ChatTUI

    settings.speech.enabled = False
    tui = ChatTUI(SimpleNamespace(settings=settings), console=_console())
    tui._speak_in_background("hello")
    assert tui._speech_tasks == set()


# ---------------------------------------------------------------------------
# the real macOS command, only where it exists


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("say") is None,
    reason="macOS say is not available",
)
def test_macos_say_renders_aiff_offline():
    audio = MacOSSayProvider().synthesize("LEO speech test")
    assert audio.startswith(b"FORM")
    # say emits AIFF or its compressed AIFC variant depending on the voice.
    assert b"AIFF" in audio[:12] or b"AIFC" in audio[:12]
