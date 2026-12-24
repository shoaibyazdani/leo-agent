"""One-line chat log whenever durable memory is written or removed.

A memory write is otherwise invisible: the note lands in SQLite and the operator
only notices it when it changes a future answer. Hermes-style visibility means a
short line on the chat that caused the change, and the same line when LEO saves
something on its own initiative:

    🧠 Memory saved — "never merge a PR myself; Shoaib merges"
    🧠 Memory updated — "beam-free is the default" (v2)
    🧠 Memory removed — "hungerg-free is a good default"

Deliberate properties:

* Event-driven. ``MemoryStore.emit_change`` publishes ``memory.changed`` for
  every path (tool write, accepted learning proposal, consolidation, expiry), so
  one subscriber covers manual and automatic writes instead of each caller
  remembering to announce.
* The asking chat first. The turn context still identifies the conversation when
  a tool call writes; a background pass falls back to the configured notify
  channel and then stays silent rather than guessing a destination.
* Plain text and bounded. The line carries a record's own words, so it is sent
  literally (Telegram Markdown would eat quotes/underscores) and capped.
* Cosmetic only. A failed send is counted and logged; it never fails the write
  that produced it, and a duplicate line inside ``min_interval_seconds`` is
  held back so a supersede (created + updated) cannot double-post.
* Never silent. Routing falls back to the event's ``conversation_id`` when the
  turn context is gone, and every skip is logged with a reason so a missing
  line can be diagnosed instead of guessed.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any

from .. import db
from ..contracts import current_turn_context
from ..logging import get_logger

_LOG = get_logger(__name__)

DEFAULT_PREFIX = "\U0001f9e0 Memory"
GIST_CHARS = 90

#: Actions worth a chat line. ``consolidated-duplicate`` and ``expired`` are
#: housekeeping the operator did not ask for; the durable event is the record.
_VERBS: dict[str, str] = {
    "created": "saved",
    "updated": "updated",
    "deleted": "removed",
}

_WS = re.compile(r"\s+")


def _gist(text: Any) -> str:
    """Collapse a record's content to one short quoted phrase."""
    clean = _WS.sub(" ", str(text or "")).strip()
    if len(clean) > GIST_CHARS:
        clean = clean[: GIST_CHARS - 1].rstrip() + "\u2026"
    return clean.replace('"', "'")


def _is_compaction_record(data: Mapping[str, Any]) -> bool:
    """Compaction memory-flush records are internal maintenance (#429).

    They must never reach chat as "Memory saved — Compacted conversation
    conv_...: <snippet>", on any surface, including legacy records written
    before the flush stopped embedding the conversation id.
    """
    if str(data.get("source") or "").strip().lower() == "compaction":
        return True
    return str(data.get("content") or "").lstrip().startswith(
        "Compacted conversation "
    )


def render(action: str, record: Mapping[str, Any] | None) -> str:
    """The exact chat line for one change, or "" when it is housekeeping."""
    verb = _VERBS.get(str(action or "").strip().lower())
    if not verb:
        return ""
    data = record if isinstance(record, Mapping) else {}
    if _is_compaction_record(data):
        return ""
    gist = _gist(data.get("content"))
    if not gist:
        return ""
    line = f'{verb} \u2014 "{gist}"'
    if verb == "updated":
        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        if version > 1:
            line += f" (v{version})"
    return line


