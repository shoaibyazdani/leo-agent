"""``text_to_speech``: render text as audio through the configured TTS provider.

The provider lives in :mod:`leo.integrations.speech`; this module only exposes
it to the model through the normal tool contract. Risk is LOW: the tool writes
one audio file (and optionally plays it) and nothing else. A path operand is
confined to the same allowed roots as the file tools, and the default output
directory is the configured exports directory.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..contracts import RiskLevel, ToolSpec, new_id
from ..integrations.speech import SpeechService, play_audio
from .file_tools import _safe_path

TOOL_NAMES = ("text_to_speech",)


def _schema(properties: dict[str, dict[str, Any]], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


async def text_to_speech(args: dict[str, Any], ctx: dict[str, Any]) -> Any:
    """Synthesize text and write the audio to a confined path."""
    settings = ctx.get("settings")
    if settings is None:
        raise RuntimeError("text_to_speech requires settings in the tool context")
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    service = SpeechService(settings)
    result = await service.synthesize_async(text)
    if not result.ok:
        # A category only: never the text, argv or an environment value.
        raise ValueError(f"text-to-speech unavailable: {result.error}")
    suffix = result.suffix or ".wav"
    raw_path = args.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        # Same confinement as the file tools, reused rather than reimplemented.
        path = _safe_path(raw_path.strip(), ctx)
    else:
        path = Path(settings.resolve(settings.paths.exports)) / f"{new_id('speech')}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(result.audio)
    played = False
    if bool(args.get("play", False)):
        played = await asyncio.to_thread(play_audio, result.audio, suffix=suffix)
    return {
        "path": str(path),
        "bytes": len(result.audio),
        "provider": result.provider,
        "truncated": result.truncated,
        "played": played,
    }


def register(registry: Any, services: Any = None) -> list[str]:
    """Register ``text_to_speech``; services arrive per call in ``ctx``."""
    spec = ToolSpec(
        name="text_to_speech",
        description=(
            "Convert text to speech with the deployment's TTS provider and write the audio "
            "to a file. Pass 'path' to choose the output (inside an allowed root) or omit it "
            "for the exports directory; 'play' also plays the clip when the host has a "
            "player. Speech must be enabled in the deployment's speech configuration."
        ),
        category="media",
        risk=RiskLevel.LOW,
        permissions=["file:write"],
        input_schema=_schema(
            {
                "text": {"type": "string", "minLength": 1, "maxLength": 20_000},
                "path": {"type": "string", "minLength": 1},
                "play": {"type": "boolean"},
            },
            ["text"],
        ),
        resource_field="path",
    )
    try:
        registry.register(spec, text_to_speech)
    except ValueError:  # already present - keep the caller's version
        return []
    return [spec.name]


__all__ = ["TOOL_NAMES", "register", "text_to_speech"]
