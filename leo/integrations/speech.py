"""Text-to-speech for spoken replies and the ``text_to_speech`` tool.

LEO already turns inbound channel voice notes into text
(:mod:`leo.integrations.transcription`); this is the outbound half. Assistant
replies are text by default, so a deployment that wants to hear them needs a
small, local synthesizer. Three providers cover the useful cases without a new
required dependency:

* ``macos_say`` - the stock macOS ``say`` command, rendered to AIFF through an
  argv subprocess (no shell, no network, no extra package);
* ``command`` - an operator-supplied CLI such as piper or edge-tts, described
  as an argv list. ``{output}`` is replaced with a temporary output path and
  the text is written to stdin, so spoken text never appears in the process
  list and no shell ever parses it;
* ``fake`` - deterministic bytes for tests.

Speech is **off by default** (``speech.enabled``): nothing spawns an audio
process or writes audio unless the operator opts in, and ``/voice tts`` only
sets a per-conversation preference on top of that. ``max_chars`` bounds the
text before synthesis. Every failure is fail-soft: the helper logs the
provider name and the exception *type* and returns an unsuccessful result, so a
missing audio device or a broken command can never fail a chat turn or a
gateway reply.

Secrets stay environment-variable names. The command provider is argv only and
this module never reads or logs an environment value.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from ..config import SpeechConfig

_LOG = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 2_000
PLAY_TIMEOUT_SECONDS = 120.0
_SESSION_PREFIX = "speech:session:"


class TTSProvider(Protocol):
    """The whole provider surface: a name, a format and text -> audio bytes."""

    name: str
    output_suffix: str

    def synthesize(self, text: str) -> bytes:
        """Return encoded audio for ``text``; raise on failure."""


@dataclass(frozen=True)
class SpeechResult:
    """One synthesis/playback attempt, without ever carrying a credential."""

    ok: bool
    provider: str = ""
    text: str = ""
    truncated: bool = False
    audio: bytes = b""
    suffix: str = ""
    played: bool = False
    error: str = ""

    def summary(self) -> dict[str, Any]:
        """A CLI/model-safe projection: text and audio bytes stay out."""
        return {
            "ok": self.ok,
            "provider": self.provider,
            "chars": len(self.text),
            "truncated": self.truncated,
            "bytes": len(self.audio),
            "suffix": self.suffix,
            "played": self.played,
            "error": self.error,
        }


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Trim whitespace and cut to ``max_chars`` without splitting a word.

    The cut is reported so callers can say the reply was shortened instead of
    silently speaking a different sentence than the one shown.
    """
    value = str(text or "").strip()
    limit = int(max_chars)
    if limit <= 0:
        return "", bool(value)
    if len(value) <= limit:
        return value, False
    cut = value[:limit]
    space = cut.rfind(" ")
    # Only prefer a word boundary when it keeps most of the budget; one very
    # long token is still better cut than dropped entirely.
    if space >= limit // 2:
        cut = cut[:space]
    return cut.rstrip(), True


# ---------------------------------------------------------------------------
# providers


class MacOSSayProvider:
    """The stock macOS ``say`` command, rendered to an AIFF file."""

    name = "macos_say"
    output_suffix = ".aiff"

    def __init__(self, voice: str = "", *, timeout: float = 30.0) -> None:
        self.voice = str(voice or "").strip()
        self.timeout = float(timeout)

    def _argv(self, output: Path, text: str) -> list[str]:
        argv = ["say"]
        if self.voice:
            argv.extend(["-v", self.voice])
        argv.extend(["-o", str(output)])
        # ``--`` ends option parsing: spoken text starting with "-v" is text.
        argv.extend(["--", text])
        return argv

    def synthesize(self, text: str) -> bytes:
        if sys.platform != "darwin" or shutil.which("say") is None:
            raise RuntimeError("macOS say is not available")
        with tempfile.TemporaryDirectory(prefix="leo-tts-") as tmp:
            output = Path(tmp) / f"speech{self.output_suffix}"
            completed = subprocess.run(
                self._argv(output, text),
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
            if completed.returncode != 0:
                raise RuntimeError(f"say exited with {completed.returncode}")
            return output.read_bytes()


class CommandTTSProvider:
    """An operator-supplied TTS CLI, run as argv with text on stdin.

    ``{output}`` in any argv element is replaced with a temporary output path.
    Without it the command is expected to write audio to stdout. The text is
    never an argument, so it cannot be read from the process list, and no shell
    is involved, so nothing in the text or the configured argv is interpreted.
    """

    name = "command"

    def __init__(
        self,
        argv: list[str],
        *,
        output_suffix: str = ".wav",
        timeout: float = 30.0,
    ) -> None:
        parts = [str(part) for part in (argv or []) if str(part)]
        if not parts:
            raise ValueError("command provider needs an argv list")
        suffix = str(output_suffix or "")
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix):
            raise ValueError("output_suffix must look like '.wav'")
        self.argv = parts
        self.uses_output = any("{output}" in part for part in parts)
        self.output_suffix = suffix
        self.timeout = float(timeout)

    def synthesize(self, text: str) -> bytes:
        with tempfile.TemporaryDirectory(prefix="leo-tts-") as tmp:
            output = Path(tmp) / f"speech{self.output_suffix}"
            argv = [part.replace("{output}", str(output)) for part in self.argv]
            completed = subprocess.run(
                argv,
                input=text.encode("utf-8"),
                capture_output=True,
                timeout=self.timeout,
                check=False,
            )
            if completed.returncode != 0:
                raise RuntimeError(f"tts command exited with {completed.returncode}")
            if self.uses_output:
                if not output.is_file():
                    raise RuntimeError("tts command wrote no output file")
                return output.read_bytes()
            return completed.stdout


