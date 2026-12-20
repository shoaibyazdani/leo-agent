"""Protected prompts for streaming HTTP turns (web dashboard and desktop).

Same channel as the TUI and the terminal, different transport: the turn's SSE
stream carries a ``secret.request`` frame (prompt text only), the frontend shows
a masked input, and ``POST /secret/respond`` delivers the value to the awaiting
tool. The answer is never published on the stream, never stored, and never
returned to the model: only the tool that asked for it receives it.

Requests are bounded (one process-wide registry with a hard cap) and one-shot:
resolving pops the id before the future is completed.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Callable

from ..security.protected_input import (
    MAX_SECRET_CHARS,
    REQUEST_TIMEOUT_SECONDS,
    ProtectedInputCancelled,
    ProtectedInputUnavailable,
    SecretValue,
)

#: At most this many protected prompts may be pending across every stream.
MAX_PENDING = 8

_PENDING: dict[str, asyncio.Future[SecretValue]] = {}


def pending_count() -> int:
    return len(_PENDING)


def reset_pending() -> None:
    """Test hook: cancel and forget every pending prompt."""
    for future in list(_PENDING.values()):
        if not future.done():
            future.cancel()
    _PENDING.clear()


def resolve_secret(request_id: str, value: str) -> bool:
    """Deliver one answer to its waiter. False for unknown, used or oversized ids."""
    if len(value) > MAX_SECRET_CHARS:
        return False
    future = _PENDING.pop(str(request_id or ""), None)
    if future is None or future.done():
        return False
    future.set_result(SecretValue(value))
    return True


class ProtectedChannel:
    """One streaming turn's requester plus the frames it wants the SSE loop to send."""

    def __init__(self, emit: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._emit = emit or (lambda payload: None)
        self._open: set[str] = set()

    def _send(self, payload: dict[str, Any]) -> None:
        try:
            self._emit(payload)
        except Exception:  # noqa: BLE001 - a closed stream must not fail the tool
            pass

    async def request(self, *, prompt: str, purpose: str = "secret") -> SecretValue:
        if len(_PENDING) >= MAX_PENDING:
            raise ProtectedInputUnavailable(
                "too many protected prompts are already pending"
            )
        request_id = f"sec_{uuid.uuid4().hex[:16]}"
        future: asyncio.Future[SecretValue] = (
            asyncio.get_running_loop().create_future()
        )
        _PENDING[request_id] = future
        self._open.add(request_id)
        self._send(
            {
                "type": "secret.request",
                "request_id": request_id,
                "prompt": str(prompt)[:500],
                "purpose": str(purpose)[:40],
            }
        )
        try:
            value = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_SECONDS)
            if not value:
                raise ProtectedInputCancelled(
                    "the owner declined the protected prompt"
                )
            return value
        except asyncio.TimeoutError as exc:
            raise ProtectedInputCancelled("the protected prompt timed out") from exc
        finally:
            _PENDING.pop(request_id, None)
            self._open.discard(request_id)

    def cancel_all(self, reason: str = "the turn ended") -> None:
        for request_id in list(self._open):
            future = _PENDING.pop(request_id, None)
            if future is not None and not future.done():
                future.set_exception(ProtectedInputCancelled(reason))
                self._send(
                    {
                        "type": "secret.cancelled",
                        "request_id": request_id,
                        "reason": reason,
                    }
                )
        self._open.clear()


__all__ = [
    "MAX_PENDING",
    "ProtectedChannel",
    "pending_count",
    "reset_pending",
    "resolve_secret",
]
