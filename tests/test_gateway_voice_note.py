"""The polled gateway path must use the diagnoser, not the old constant.

Live Telegram is polled on this deployment (no webhook configured), so the
sentence a user actually sees comes from `leo/gateway/server.py`, not from
`leo/integrations/gateway.py`. The PR originally switched only the latter, which
left the reported symptom unchanged.
"""

from __future__ import annotations

from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "leo/gateway/server.py"


def test_the_poll_loop_calls_the_diagnoser() -> None:
    source = SERVER.read_text(encoding="utf-8")
    assert "voice_unavailable_note()" in source


def test_the_poll_loop_does_not_use_the_old_constant() -> None:
    source = SERVER.read_text(encoding="utf-8")
    # The constant may still be imported by other modules; here it must be gone.
    assert "note = VOICE_UNAVAILABLE_NOTE" not in source
    assert "import VOICE_UNAVAILABLE_NOTE" not in source


def test_the_note_reflects_the_live_status(monkeypatch) -> None:
    """With STT switched off, the note names the switch instead of the generic line."""
    from leo.integrations import transcription

    monkeypatch.setattr(transcription, "voice_transcription_enabled", lambda: False)
    note = transcription.voice_unavailable_note()

    assert "LEO_STT_ENABLED" in note
    assert "disabled on this deployment" not in note