class FakeTTSProvider:
    """Deterministic bytes plus a record of what was spoken; for tests only."""

    name = "fake"
    output_suffix = ".wav"

    def __init__(self, audio: bytes | None = None) -> None:
        self.audio = audio if audio is not None else b"FAKE-TTS"
        self.calls: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        return self.audio + b":" + text.encode("utf-8")


def build_provider(config: SpeechConfig | None) -> TTSProvider | None:
    """Construct the configured provider, or ``None`` when speech is off/unusable.

    A missing platform command is not an error: the caller reports that speech
    is unavailable and the turn continues.
    """
    if config is None or not bool(getattr(config, "enabled", False)):
        return None
    kind = str(getattr(config, "provider", "") or "").strip().lower()
    timeout = float(getattr(config, "timeout_seconds", 30.0) or 30.0)
    if kind == "fake":
        return FakeTTSProvider()
    if kind == "macos_say":
        if sys.platform != "darwin" or shutil.which("say") is None:
            return None
        return MacOSSayProvider(str(getattr(config, "voice", "") or ""), timeout=timeout)
    if kind == "command":
        command = getattr(config, "command", None) or []
        if isinstance(command, str):
            command = [command]
        command = [str(part) for part in command]
        if not command:
            return None
        try:
            return CommandTTSProvider(
                command,
                output_suffix=str(getattr(config, "output_suffix", ".wav") or ".wav"),
                timeout=timeout,
            )
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# playback


def _player() -> list[str] | None:
    """A local audio player for this platform, or ``None`` (never required)."""
    if sys.platform == "darwin":
        executable = shutil.which("afplay")
        return [executable] if executable else None
    if sys.platform.startswith("linux"):
        for name, extra in (
            ("paplay", []),
            ("aplay", []),
            ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"]),
        ):
            executable = shutil.which(name)
            if executable:
                return [executable, *extra]
    return None


def play_audio(data: bytes, *, suffix: str = ".wav") -> bool:
    """Play audio bytes through a local player; ``False`` when none is available.

    Best effort by design: a headless server or a missing audio device returns
    ``False`` instead of raising, so playback can never fail a turn.
    """
    if not data:
        return False
    player = _player()
    if player is None:
        return False
    fd, raw_path = tempfile.mkstemp(prefix="leo-tts-", suffix=suffix or ".wav")
    path = Path(raw_path)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        completed = subprocess.run(
            [*player, str(path)],
            capture_output=True,
            timeout=PLAY_TIMEOUT_SECONDS,
            check=False,
        )
        return completed.returncode == 0
    except Exception:  # noqa: BLE001 - a missing device is not an error
        return False
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


# ---------------------------------------------------------------------------
# per-conversation preference


class SpeechState:
    """Spoken-reply preference per conversation in the shared ``kv`` table.

    A missing key means "not chosen" (the config default applies); ``False`` is
    an explicit choice, so /voice off survives a restart.
    """

    @staticmethod
    def _key(conversation_id: str) -> str:
        return f"{_SESSION_PREFIX}{conversation_id}"

    async def get(self, conversation_id: str | None) -> bool | None:
        if not conversation_id:
            return None
        from .. import db

        row = await db.fetchone(
            "SELECT value FROM kv WHERE key=?", (self._key(conversation_id),)
        )
        if not row:
            return None
        try:
            value = json.loads(row["value"])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, bool) else None

    async def set(self, conversation_id: str, spoken: bool) -> bool:
        from .. import db
        from ..contracts import utcnow

        value = bool(spoken)
        await db.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (self._key(conversation_id), json.dumps(value), utcnow()),
        )
        return value

    async def clear(self, conversation_id: str) -> None:
        from .. import db

        await db.execute("DELETE FROM kv WHERE key=?", (self._key(conversation_id),))

    async def resolve(
        self, conversation_id: str | None, *, default: bool = False
    ) -> dict[str, Any]:
        stored = await self.get(conversation_id)
        return {
            "spoken": bool(default) if stored is None else stored,
            "source": "default" if stored is None else "session",
            "session": stored,
        }


