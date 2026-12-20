"""One protected-input channel for secrets a tool needs but must never keep.

A tool sometimes needs a credential the model must never see: the owner's
``sudo`` password is the first case. The value travels from the human's
protected prompt straight to the tool that consumes it -- it is never part of
the tool arguments, the tool result, an event payload, a transcript row, a log
line or the memory store.

The channel is a context-local requester, exactly like the clarify requester in
:mod:`leo.tools.operator_request_tools`: a surface that can present a protected
prompt installs one around its turn, and every other surface (chat channels,
scheduled work, subagents) simply has none, so the request fails closed.

:class:`SecretValue` is the only carrier. It renders as ``[REDACTED]`` through
every string path, holds its bytes in a mutable buffer, and is overwritten when
the consumer is done with it.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Awaitable, Callable

#: What a protected prompt shows when a value is withheld.
REDACTED = "[REDACTED]"

#: How long a surface may wait for the human. The sudo tool's deadline is set
#: above this so the prompt's own timeout fires first.
REQUEST_TIMEOUT_SECONDS = 180.0

#: A secret is short by nature (a password, a passphrase, a token). Anything
#: longer is refused rather than buffered.
MAX_SECRET_CHARS = 1024


class ProtectedInputUnavailable(RuntimeError):
    """No protected prompt exists on this surface -- never a plaintext ask."""


class ProtectedInputCancelled(RuntimeError):
    """The human declined the prompt (or it timed out)."""


class SecretValue:
    """A short-lived secret with no renderable form.

    The bytes live in a ``bytearray`` so :meth:`destroy` can overwrite them.
    ``str()``, ``repr()``, f-strings and ``%s`` all yield :data:`REDACTED`, so
    an accidental interpolation into an error, a log record or a tool result
    cannot disclose the value.
    """

    __slots__ = ("_data", "_destroyed")

    def __init__(self, value: str | bytes) -> None:
        raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        if len(raw) > MAX_SECRET_CHARS * 4:
            raise ValueError("secret is too long")
        self._data = bytearray(raw)
        self._destroyed = False

    # Nothing about the value is renderable or serializable.
    def __repr__(self) -> str:
        return REDACTED

    def __str__(self) -> str:
        return REDACTED

    def __format__(self, spec: str) -> str:
        return REDACTED

    def __bool__(self) -> bool:
        return bool(self._data) and not self._destroyed

    # A secret has no durable form: neither a pickle nor a copy may mint a
    # second plaintext object that escapes the consumer's cleanup.
    def __reduce__(self):
        raise TypeError("a SecretValue cannot be serialized")

    def __copy__(self) -> "SecretValue":
        raise TypeError("a SecretValue cannot be copied")

    def __deepcopy__(self, memo: object) -> "SecretValue":
        raise TypeError("a SecretValue cannot be copied")

    def __len__(self) -> int:
        return 0 if self._destroyed else len(self._data)

    def view(self) -> memoryview:
        """A read-only view for one consumer; never a durable copy."""
        if self._destroyed:
            return memoryview(b"").toreadonly()
        return memoryview(self._data).toreadonly()

    def destroy(self) -> None:
        """Overwrite the buffer. Safe to call more than once.

        The buffer is zeroed in place rather than resized: an outstanding
        memoryview (for example one held by an exception traceback) must not
        turn cleanup into a ``BufferError``.
        """
        for index in range(len(self._data)):
            self._data[index] = 0
        self._destroyed = True

    def __enter__(self) -> "SecretValue":
        return self

    def __exit__(self, *exc: object) -> None:
        self.destroy()


SecretRequester = Callable[..., Awaitable[SecretValue]]

_REQUESTER: ContextVar[SecretRequester | None] = ContextVar(
    "protected_input_requester", default=None
)


def set_protected_requester(requester: SecretRequester | None) -> Token:
    """Install a protected prompt for this turn; returns the restore token."""
    return _REQUESTER.set(requester)


def reset_protected_requester(token: Token) -> None:
    _REQUESTER.reset(token)


def protected_requester_available() -> bool:
    return _REQUESTER.get() is not None


async def request_secret(*, prompt: str, purpose: str = "secret") -> SecretValue:
    """Ask the human for one secret through the surface's protected prompt.

    Raises :class:`ProtectedInputUnavailable` when the surface cannot present
    one -- a chat channel never gets a plaintext fallback.
    """
    requester = _REQUESTER.get()
    if requester is None:
        raise ProtectedInputUnavailable(
            "this surface has no protected prompt for secrets"
        )
    return await requester(prompt=prompt, purpose=purpose)


__all__ = [
    "MAX_SECRET_CHARS",
    "ProtectedInputCancelled",
    "ProtectedInputUnavailable",
    "REDACTED",
    "REQUEST_TIMEOUT_SECONDS",
    "SecretRequester",
    "SecretValue",
    "protected_requester_available",
    "request_secret",
    "reset_protected_requester",
    "set_protected_requester",
]
