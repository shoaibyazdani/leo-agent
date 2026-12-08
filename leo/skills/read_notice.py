"""Chat notice for a skill read: "📚 Reading skill <name>".

Hermes shows the operator a one-line message whenever the agent loads a skill,
so a background decision stops being invisible. LEO reads a skill in two
places: the pre-turn recommendation (``_recommended_skill_block``) and an
explicit ``skill_read`` call inside a turn. Both go through the same handler,
so both are announced from here \u2014 one short message on the channel that asked
for the work, and nothing at all when no chat is involved.

Deliberate properties:

* Chat surfaces only. A background review or a CLI run reads skills too; those
  have no operator watching and would turn the log into noise, so a review
  actor is skipped by name.
* The turn's own origin comes first (the chat the request arrived in), then the
  configured approval/notify channel, then silence. Nothing is sent to a
  destination that was never configured.
* Cosmetic only. A failed send is counted, logged and swallowed: a log line
  about reading a skill must never fail the turn that reads it.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from ..contracts import current_turn_context
from ..logging import get_logger
from ..naming import display_name

_LOG = get_logger(__name__)

DEFAULT_PREFIX = "\U0001f4da Reading skill"


class SkillReadNotice:
    """Announce skill reads on the operator's chat, one line each."""

    def __init__(self, gateway: Any, settings: Any, events: Any = None) -> None:
        self.gateway = gateway
        self.settings = settings
        self.events = events
        self.sent = 0
        self.failed = 0
        self._last: dict[tuple[str, str, str], float] = {}

    # -- configuration ------------------------------------------------------
    @property
    def config(self) -> Any:
        return getattr(getattr(self.settings, "skills", None), "read_notice", None)

    @property
    def enabled(self) -> bool:
        cfg = self.config
        return bool(cfg is not None and getattr(cfg, "enabled", False))

    def _dedupe_seconds(self) -> float:
        cfg = self.config
        try:
            return max(0.0, float(getattr(cfg, "min_interval_seconds", 30.0)))
        except (TypeError, ValueError):
            return 30.0

    # -- routing ------------------------------------------------------------
    def _destination(self, ctx: Mapping[str, Any] | None) -> tuple[str, str, str]:
        """Where the line belongs: the asking chat, else the notify channel.

        The third value is the forum topic: a notice sent without it lands in
        the group root instead of the topic the user wrote in.
        """
        turn = current_turn_context()
        channel = str(getattr(turn, "channel", "") or "").strip() if turn else ""
        target = str(getattr(turn, "target", "") or "").strip() if turn else ""
        thread = str(getattr(turn, "thread_id", "") or "").strip() if turn else ""
        if not (channel and target) and isinstance(ctx, Mapping):
            origin = ctx.get("origin_context")
            if isinstance(origin, Mapping):
                channel = str(origin.get("channel") or "").strip()
                target = str(origin.get("target") or "").strip()
                thread = thread or str(origin.get("thread_id") or "").strip()
        if channel and target:
            return channel, target, thread
        notify = getattr(getattr(self.settings, "security", None), "notify", None)
        if notify is not None and bool(getattr(notify, "enabled", False)):
            channel = str(getattr(notify, "channel", "") or "").strip()
            target = str(getattr(notify, "target", "") or "").strip()
            if channel and target:
                return channel, target, thread
        return "", "", ""

    @staticmethod
    def _skip_actor(ctx: Mapping[str, Any] | None) -> bool:
        """A background pass reads skills too; that is not the operator's news."""
        if not isinstance(ctx, Mapping):
            return False
        actor = str(ctx.get("actor") or "").strip().lower()
        return actor.startswith("review") or "review:" in actor

    # -- sending ------------------------------------------------------------
    async def announce(self, name: str, ctx: Mapping[str, Any] | None = None) -> bool:
        """Send the one-line notice. Returns True only when it really went out."""
        cfg = self.config
        skill = str(name or "").strip()
        if not skill or cfg is None or not bool(getattr(cfg, "enabled", False)):
            return False
        if self._skip_actor(ctx):
            return False
        channel, target, thread = self._destination(ctx)
        if not (channel and target):
            return False
        thread_kwargs = {"thread_id": thread} if thread else {}
        key = (channel, target, skill)
        now = time.monotonic()
        window = self._dedupe_seconds()
        last = self._last.get(key)
        if last is not None and window and now - last < window:
            return False
        try:
            adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
        except Exception:  # noqa: BLE001 - unknown channel is simply not reportable
            return False
        send = getattr(adapter, "send", None)
        if not callable(send):
            return False
        prefix = str(getattr(cfg, "prefix", DEFAULT_PREFIX) or DEFAULT_PREFIX).strip()
        text = f"{prefix} {display_name(skill)}"
        silent = bool(getattr(cfg, "silent", True))
        # Skill ids are slugs ("approval_friction_analysis"). Sending them with
        # Telegram's parse_mode turns the underscores into italics and the chat
        # shows "approvalfrictionanalysis", so this line is carried as literal
        # text; the id itself is rendered as a title. Adapters that do not take
        # the flag fall back to keyword-less send.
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
                _LOG.info("skill read notice failed",
                          extra={"skill": skill, "error": str(exc)})
                return False
            self._last[key] = now
            self.sent += 1
            return True
        self.failed += 1
        _LOG.info("skill read notice failed",
                  extra={"skill": skill, "error": "adapter rejected every send signature"})
        return False

    def stats(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "sent": self.sent, "failed": self.failed}


__all__ = ["SkillReadNotice", "DEFAULT_PREFIX"]