# ---------------------------------------------------------------------------
# settings-bound facade


class SpeechService:
    """One entry point for /voice, the TUI hook and the ``text_to_speech`` tool."""

    def __init__(self, settings: Any, state: SpeechState | None = None) -> None:
        self.settings = settings
        self.state = state or SpeechState()

    @property
    def config(self) -> SpeechConfig | None:
        return getattr(self.settings, "speech", None)

    def provider(self) -> TTSProvider | None:
        return build_provider(self.config)

    def available(self) -> bool:
        return self.provider() is not None

    def provider_name(self) -> str:
        provider = self.provider()
        return str(getattr(provider, "name", "") or "")

    def synthesize(self, text: str, *, max_chars: int | None = None) -> SpeechResult:
        """Render text to audio. Never raises; failures are in the result."""
        config = self.config
        if config is None or not bool(getattr(config, "enabled", False)):
            return SpeechResult(ok=False, error="disabled")
        provider = build_provider(config)
        if provider is None:
            return SpeechResult(ok=False, error="provider_unavailable")
        limit = int(
            max_chars
            if max_chars is not None
            else getattr(config, "max_chars", DEFAULT_MAX_CHARS)
        )
        spoken, truncated = truncate_text(text, limit)
        if not spoken:
            return SpeechResult(
                ok=False, provider=provider.name, truncated=truncated, error="empty_text"
            )
        try:
            audio = provider.synthesize(spoken)
        except Exception as exc:  # noqa: BLE001 - audio must never fail a turn
            # Only the provider name and exception type: argv, text and any
            # environment value stay out of the log.
            _LOG.warning(
                "speech synthesis failed via %s: %s", provider.name, type(exc).__name__
            )
            return SpeechResult(
                ok=False,
                provider=provider.name,
                text=spoken,
                truncated=truncated,
                error="provider_failed",
            )
        if not audio:
            _LOG.warning("speech synthesis returned no audio via %s", provider.name)
            return SpeechResult(
                ok=False,
                provider=provider.name,
                text=spoken,
                truncated=truncated,
                error="empty_audio",
            )
        return SpeechResult(
            ok=True,
            provider=provider.name,
            text=spoken,
            truncated=truncated,
            audio=audio,
            suffix=str(getattr(provider, "output_suffix", "") or ""),
        )

    def speak(self, text: str, *, max_chars: int | None = None) -> SpeechResult:
        """Synthesize and play; playback failure is reported, not raised."""
        result = self.synthesize(text, max_chars=max_chars)
        if not result.ok:
            return result
        played = play_audio(result.audio, suffix=result.suffix or ".wav")
        return replace(
            result, played=played, error="" if played else "playback_unavailable"
        )

    async def synthesize_async(
        self, text: str, *, max_chars: int | None = None
    ) -> SpeechResult:
        """Run the blocking subprocess off the event loop."""
        return await asyncio.to_thread(self.synthesize, text, max_chars=max_chars)

    async def speak_if_enabled(
        self, text: str, *, conversation_id: str | None = None
    ) -> SpeechResult:
        """Speak only when the deployment and this conversation both opted in."""
        config = self.config
        if config is None or not bool(getattr(config, "enabled", False)):
            return SpeechResult(ok=False, error="disabled")
        try:
            resolved = await self.state.resolve(conversation_id)
        except Exception as exc:  # noqa: BLE001 - a state read must not fail a turn
            _LOG.warning("speech preference unavailable: %s", type(exc).__name__)
            return SpeechResult(ok=False, error="state_unavailable")
        if not resolved["spoken"]:
            return SpeechResult(ok=False, error="not_enabled")
        try:
            return await asyncio.to_thread(self.speak, text)
        except Exception as exc:  # noqa: BLE001 - playback is best effort
            _LOG.warning("speech playback failed: %s", type(exc).__name__)
            return SpeechResult(ok=False, error="playback_failed")


__all__ = [
    "CommandTTSProvider",
    "DEFAULT_MAX_CHARS",
    "FakeTTSProvider",
    "MacOSSayProvider",
    "SpeechResult",
    "SpeechService",
    "SpeechState",
    "TTSProvider",
    "build_provider",
    "play_audio",
    "truncate_text",
]