class MemoryChangeNotice:
    """Post one line per durable memory change on the operator's chat."""

    def __init__(self, gateway: Any, settings: Any) -> None:
        self.gateway = gateway
        self.settings = settings
        self.sent = 0
        self.failed = 0
        self.skipped = 0
        self._last: dict[tuple[str, str, str], float] = {}

    # -- configuration ------------------------------------------------------
    @property
    def config(self) -> Any:
        return getattr(getattr(self.settings, "memory", None), "notice", None)

    @property
    def enabled(self) -> bool:
        cfg = self.config
        return bool(cfg is not None and getattr(cfg, "enabled", False))

    def _dedupe_seconds(self) -> float:
        try:
            return max(0.0, float(getattr(self.config, "min_interval_seconds", 5.0)))
        except (TypeError, ValueError):
            return 5.0

    # -- routing ------------------------------------------------------------
    @staticmethod
    def _conversation_id(payload: Mapping[str, Any]) -> str:
        """The asking conversation, from the top level or the record.

        New events carry it top-level. Older durable events only have it inside
        ``record``; read both so a replay of history routes the same way.
        """
        value = str(payload.get("conversation_id") or "").strip()
        if value:
            return value
        record = payload.get("record")
        if isinstance(record, Mapping):
            return str(record.get("conversation_id") or "").strip()
        return ""

    async def _destination(self, payload: Mapping[str, Any]) -> tuple[str, str, str]:
        """Return (channel, target, route_error) for this event.

        Turn context is authoritative while it exists. After the turn it is
        gone, so the event's conversation id is the next routing fact. A failed
        lookup is returned separately: it must not be reported later as a plain
        "no destination".
        """
        turn = current_turn_context()
        channel = str(getattr(turn, "channel", "") or "").strip() if turn else ""
        target = str(getattr(turn, "target", "") or "").strip() if turn else ""
        thread = str(getattr(turn, "thread_id", "") or "").strip() if turn else ""
        if channel and target:
            return channel, target, thread, ""
        route_error = ""
        conversation_id = self._conversation_id(payload)
        if conversation_id:
            try:
                row = await db.fetchone(
                    "SELECT channel, subject FROM conversations WHERE id=?",
                    (conversation_id,),
                )
            except Exception as exc:  # noqa: BLE001 - a notice must not fail a write
                route_error = f"{type(exc).__name__}: {exc}"
                _LOG.info(
                    "memory change notice route lookup failed",
                    extra={"conversation_id": conversation_id, "reason": route_error},
                )
                row = None
            if row is not None:
                channel = str(row["channel"] or "").strip()
                target = str(row["subject"] or "").strip()
                if channel and target:
                    # A topic conversation's subject is chat:topic:<id>; the
                    # notice belongs in that topic, not the group root.
                    marker = ":topic:"
                    thread = (
                        target.split(marker, 1)[1].strip()
                        if marker in target else ""
                    )
                    return channel, target, thread, ""
        notify = getattr(getattr(self.settings, "security", None), "notify", None)
        if notify is not None and bool(getattr(notify, "enabled", False)):
            return (
                str(getattr(notify, "channel", "") or "").strip(),
                str(getattr(notify, "target", "") or "").strip(),
                thread,
                route_error,
            )
        return "", "", thread, route_error

    # -- sending ------------------------------------------------------------
    async def on_changed(self, event: Any) -> bool:
        """EventBus handler for ``memory.changed``. Returns True when posted."""
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            self.skipped += 1
            _LOG.info("memory change notice skipped: %s", "payload-not-mapping",
                      extra={"reason": "payload-not-mapping"})
            return False
        if not self.enabled:
            self.skipped += 1
            _LOG.info("memory change notice skipped: %s", "disabled",
                      extra={"reason": "disabled", "action": payload.get("action")})
            return False
        if str(payload.get("source") or "").strip().lower() == "compaction":
            self.skipped += 1
            return False
        body = render(payload.get("action"), payload.get("record"))
        if not body:
            self.skipped += 1
            _LOG.debug("memory change notice skipped: %s", "not-newsworthy",
                       extra={"reason": "not-newsworthy",
                              "action": payload.get("action")})
            return False
        channel, target, thread, route_error = await self._destination(payload)
        if not (channel and target):
            self.skipped += 1
            reason = "route-lookup-failed" if route_error else "no-destination"
            _LOG.info(
                "memory change notice skipped: %s",
                reason,
                extra={
                    "reason": reason,
                    "action": payload.get("action"),
                    "conversation_id": self._conversation_id(payload),
                },
            )
            return False
        prefix = str(getattr(self.config, "prefix", DEFAULT_PREFIX) or DEFAULT_PREFIX).strip()
        text = f"{prefix} {body}"
        key = (channel, target, text)
        now = time.monotonic()
        window = self._dedupe_seconds()
        last = self._last.get(key)
        if last is not None and window and now - last < window:
            self.skipped += 1
            _LOG.info("memory change notice skipped: %s", "duplicate",
                      extra={"reason": "duplicate", "action": payload.get("action")})
            return False
        try:
            adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
        except Exception:  # noqa: BLE001 - an unknown channel is not reportable
            self.skipped += 1
            _LOG.info("memory change notice skipped: %s", "no-adapter",
                      extra={"reason": "no-adapter", "channel": channel,
                             "action": payload.get("action")})
            return False
        send = getattr(adapter, "send", None)
        if not callable(send):
            self.skipped += 1
            _LOG.info("memory change notice skipped: %s", "adapter-has-no-send",
                      extra={"reason": "adapter-has-no-send", "channel": channel,
                             "action": payload.get("action")})
            return False
        silent = bool(getattr(self.config, "silent", True))
        thread_kwargs = {"thread_id": thread} if thread else {}
        for kwargs in (
            {"silent": silent, "plain_text": True, **thread_kwargs},
            {"silent": silent, **thread_kwargs},
            {**thread_kwargs},
        ):
            try:
                await send(target, text, **kwargs)
            except TypeError:
                continue
            except Exception as exc:  # noqa: BLE001 - cosmetic only
                self.failed += 1
                _LOG.info("memory change notice failed: %s", "send",
                          extra={"action": payload.get("action"), "channel": channel,
                                 "error": str(exc)})
                return False
            self._last[key] = now
            self.sent += 1
            _LOG.info("memory change notice sent: %s", payload.get("action"),
                      extra={"action": payload.get("action"), "channel": channel})
            return True
        self.failed += 1
        _LOG.info("memory change notice failed: %s", "no-send-signature",
                  extra={"action": payload.get("action"), "channel": channel,
                         "error": "adapter rejected every send signature"})
        return False

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled, "sent": self.sent,
            "failed": self.failed, "skipped": self.skipped,
        }


__all__ = ["MemoryChangeNotice", "render", "DEFAULT_PREFIX"]
