"""Mid-turn slash commands for the terminal surface (R17).

While a turn is running the composer normally queues whatever is typed behind
that turn. Four classes of input must not wait: a correction (``/steer``) has
to reach the model at its next boundary, and the control commands (``/stop``,
``/cancel``, ``/approve``, ``/deny``) act on the live turn or its approval card.
``/bg`` and ``/btw`` are session-level operations as well, so they are
dispatched inline too and never appended to the queue. Whether the backend can
honour ``/bg`` or ``/btw`` is whatever the command catalog says: this module
never invents support.

The correction itself is durable and turn-independent. :func:`steer_turn`
records it through :func:`leo.gateway.steer.enqueue_steer`; a running turn
claims it immediately before its next model call. If no turn is running the
correction is still stored, but the REPL is the one that decides whether to
say "steering" or "queued" — the two states are indistinguishable here and
both are honest.

No application, database or command module is imported at module import time:
the TUI package is assembled without an engine, and this module keeps that
property by importing its collaborators lazily inside the functions that use
them.
"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

from .strings import t


#: Commands that must act on the live turn instead of being queued behind it.
#: The set is exact: aliases such as ``/background`` are not silently included,
#: because the caller only gets to bypass the queue for a command it named.
MIDTURN_COMMANDS: frozenset[str] = frozenset(
    {"steer", "stop", "cancel", "approve", "deny", "bg", "btw"}
)

#: Mirrors ``leo.gateway.steer.MAX_STEER_CHARS``. The durable writer enforces
#: the same bound; checking first lets the REPL show a usage message without a
#: round trip to the database.
_MAX_CORRECTION_CHARS = 8000
#: An exception message can carry a URL or a path. The REPL interpolates the
#: error into a user-facing line, so keep it short and single-line.
_MAX_ERROR_CHARS = 200


def _bounded_error(exc: BaseException | str) -> str:
    text = " ".join(str(exc or "").split())
    if not text:
        text = "unknown error"
    return text[:_MAX_ERROR_CHARS]


def _result(ok: bool, *, steer_id: str | None = None,
            error: str | None = None) -> dict[str, Any]:
    # The catalog template can wrap the underlying detail; bound the whole
    # user-facing line so an injected/verbose exception cannot flood the TUI.
    bounded = str(error)[:_MAX_ERROR_CHARS] if error else error
    return {"ok": bool(ok), "steer_id": steer_id, "error": bounded}


def midturn_action(text: str) -> tuple[str, list[str]] | None:
    """Parse one mid-turn slash line into ``(name, args)``.

    Returns ``None`` for prose, a malformed command, or a command outside
    :data:`MIDTURN_COMMANDS`. Parsing is delegated to the authoritative
    registry parser, so quoting and the ``/name@bot`` suffix removed by chat
    surfaces behave exactly as they do on the normal dispatch path.
    """
    if not isinstance(text, str) or not text.lstrip().startswith("/"):
        return None
    # Lazy: the registry package pulls in the built-in command catalog.
    from ..commands.registry import parse

    parsed = parse(text)
    if parsed is None or parsed.error or not parsed.name:
        return None
    if parsed.name not in MIDTURN_COMMANDS:
        return None
    return parsed.name, list(parsed.argv)


async def _emit(app: Any, event: str, **payload: Any) -> None:
    """Emit an event when the application exposes an emitter.

    Observability must never break the action it describes: a missing events
    object, a synchronous emitter or a raising emitter are all ignored.
    """
    emit = getattr(getattr(app, "events", None), "emit", None)
    if not callable(emit):
        return
    try:
        outcome = emit(event, **payload)
        if inspect.isawaitable(outcome):
            await outcome
    except Exception:  # noqa: BLE001 - events are advisory
        return


async def steer_turn(
    app: Any,
    conversation_id: str,
    correction: str,
    *,
    source: str = "tui",
    enqueue: Callable[..., Awaitable[str]] | None = None,
) -> dict[str, Any]:
    """Record a correction for the turn that is (or will be) running.

    No running turn is required: the durable row is claimed at the next model
    boundary, which is the same safe point a live turn would use. The caller
    maps ``ok`` to the copy it shows (``t("steer.sent")`` while a turn runs,
    ``t("steer.queued")`` otherwise); this function does not try to observer
    that from the database.

    ``enqueue`` is injectable for tests and alternate surfaces. It is called as
    ``enqueue(conversation_id, correction, metadata={"source": source})`` and
    must return the durable steer id.
    """
    text = str(correction or "").strip()
    if not text:
        return _result(False, error=t("steer.empty"))

    conversation = str(conversation_id or "").strip()
    if not conversation:
        # Missing conversation ids are an adapter bug, not a user typo. The
        # message stays generic and bounded instead of leaking an internal id.
        return _result(False, error=t("steer.failed", error="no conversation"))

    from ..gateway.steer import MAX_STEER_CHARS

    limit = min(_MAX_CORRECTION_CHARS, int(MAX_STEER_CHARS))
    if len(text) > limit:
        # ``steer.too_long`` is not in the shipped catalog yet; the lookup
        # returns the key itself and the caller still gets a bounded error.
        return _result(False, error=t("steer.too_long", limit=limit))

    if enqueue is None:
        # Lazy: importing the gateway opens the durable steering module (db).
        from ..gateway.steer import enqueue_steer as enqueue  # type: ignore[assignment]

    try:
        steer_id = await enqueue(
            conversation, text, metadata={"source": str(source or "tui")}
        )
    except Exception as exc:  # noqa: BLE001 - reported as a user-safe line
        return _result(False, error=t("steer.failed", error=_bounded_error(exc)))

    if not steer_id:
        return _result(False, error=t("steer.failed", error="no steer id"))

    steer_id = str(steer_id)
    await _emit(
        app,
        "chat.steer",
        steer_id=steer_id,
        conversation_id=conversation,
        source=str(source or "tui"),
        chars=len(text),
    )
    return _result(True, steer_id=steer_id)


async def dispatch_inline(
    app: Any, text: str, *, conversation_id: str | None
) -> bool:
    """Dispatch a non-steer mid-turn command without queueing it.

    Used for ``/bg`` and ``/btw`` (and the control commands) so they reach the
    live registry immediately. Returns ``True`` when a command was dispatched,
    even when the catalog reports it as unsupported: the important part is
    that it did not wait behind the running turn. ``/steer`` is deliberately
    excluded because it has its own durable path in :func:`steer_turn`.
    """
    action = midturn_action(text)
    if action is None:
        return False
    name, _args = action
    if name == "steer":
        return False

    dispatch = getattr(getattr(app, "commands", None), "dispatch", None)
    if not callable(dispatch):
        return False

    await dispatch(
        text,
        app=app,
        principal="local",
        surface="cli",
        channel="cli",
        conversation_id=conversation_id,
    )
    return True
