"""Contract tests for the TUI's mid-turn steering and push-to-talk modules.

Nothing here touches a microphone, a terminal, a model or a real subprocess:
the recorder is spawned through an injected callable and transcription through
an injected coroutine. The guarantees pinned are the ones a user feels — a
mid-turn command is never queued, a correction is bounded and durable, the
recorder appends its output path as the last argv element in a private folder,
and failures stay short and honest.
"""

from __future__ import annotations

import signal
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from leo.config import Settings
from leo.tui import voice as voice_module
from leo.tui.steer import (
    MIDTURN_COMMANDS,
    dispatch_inline,
    midturn_action,
    steer_turn,
)
from leo.tui.strings import t
from leo.tui.voice import (
    Recorder,
    VoiceConfig,
    transcribe_recording,
    voice_config,
)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _Events:
    def __init__(self, *, raises: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.raises = raises

    async def emit(self, event: str, **payload) -> None:
        self.calls.append((event, payload))
        if self.raises:
            raise RuntimeError("event sink down")


class _App:
    def __init__(self, *, events=None, commands=None) -> None:
        self.events = events
        if commands is not None:
            self.commands = commands


class _Capture:
    """An injectable ``enqueue_steer`` double."""

    def __init__(self, result: str = "steer_test", exc: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.result = result
        self.exc = exc

    async def __call__(self, conversation_id, content, *, metadata=None):
        self.calls.append((conversation_id, content, metadata))
        if self.exc is not None:
            raise self.exc
        return self.result


class _Commands:
    def __init__(self, result: object = "unsupported") -> None:
        self.calls: list[tuple[str, dict]] = []
        self.result = result

    async def dispatch(self, text: str, **kwargs):
        self.calls.append((text, kwargs))
        return self.result


class _FakeProcess:
    def __init__(self, pid: int = 4321, returncode=None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.signals: list[int] = []
        self.timeouts: list[float] = []

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.timeouts.append(timeout)
        return self.returncode if self.returncode is not None else 0

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)

    def kill(self) -> None:
        self.signals.append(signal.SIGKILL)


class _SlowProcess(_FakeProcess):
    """Times out once, then exits after the SIGKILL."""

    def __init__(self) -> None:
        super().__init__()
        self._waits = 0

    def wait(self, timeout=None):
        self.timeouts.append(timeout)
        self._waits += 1
        if self._waits == 1:
            raise subprocess.TimeoutExpired(["rec"], timeout)
        return 0


# --------------------------------------------------------------------------- #
# mid-turn parsing (R17)
# --------------------------------------------------------------------------- #
def test_midturn_action_parses_commands_and_quoted_arguments() -> None:
    assert midturn_action("/steer use metres, not feet") == (
        "steer", ["use", "metres,", "not", "feet"],
    )
    assert midturn_action('/steer "keep the whole sentence"') == (
        "steer", ["keep the whole sentence"],
    )
    assert midturn_action("/stop") == ("stop", [])
    assert midturn_action("/steer") == ("steer", [])
    assert midturn_action("  /bg run the tests  ") == ("bg", ["run", "the", "tests"])
    assert midturn_action("/btw@leobot why?") == ("btw", ["why?"])
    assert midturn_action("/approve abc once") == ("approve", ["abc", "once"])


def test_midturn_action_boundary_is_exact() -> None:
    assert MIDTURN_COMMANDS == frozenset(
        {"steer", "stop", "cancel", "approve", "deny", "bg", "btw"}
    )
    # Names are case-folded by the registry parser, not by this module.
    assert midturn_action("/STEER Fix it") == ("steer", ["Fix", "it"])
    for text in (
        "/background x",   # alias, not the canonical name
        "/side x",         # alias of /btw
        "/steering x",
        "/steers x",
        "/help",
        "/steer-x",
        "/steer \"open",   # malformed quoting
        "/",
        "",
        "plain prose",
    ):
        assert midturn_action(text) is None, text


# --------------------------------------------------------------------------- #
# durable corrections
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_steer_turn_rejects_an_empty_correction() -> None:
    capture = _Capture()
    result = await steer_turn(_App(), "conv-1", "   \n\t", enqueue=capture)
    assert result == {"ok": False, "steer_id": None, "error": t("steer.empty")}
    assert capture.calls == []


@pytest.mark.asyncio
async def test_steer_turn_enforces_the_character_limit() -> None:
    capture = _Capture()
    too_long = await steer_turn(_App(), "conv-1", "x" * 8001, enqueue=capture)
    assert too_long["ok"] is False and too_long["steer_id"] is None
    assert too_long["error"] and len(too_long["error"]) <= 200
    assert capture.calls == []

    at_limit = await steer_turn(_App(), "conv-1", "x" * 8000, enqueue=capture)
    assert at_limit == {"ok": True, "steer_id": "steer_test", "error": None}
    assert len(capture.calls[0][1]) == 8000


@pytest.mark.asyncio
async def test_steer_turn_records_durably_and_emits_an_event() -> None:
    events = _Events()
    capture = _Capture("steer_abc")
    result = await steer_turn(
        _App(events=events), "conv-1", "use metres", enqueue=capture
    )
    assert result == {"ok": True, "steer_id": "steer_abc", "error": None}
    assert capture.calls == [("conv-1", "use metres", {"source": "tui"})]
    assert events.calls == [
        (
            "chat.steer",
            {
                "steer_id": "steer_abc",
                "conversation_id": "conv-1",
                "source": "tui",
                "chars": 10,
            },
        )
    ]


@pytest.mark.asyncio
async def test_steer_turn_honours_source_and_survives_an_event_failure() -> None:
    events = _Events(raises=True)
    capture = _Capture("steer_abc")
    result = await steer_turn(
        _App(events=events), "conv-1", "fix it", source="api", enqueue=capture
    )
    assert result["ok"] is True
    assert capture.calls[0][2] == {"source": "api"}
    assert events.calls[0][1]["source"] == "api"


@pytest.mark.asyncio
async def test_steer_turn_bounds_errors_and_requires_a_conversation() -> None:
    failed = await steer_turn(
        _App(), "conv-1", "fix it",
        enqueue=_Capture(exc=RuntimeError("boom\n" + "x" * 500)),
    )
    assert failed["ok"] is False and failed["steer_id"] is None
    assert failed["error"] and len(failed["error"]) <= 200
    assert "\n" not in failed["error"]

    no_conversation = _Capture()
    missing = await steer_turn(_App(), "   ", "fix it", enqueue=no_conversation)
    assert missing["ok"] is False and missing["steer_id"] is None
    assert no_conversation.calls == []

    empty_id = await steer_turn(_App(), "conv-1", "fix it", enqueue=_Capture(result=""))
    assert empty_id["ok"] is False


@pytest.mark.asyncio
async def test_steer_turn_strips_the_correction() -> None:
    capture = _Capture()
    result = await steer_turn(
        _App(), "conv-1", "  focus on Lahore  ", enqueue=capture
    )
    assert result["ok"] is True
    assert capture.calls[0][1] == "focus on Lahore"


# --------------------------------------------------------------------------- #
# inline dispatch (R17: /bg and /btw never queue)
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_dispatch_inline_runs_bg_and_btw_with_cli_context() -> None:
    commands = _Commands()
    app = _App(commands=commands)
    assert await dispatch_inline(
        app, "/bg run the suite", conversation_id="conv-9"
    ) is True
    assert await dispatch_inline(
        app, "/btw why is it slow?", conversation_id="conv-9"
    ) is True
    text, kwargs = commands.calls[0]
    assert text == "/bg run the suite"
    assert kwargs["app"] is app
    assert kwargs["principal"] == "local"
    assert kwargs["surface"] == "cli"
    assert kwargs["channel"] == "cli"
    assert kwargs["conversation_id"] == "conv-9"
    assert commands.calls[1][0] == "/btw why is it slow?"


@pytest.mark.asyncio
async def test_dispatch_inline_never_handles_steer_or_ordinary_input() -> None:
    commands = _Commands()
    app = _App(commands=commands)
    assert await dispatch_inline(app, "/steer fix it", conversation_id="c") is False
    assert await dispatch_inline(app, "/help", conversation_id="c") is False
    assert await dispatch_inline(app, "plain prose", conversation_id="c") is False
    assert commands.calls == []
    # No registry wired: the command cannot run inline.
    assert await dispatch_inline(_App(), "/bg x", conversation_id="c") is False


@pytest.mark.asyncio
async def test_real_catalog_reports_bg_and_btw_unavailable_but_they_run_inline() -> None:
    from leo.commands import create_registry

    registry = create_registry()
    for name in ("bg", "btw"):
        spec = registry.get(name)
        assert spec is not None and spec.available is False
        assert spec.unavailable_reason

    app = SimpleNamespace(commands=registry)
    assert await dispatch_inline(
        app, "/bg prepare the report", conversation_id="conv-1"
    ) is True
    assert await dispatch_inline(
        app, "/btw what changed?", conversation_id="conv-1"
    ) is True


# --------------------------------------------------------------------------- #
# recorder configuration (R35)
# --------------------------------------------------------------------------- #
def test_voice_config_reads_display_paths_and_falls_back_to_temp(tmp_path) -> None:
    settings = Settings()
    settings.display.voice_record_command = "rec -q -t wav"
    settings.display.voice_record_seconds = 45
    settings.paths.data = tmp_path / "data"
    assert voice_config(settings) == VoiceConfig(
        "rec -q -t wav", 45, str((tmp_path / "data") / "voice")
    )

    expanded = Settings()
    expanded.display.voice_record_command = "rec"
    expanded.paths.data = Path("~/leo-data")
    assert voice_config(expanded).directory == str(
        Path("~/leo-data").expanduser() / "voice"
    )

    fallback = voice_config(SimpleNamespace())
    assert fallback.record_command == ""
    assert fallback.seconds == 30
    assert "leo-voice" in fallback.directory


def test_recorder_without_a_command_is_unavailable_and_never_pretends() -> None:
    calls: list = []

    def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProcess()

    recorder = Recorder(VoiceConfig(), spawn=spawn)
    assert recorder.available is False
    assert recorder.recording is False
    assert recorder.start() is False
    assert recorder.stop() is None
    assert recorder.cancel() is None
    assert recorder.partial_text() == ""
    assert calls == []

    broken_quoting = Recorder(
        VoiceConfig(record_command='"unterminated'), spawn=spawn
    )
    assert broken_quoting.available is False


# --------------------------------------------------------------------------- #
# recorder lifecycle
# --------------------------------------------------------------------------- #
def test_recorder_start_appends_a_private_wav_path_last(tmp_path) -> None:
    calls: list[tuple[list[str], dict]] = []
    process = _FakeProcess()

    def spawn(argv, **kwargs):
        calls.append((argv, kwargs))
        return process

    base = tmp_path / "voice"
    recorder = Recorder(
        VoiceConfig("rec -q -t wav", 30, str(base)), spawn=spawn
    )
    assert recorder.available is True
    assert recorder.start() is True
    assert recorder.recording is True

    argv, kwargs = calls[0]
    path = Path(argv[-1])
    assert path.suffix == ".wav"
    assert path.parent.parent == base
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert kwargs["start_new_session"] is True
    assert "shell" not in kwargs
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert recorder.partial_text() == ""


def test_recorder_start_refuses_a_second_recording(tmp_path) -> None:
    calls: list = []

    def spawn(*args, **kwargs):
        calls.append(args)
        return _FakeProcess()

    recorder = Recorder(VoiceConfig("rec", directory=str(tmp_path)), spawn=spawn)
    assert recorder.start() is True
    assert recorder.start() is False
    assert len(calls) == 1


def test_recorder_start_cleans_up_when_spawn_fails(tmp_path) -> None:
    base = tmp_path / "voice"

    def spawn(*args, **kwargs):
        raise FileNotFoundError("rec")

    recorder = Recorder(VoiceConfig("rec", directory=str(base)), spawn=spawn)
    assert recorder.start() is False
    assert recorder.recording is False
    assert list(base.glob("leo-voice-*")) == []


def test_recorder_stop_returns_the_nonempty_clip_after_sigint(tmp_path) -> None:
    process = _FakeProcess()
    holder: dict = {}

    def spawn(argv, **kwargs):
        holder["argv"] = argv
        return process

    recorder = Recorder(VoiceConfig("rec", directory=str(tmp_path)), spawn=spawn)
    assert recorder.start() is True
    path = Path(holder["argv"][-1])
    path.write_bytes(b"RIFF-data")

    result = recorder.stop()
    assert result == path and result.exists() and result.stat().st_size > 0
    assert process.signals[0] == signal.SIGINT
    assert process.timeouts and all(0 < timeout <= 0.5 for timeout in process.timeouts)
    assert recorder.recording is False

    # The stopped clip stays tracked so cancel() can still clean it up.
    recorder.cancel()
    assert not path.exists()


def test_recorder_stop_discards_empty_or_missing_clips(tmp_path) -> None:
    base = tmp_path / "voice"

    for create_empty in (True, False):
        process = _FakeProcess()
        holder: dict = {}

        def spawn(argv, **kwargs):
            holder["argv"] = argv
            return process

        recorder = Recorder(VoiceConfig("rec", directory=str(base)), spawn=spawn)
        assert recorder.start() is True
        path = Path(holder["argv"][-1])
        if create_empty:
            path.write_bytes(b"")
        assert recorder.stop() is None
        assert not path.exists()
        assert not path.parent.exists()


def test_recorder_stop_escalates_to_sigkill_on_timeout(tmp_path) -> None:
    process = _SlowProcess()
    holder: dict = {}

    def spawn(argv, **kwargs):
        holder["argv"] = argv
        return process

    recorder = Recorder(VoiceConfig("rec", directory=str(tmp_path)), spawn=spawn)
    assert recorder.start() is True
    Path(holder["argv"][-1]).write_bytes(b"data")

    result = recorder.stop()
    assert result is not None
    assert process.signals == [signal.SIGINT, signal.SIGKILL]
    assert len(process.timeouts) == 2
    assert all(0 < timeout <= 0.5 for timeout in process.timeouts)


def test_recorder_cancel_terminates_and_unlinks_idempotently(tmp_path) -> None:
    process = _FakeProcess()
    holder: dict = {}

    def spawn(argv, **kwargs):
        holder["argv"] = argv
        return process

    recorder = Recorder(VoiceConfig("rec", directory=str(tmp_path)), spawn=spawn)
    assert recorder.start() is True
    path = Path(holder["argv"][-1])
    path.write_bytes(b"data")

    recorder.cancel()
    assert process.signals[0] == signal.SIGINT
    assert not path.exists()
    assert not path.parent.exists()
    recorder.cancel()
    recorder.cancel()  # idempotent, never raises


def test_recorder_signals_the_process_group_for_its_own_spawn(
    tmp_path, monkeypatch
) -> None:
    process = _FakeProcess(pid=4242)
    spawned: list[tuple[list[str], dict]] = []

    def fake_default_spawn(argv, **kwargs):
        spawned.append((argv, kwargs))
        return process

    killpg: list[tuple[int, int]] = []
    monkeypatch.setattr(voice_module, "_default_spawn", fake_default_spawn)
    monkeypatch.setattr(
        voice_module.os, "killpg", lambda pid, sig: killpg.append((pid, sig))
    )

    recorder = Recorder(VoiceConfig("rec", directory=str(tmp_path)))
    assert recorder.start() is True
    assert spawned[0][1]["start_new_session"] is True
    assert recorder.stop() is None  # no file was produced

    assert killpg and killpg[0] == (4242, signal.SIGINT)
    assert process.signals == [], "the group signal path must be used, not send_signal"


# --------------------------------------------------------------------------- #
# transcription
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_transcribe_recording_reads_once_and_selects_mime(tmp_path) -> None:
    path = tmp_path / "voice.wav"
    path.write_bytes(b"RIFF-data")
    calls: list[tuple[bytes, str, str]] = []

    async def fake(raw, mime, name):
        calls.append((raw, mime, name))
        return "  hello world  "

    assert await transcribe_recording(
        path, settings=Settings(), transcribe=fake
    ) == "hello world"
    assert calls == [(b"RIFF-data", "audio/wav", "voice.wav")]

    flac = tmp_path / "clip.flac"
    flac.write_bytes(b"fLaC")
    await transcribe_recording(flac, settings=Settings(), transcribe=fake)
    assert calls[1] == (b"fLaC", "audio/flac", "clip.flac")


@pytest.mark.asyncio
async def test_transcribe_recording_treats_empty_speech_as_empty(tmp_path) -> None:
    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    calls: list = []

    async def should_not_run(*args):
        calls.append(args)
        return "nope"

    assert await transcribe_recording(
        empty, settings=Settings(), transcribe=should_not_run
    ) == ""
    assert calls == []

    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"audio")

    async def none(*args):
        return None

    async def blank(*args):
        return "   "

    assert await transcribe_recording(clip, settings=Settings(), transcribe=none) == ""
    assert await transcribe_recording(clip, settings=Settings(), transcribe=blank) == ""


@pytest.mark.asyncio
async def test_transcribe_recording_raises_bounded_user_safe_errors(tmp_path) -> None:
    with pytest.raises(ValueError) as missing:
        await transcribe_recording(
            tmp_path / "missing.wav", settings=Settings()
        )
    assert "recording could not be read" in str(missing.value)
    assert len(str(missing.value)) <= 200

    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"audio")

    async def boom(*args):
        raise RuntimeError("x" * 500 + "\n" + str(Path.home()))

    with pytest.raises(ValueError) as failed:
        await transcribe_recording(clip, settings=Settings(), transcribe=boom)
    message = str(failed.value)
    assert len(message) <= 200
    assert "\n" not in message
    assert str(Path.home()) not in message


@pytest.mark.asyncio
async def test_transcribe_recording_defaults_to_the_transcription_client(
    tmp_path, monkeypatch
) -> None:
    import leo.integrations.transcription as transcription

    calls: list[tuple[bytes, str, str]] = []

    async def fake(raw, mime, name="voice.ogg", **kwargs):
        calls.append((raw, mime, name))
        return "transcribed"

    monkeypatch.setattr(transcription, "transcribe_audio", fake)
    clip = tmp_path / "clip.wav"
    clip.write_bytes(b"audio")

    assert await transcribe_recording(clip, settings=Settings()) == "transcribed"
    assert calls == [(b"audio", "audio/wav", "clip.wav")]
