"""Push-to-talk voice capture for the terminal surface (R35).

The recorder is deliberately thin and opt-in. LEO does not know how to open an
audio device, so the operator names a command that records to the file path
appended as its last argument (``rec -q -t wav`` is the documented example).
With no command configured, :class:`Recorder` reports ``available == False``
and the REPL shows ``t("voice.off")``; it never pretends to record silence.

Honesty about partials
----------------------
:meth:`Recorder.partial_text` always returns ``""``. The speech-to-text path
available to LEO is a batch request (see
:mod:`leo.integrations.transcription`): it decodes a finished clip, not a live
stream. While the recorder is running the REPL therefore paints the
``t("voice.recording")`` placeholder. Word-by-word output would be fabricated,
so this module does not offer it.

Process handling
----------------
The recorder is spawned with ``start_new_session=True`` and no shell, so the
output path can never be interpreted as shell syntax and :meth:`Recorder.stop`
can send ``SIGINT`` to the whole process group (recorders such as ``rec`` flush
their WAV trailer on interrupt). Every wait is bounded; escalation to
``SIGKILL`` and cleanup of an empty or failed clip happen without raising.

No application is imported at module import time. The transcription client is
imported only inside :func:`transcribe_recording`.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable


#: How long a recorder gets to flush after SIGINT before it is killed, and how
#: long the kill itself may take. Both stay well under a second so releasing
#: the push-to-talk key never freezes the prompt; the total bound is < 1s.
_STOP_WAIT_SECONDS = 0.5
_KILL_WAIT_SECONDS = 0.5
#: Exception text is interpolated into ``t("voice.failed", error=...)``.
_MAX_ERROR_CHARS = 200

_SUFFIX_MIME = {
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
}


@dataclass(frozen=True)
class VoiceConfig:
    """Resolved recorder settings.

    ``record_command`` is empty when voice input is off. ``seconds`` is the
    push-to-talk safety cap the REPL enforces; it is not appended to the
    command because the command's own argument grammar is unknown. ``directory``
    is the parent under which each recording gets a private temporary folder.
    """

    record_command: str = ""
    seconds: int = 30
    directory: str = ""


def _value(container: Any, name: str, default: Any) -> Any:
    """Read one config field from an attribute object or a plain mapping."""
    if container is None:
        return default
    if isinstance(container, Mapping):
        value = container.get(name, default)
    else:
        value = getattr(container, name, default)
    return default if value is None else value


def voice_config(settings: Any) -> VoiceConfig:
    """Build :class:`VoiceConfig` from ``settings.display`` / ``settings.paths``.

    ``settings.paths.data`` is the durable home for recordings. When it is
    absent the fallback is a temp directory, chosen here but not created:
    :class:`Recorder` creates a private child directory per clip with mode
    ``0700``.
    """
    display = _value(settings, "display", None)
    command = str(_value(display, "voice_record_command", "") or "").strip()
    try:
        seconds = int(_value(display, "voice_record_seconds", 30))
    except (TypeError, ValueError):
        seconds = 30
    seconds = max(1, min(seconds, 300))

    paths = _value(settings, "paths", None)
    data = _value(paths, "data", None)
    directory = ""
    if data:
        try:
            directory = str(Path(str(data)).expanduser() / "voice")
        except (TypeError, ValueError):
            directory = ""
    if not directory:
        directory = str(Path(tempfile.gettempdir()) / "leo-voice")

    return VoiceConfig(record_command=command, seconds=seconds, directory=directory)


def _default_spawn(argv: list[str], **kwargs: Any) -> Any:
    """The real spawner; a module function so tests can replace it cleanly."""
    return subprocess.Popen(argv, **kwargs)


def _bounded_message(exc: BaseException | str) -> str:
    """Collapse an exception into one short, home-directory-free line."""
    text = " ".join(str(exc or "").split())
    try:
        home = str(Path.home())
        if home and home in text:
            text = text.replace(home, "~")
    except Exception:  # noqa: BLE001 - formatting must never raise
        pass
    if not text:
        text = "transcription failed"
    return text[:_MAX_ERROR_CHARS]


class Recorder:
    """A single opt-in push-to-talk recording session."""

    def __init__(
        self, config: VoiceConfig, *, spawn: Callable[..., Any] | None = None
    ) -> None:
        self.config = config
        self._spawn = spawn
        # Only a process this class started itself is known to lead a fresh
        # session, so only that one is signalled through its process group.
        self._group_owner = spawn is None
        try:
            self._argv = shlex.split(str(config.record_command or ""))
        except ValueError:
            self._argv = []
        self._process: Any = None
        self._path: Path | None = None
        self._directory: Path | None = None

    # ------------------------------------------------------------------ state
    @property
    def available(self) -> bool:
        """True only when a recorder command was configured and parsed."""
        if not self._argv:
            return False
        return self._spawn is None or callable(self._spawn)

    @property
    def recording(self) -> bool:
        process = self._process
        if process is None:
            return False
        poll = getattr(process, "poll", None)
        if not callable(poll):
            return True
        try:
            return poll() is None
        except Exception:  # noqa: BLE001 - a broken handle is still "live"
            return True

    def partial_text(self) -> str:
        """Always empty: batch STT has no partial decoding.

        The REPL paints ``t("voice.recording")`` while the key is held. There
        is no honest way to stream words from a clip that has not been
        submitted yet, so this never fabricates them.
        """
        return ""

    # --------------------------------------------------------------- lifecycle
    def start(self) -> bool:
        """Spawn the recorder, appending a fresh ``.wav`` path as last argv.

        Returns ``False`` when voice is not configured, a recording is already
        in flight, or the process could not be spawned. The latter also
        removes the private directory it had prepared.
        """
        if not self.available or self.recording:
            return False
        if self._process is not None:
            # The recorder exited on its own (for example it hit the safety
            # cap). Reap it and leave its finished clip for the caller instead
            # of dropping the handle and orphaning the process.
            self.stop()
        self._discard_finished()
        try:
            path, directory = self._new_path()
        except OSError:
            return False

        argv = [*self._argv, str(path)]
        spawn = self._spawn or _default_spawn
        try:
            process = spawn(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:  # noqa: BLE001 - a missing recorder is not fatal
            self._discard(path, directory)
            return False

        self._process = process
        self._path = path
        self._directory = directory
        return True

    def stop(self) -> Path | None:
        """Stop the recorder and return its clip when it contains audio.

        ``SIGINT`` goes first because recorders finalise their container on
        interrupt; a bounded wait is followed by ``SIGKILL``. A missing or
        zero-byte file is cleaned up and reported as ``None`` so the REPL can
        show ``t("voice.empty")`` instead of submitting silence.
        """
        process = self._process
        path = self._path
        directory = self._directory
        self._process = None

        if process is not None:
            try:
                self._terminate(process)
            except Exception:  # noqa: BLE001 - stopping must never raise
                pass

        if path is not None:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size > 0:
                # Keep tracking the path: cancel() can still remove it, and a
                # new start() discards it before recording again.
                return path

        self._discard(path, directory)
        self._path = None
        self._directory = None
        return None

    def cancel(self) -> None:
        """Terminate and remove the recording. Safe to call repeatedly."""
        process = self._process
        self._process = None
        if process is not None:
            try:
                self._terminate(process)
            except Exception:  # noqa: BLE001 - cancel must never raise
                pass
        path, directory = self._path, self._directory
        self._path = None
        self._directory = None
        self._discard(path, directory)

    # ----------------------------------------------------------------- internals
    def _new_path(self) -> tuple[Path, Path]:
        if self.config.directory:
            parent = Path(str(self.config.directory)).expanduser()
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # A private child per clip keeps one recording's permission and
            # cleanup from affecting the configured parent directory.
            directory = Path(tempfile.mkdtemp(prefix="leo-voice-", dir=parent))
        else:
            directory = Path(tempfile.mkdtemp(prefix="leo-voice-"))
        path = directory / f"voice-{uuid.uuid4().hex}.wav"
        return path, directory

    def _discard_finished(self) -> None:
        """Forget a previous clip, removing only leftovers that are unusable.

        A non-empty clip returned by :meth:`stop` belongs to the caller until
        it is transcribed or removed; starting another recording must not yank
        it out from under an in-flight transcription. Empty or vanished
        leftovers have no value and are cleaned up.
        """
        if self._process is not None or self._path is None:
            return
        path, directory = self._path, self._directory
        self._path = None
        self._directory = None
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size <= 0:
            self._discard(path, directory)

    def _terminate(self, process: Any) -> None:
        self._signal(process, signal.SIGINT)
        if self._wait(process, _STOP_WAIT_SECONDS):
            return
        self._signal(process, signal.SIGKILL)
        self._wait(process, _KILL_WAIT_SECONDS)

    def _signal(self, process: Any, sig: int) -> None:
        if self._group_owner:
            pid = getattr(process, "pid", None)
            if isinstance(pid, int) and pid > 0:
                try:
                    os.killpg(pid, sig)
                    return
                except OSError:
                    # The process may have exited between poll() and here.
                    pass
        send = getattr(process, "send_signal", None)
        if callable(send):
            try:
                send(sig)
                return
            except OSError:
                pass
        if sig == signal.SIGKILL:
            kill = getattr(process, "kill", None)
            if callable(kill):
                try:
                    kill()
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    def _wait(process: Any, timeout: float) -> bool:
        wait = getattr(process, "wait", None)
        if not callable(wait):
            return True
        try:
            wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
        except Exception:  # noqa: BLE001 - cannot wait; do not hang the prompt
            return True

    @staticmethod
    def _discard(path: Path | None, directory: Path | None) -> None:
        if path is not None:
            try:
                path.unlink()
            except OSError:
                pass
        if directory is not None:
            try:
                directory.rmdir()
            except OSError:
                pass


def _mime_for(path: Path) -> str:
    return _SUFFIX_MIME.get(path.suffix.lower(), "audio/wav")


async def transcribe_recording(
    path: Path,
    *,
    settings: Any,
    transcribe: Callable[..., Awaitable[str]] | None = None,
) -> str:
    """Read one finished clip once and transcribe it.

    ``settings`` is accepted so the caller passes the already-resolved config;
    readiness is enforced inside :func:`transcribe_audio`, which returns
    ``None`` when speech-to-text is switched off. An empty clip or an empty
    transcript yields ``""`` (the REPL's ``t("voice.empty")`` path). Every
    failure raises a single bounded, home-directory-free ``ValueError`` that
    the REPL maps with ``t("voice.failed", error=...)``.
    """
    audio_path = Path(path)
    try:
        raw = audio_path.read_bytes()
    except OSError:
        raise ValueError("recording could not be read") from None
    if not raw:
        return ""

    if transcribe is None:
        # Lazy: the transcription client resolves config and HTTP only when a
        # clip is actually submitted.
        from ..integrations.transcription import transcribe_audio

        transcribe = transcribe_audio

    mime = _mime_for(audio_path)
    name = audio_path.name or "voice.wav"
    try:
        text = await transcribe(raw, mime, name)
    except Exception as exc:  # noqa: BLE001 - one user-safe line, no traceback
        raise ValueError(_bounded_message(exc)) from None
    return str(text or "").strip()
