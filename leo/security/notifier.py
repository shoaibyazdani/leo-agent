"""Push HIGH-risk approval requests to the chat the work started in.

The decision is asked where the human already is: the turn's origin chat
carries the card when it can present one and wait for a decision. An origin
that cannot (a send-only surface, a scheduled turn, no origin at all) falls
back to the operator's own channel, configured once, and the originating chat
gets a short plain-text notice so the human sees it there too. Every kind
routes this way, schedule consent cards included: a job proposed inside a
group topic must ask for its decision in that topic, not in the operator's DM.

Why this exists: ``PermissionManagerImpl.authorize`` records a pending approval
and emits ``approval.requested``, but nothing subscribed to that event. An
approval therefore only ever existed in SQLite and on ``GET /approvals`` — the
operator was never told, so a gated action silently stalled until it expired.

Design constraints, all deliberate:

* **Notify only.** The notifier never resolves, approves or denies anything. It
  cannot: it holds no permission manager. A model must never decide an approval,
  and neither may this path.
* **No recursion.** It calls the channel adapter's ``send`` directly rather than
  ``Gateway.send``. Routing through the gateway would re-enter
  ``authorize("gateway.send", HIGH)`` and create an approval *for the approval
  notification* — an infinite loop.
* **Fail soft.** A dead Telegram token must not break the tool call that needed
  the approval. The event bus already isolates handler exceptions; every send
  failure is caught here as well and only logged.
* **No secrets.** Only action, resource, risk, id and expiry are rendered; the
  same fields already exposed by ``pending_approvals()``.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any

from ..config import Settings
from ..contracts import INCAPABLE_SURFACE, SURFACE_CAPABILITIES, surface_capabilities
from ..events import Event, EventBus
from ..integrations.messaging import (
    MAX_MESSAGE_CHUNKS,
    TELEGRAM_MAX_CHARS,
    AdapterCapabilities,
    MessagingError,
    split_plain_text,
)
from ..logging import get_logger
from datetime import datetime
from .approval_buttons import build_keyboard, build_schedule_keyboard
from .approval_cards import (
    KIND_COMMAND,
    choices_for_kind,
    command_risk_line,
    current_card_presenter,
    command_shown as _command_shown,
    command_what as _friendly_what,
    is_schedule_kind,
    kind_config,
    mark_card_deny_only,
)
from .notices import (
    APPROVAL_PREFIX,
    REVIEW_CREATED_PREFIX,
    REVIEW_FAILED_PREFIX,
    REVIEW_STAGED_PREFIX,
    REVIEW_UPDATED_PREFIX,
)
from .permissions import delegation_allowed
from ..naming import display_name

_LOG = get_logger("security.notifier")

REQUESTED_TOPIC = "approval.requested"
# An approval nobody answered must end in an explicit operator-visible message,
# not a card that quietly ages out while the turn stalls.
EXPIRED_TOPIC = "approval.expired"
# A shell/desktop banner is a notification, never a card presentation or proof
# that the human can answer. The event carries bounded copy and no authority.
SCHEDULE_NOTIFICATION_TOPIC = "schedule.notification"
# A background review/learn pass may apply a skill directly or stage it for
# approval. Its completion event carried no subscriber, so either outcome could
# go unnoticed. These topics are the announcement seam; the notifier still
# decides nothing on the operator's behalf.
REVIEW_TOPICS = (
    "review.completed",
    "review.failed",
    "learn.completed",
    "learn.failed",
)
# Cap how many skill writes one notice names: the rest are still listed by
# ``/skills pending`` and a chat message must stay readable on a phone.
MAX_NAMED_STAGED = 3
MAX_NAMED_CREATED = 3

# A classifier reason is one line in a chat bubble. The poll question must stay
# short enough to read at a glance (and well under Telegram's cap), so the
# reason is bounded here once instead of being truncated at each call site.
MAX_REASON_CHARS = 200


def _bounded_reason(payload: Mapping[str, Any], limit: int = MAX_REASON_CHARS) -> str:
    """The classifier reason as one bounded line, with a visible ellipsis."""
    reason = " ".join(str(payload.get("risk_reason") or "").split())
    if limit > 0 and len(reason) > limit:
        reason = reason[: limit - 1].rstrip() + "…"
    return reason


def _poll_question(payload: dict[str, Any]) -> str:
    """The poll question, naming the action in plain words.

    The raw payload action is a tool identifier ("tool:shell"), which says
    nothing to a reader. The poll reuses the friendly sentence and turns it
    into a question, so it names what is being decided. The risk reason stays
    in the message above: repeating it here made the question hundreds of
    characters long, unreadable in the poll, and needlessly close to the
    transport's own length cap.
    """
    what = _friendly_what(payload, include_reason=False)
    if what.startswith("LEO wants to "):
        what = what[len("LEO wants to "):]
    what = what.rstrip(".").strip()
    if not what:
        return "Approve this action?"
    return f"{what[0].upper()}{what[1:]}?"


class ApprovalNotifier:
    """Subscribe to approval requests and mirror them to the operator."""

    def __init__(
        self,
        gateway: Any,
        settings: Settings,
        events: EventBus | None = None,
        *,
        notify_only: bool | None = None,
    ) -> None:
        self.gateway = gateway
        self.settings = settings
        self.events = events if events is not None else getattr(gateway, "events", None)
        # ``None`` derives the mode from configuration. A notify-only
        # announcement is distinct from an operator-remote answerable target:
        # it never carries decision buttons and never records presentation.
        self.notify_only = notify_only
        self._subscribed = False
        self._sent = 0
        self._failed = 0
        self._skipped = 0

    # -- lifecycle ---------------------------------------------------------
    @property
    def config(self) -> Any:
        return getattr(self.settings.security, "notify", None)

    def _resolved(self) -> tuple[str, str] | None:
        """Return (channel, target) when notification is actually usable."""
        cfg = self.config
        if cfg is None or not getattr(cfg, "enabled", False):
            return None
        channel = str(getattr(cfg, "channel", "") or "").strip()
        target = str(getattr(cfg, "target", "") or "").strip()
        if not channel or not target:
            return None
        foreign = self._foreign_database()
        if foreign is not None:
            _LOG.info(f"approval notifications suppressed: {foreign}")
            return None
        return channel, target

    def _foreign_database(self) -> str | None:
        """Why this process must not announce, or None when it may.

        The notify target is the operator's own address, configured once; the
        database belongs to one process. A CLI run, a test suite or a second
        checkout inherits the operator's config, so it would announce an approval
        that only exists in its own scratch database — the operator taps the
        button and the gateway, reading the real one, answers "That approval no
        longer exists". Announcements are therefore bound to the database the
        operator's gateway actually reads.
        """
        import os
        from pathlib import Path

        from .. import db  # local import: db is initialised after this module loads

        if str(os.environ.get("LEO_NO_NOTIFY") or "").strip().lower() in {"1", "true", "yes", "on"}:
            return "LEO_NO_NOTIFY is set"
        # The owning database is the one the operator's gateway reads: an
        # explicit override when the deployment sets one, otherwise the path
        # the loaded configuration names. Without the config fallback a test or
        # ad-hoc script that inherits the operator's config and points
        # ``db.set_db_path`` at a scratch file claimed no owner at all, so it
        # announced approvals the gateway could never resolve — the live box
        # received empty cards exactly this way while a test suite ran with the
        # service environment.
        expected = str(os.environ.get("LEO_DB_PATH") or self.settings.db_path)
        try:
            current = db.get_db_path()
            claimed = Path(expected).expanduser().resolve()
        except (RuntimeError, OSError, ValueError):
            return None
        if current == claimed:
            return None
        return f"this process writes {current}, the notify target's database is {claimed}"

    def start(self) -> bool:
        """Attach the subscription once. Returns True when notifications are on."""
        if self.events is None:
            _LOG.warning("approval notifier has no event bus")
            return False
        if self._resolved() is None:
            _LOG.info("approval notifications disabled or incomplete; not subscribing")
            return False
        if not self._subscribed:
            self.events.subscribe(REQUESTED_TOPIC, self._on_requested)
            self.events.subscribe("approval.presentation_failed", self._on_requested)
            self.events.subscribe(EXPIRED_TOPIC, self._on_expired)
            for topic in REVIEW_TOPICS:
                self.events.subscribe(topic, self._on_review)
            self._subscribed = True
            channel, target = self._resolved()  # type: ignore[misc]
            _LOG.info(
                "approval notifications enabled",
                extra={"channel": channel, "target": target},
            )
        return True

    def stop(self) -> None:
        if self._subscribed and self.events is not None:
            self.events.unsubscribe(REQUESTED_TOPIC, self._on_requested)
            self.events.unsubscribe("approval.presentation_failed", self._on_requested)
            self.events.unsubscribe(EXPIRED_TOPIC, self._on_expired)
            for topic in REVIEW_TOPICS:
                self.events.unsubscribe(topic, self._on_review)
        self._subscribed = False

    # -- rendering ---------------------------------------------------------
    def _answerable(self, channel: str | None = None) -> bool:
        """Whether this channel can carry a real decision.

        An explicitly configured operator-remote target is answerable unless
        the operator set notify-only. A send-only / notifier-blind target is
        never answerable, so it gets copy with no buttons. Configuration alone
        cannot make an incapable surface answerable.
        """
        if self.notify_only is not None:
            configured = not self.notify_only
        else:
            cfg = self.config
            if cfg is None:
                return False
            mode = str(getattr(cfg, "mode", "answerable") or "answerable").strip().lower()
            enabled = bool(getattr(cfg, "answerable", True))
            configured = enabled and mode != "notify_only"
        if not configured:
            return False
        if channel is None:
            return True
        caps = surface_capabilities(channel)
        return bool(caps.can_present_card and caps.can_wait_for_decision and caps.full_text)

    def _message(self, payload: dict[str, Any], *, channel: str | None = None) -> str:
        kind = str(payload.get("kind") or KIND_COMMAND)
        if is_schedule_kind(kind):
            return self._schedule_message(payload, answerable=self._answerable(channel))
        return self._command_message(payload, answerable=self._answerable(channel))

    def _schedule_message(self, payload: dict[str, Any], *, answerable: bool = True) -> str:
        """Full literal schedule copy. Never truncated, never re-interpreted."""
        kind = str(payload.get("kind") or "schedule_create")
        config = kind_config(kind)
        title = str(payload.get("title") or config.header)
        body = str(payload.get("body") or payload.get("command") or "")
        deadline = str(payload.get("deadline") or "").strip()
        approval_id = str(payload.get("approval_id") or "?")
        lines = [title]
        if body:
            lines.append(body)
        if deadline:
            lines += ["", deadline]
        lines.append(f"id: {approval_id}")
        if answerable:
            lines += ["", "Tap a button below, or review it in the LEO app."]
        else:
            lines += [
                "",
                "Notification only — review and decide in the LEO app or TUI. "
                "This message cannot approve anything.",
            ]
        return "\n".join(lines)

    def _command_body(self, payload: dict[str, Any]) -> list[str]:
        """The decision-relevant part of a command approval, in plain English.

        What LEO wants to do, why it needs a human, and when the offer lapses.
        The raw command, the absolute workspace path and the long id stay in
        the LEO app, TUI and audit log; an answerable channel's keyboard
        already carries the id in its callback data.
        """
        risk = str(payload.get("risk") or "").strip().lower()
        reason = _bounded_reason(payload)
        timeout = int(getattr(self.settings.security, "approval_timeout_seconds", 900))
        minutes = max(1, timeout // 60)
        lines = [APPROVAL_PREFIX, "", _friendly_what(payload, include_reason=False)]
        preview = " ".join(str(payload.get("content_preview") or "").split())[:300]
        if preview:
            lines += ["", f"Note: {preview}"]
        shown = _command_shown(payload)
        if shown:
            lines += ["", f"Command: {shown}"]
        if reason:
            lines += ["", f"Why: {reason}"]
        lines.append(command_risk_line(risk))
        lines.append(f"Expires in {minutes} min.")
        return lines

    def _command_message(
        self,
        payload: dict[str, Any],
        *,
        answerable: bool = True,
    ) -> str:
        """Plain-English command approval, for every messaging channel.

        A phone bubble is read at a glance, so it carries a sentence and a
        deadline rather than a log dump. When the channel cannot answer, the
        id stays: typing ``leo approval approve <id>`` is then the only way
        to decide.
        """
        if (answerable and payload.get("action") == "slash.update"
                and payload.get("command") == "/update apply" and payload.get("origin_channel") == "telegram"):
            return (
                "🐶 Update LEO?\n\n"
                "LEO will install the update and restart. "
                "You may lose connection briefly."
            )
        lines = self._command_body(payload)
        if answerable:
            lines += ["", "Tap a button below to decide."]
        else:
            approval_id = str(payload.get("approval_id") or "?")
            lines += [
                "",
                "This channel cannot answer it. Decide in the LEO app, or run:",
                f"leo approval approve {approval_id}",
                f"leo approval deny {approval_id}",
            ]
        return "\n".join(lines)

    @staticmethod
    def _expired_message(payload: dict[str, Any]) -> str:
        """Say what was waiting, and that nothing was decided or executed."""
        risk = str(payload.get("risk") or "").strip().lower()
        reason = _bounded_reason(payload)
        lines = [
            "⏰ Approval expired — no decision was made",
            "",
            _friendly_what(payload, include_reason=False),
        ]
        preview = " ".join(str(payload.get("content_preview") or "").split())[:300]
        if preview:
            lines += ["", f"Note: {preview}"]
        if reason:
            lines += ["", f"Why: {reason}"]
        lines.append(command_risk_line(risk))
        lines += [
            "",
            "The action was not run. Ask for it again to get a fresh card.",
        ]
        return "\n".join(lines)

    async def _on_expired(self, event: Event) -> None:
        """Announce a timed-out card; this handler never resolves anything."""
        import json

        from .. import db  # local import: the notifier is imported before db

        resolved = self._resolved()
        if resolved is None:
            return
        operator_channel, operator_target = resolved
        payload = event.payload if isinstance(event.payload, dict) else {}
        text = self._expired_message(payload)
        origin_channel = str(payload.get("origin_channel") or "").strip()
        origin_target = str(payload.get("origin_target") or "").strip()
        origin_thread = str(payload.get("origin_thread_id") or "") or None
        approval_id = str(payload.get("approval_id") or "")
        # A card that never reached the origin (the notifier fell back to the
        # operator DM) must not get an expiry notice there: that chat would be
        # told about a card it never saw. Delivered address and presentation
        # are the facts, not the proposal's origin. When neither is known the
        # delivery is unknown, so only the operator is told. (Presented
        # surface is channel-level: a same-channel different-target case is
        # not distinguished here; the delivered_target below is target-level.)
        telegram_message = ""
        delivered_target = ""
        presented_surface = ""
        if approval_id:
            try:
                row = await db.fetchone(
                    "SELECT metadata, shown_at, presented_surface FROM approvals WHERE id=?",
                    (approval_id,),
                )
            except Exception:  # noqa: BLE001 - a lookup must not stop the notice
                row = None
            if row is not None:
                try:
                    metadata = json.loads(row["metadata"] or "{}")
                except (TypeError, ValueError):
                    metadata = {}
                if isinstance(metadata, Mapping):
                    delivered_target = str(metadata.get("delivered_target") or "").strip()
                    if metadata.get("telegram_card_target") == origin_target:
                        telegram_message = str(metadata.get("telegram_card_message") or "")
                presented_surface = str(row["presented_surface"] or "") if row["shown_at"] else ""
        origin_landed = bool(origin_channel and origin_target) and (
            delivered_target == origin_target
            or (presented_surface and presented_surface == origin_channel)
        )
        destinations: list[tuple[str, str, str | None]] = []
        if origin_landed:
            # The chat that saw the ask should also see that it lapsed, even
            # when it cannot carry buttons.
            destinations.append((origin_channel, origin_target, origin_thread))
        if (operator_channel, operator_target) not in {
            (item[0], item[1]) for item in destinations
        }:
            destinations.append((operator_channel, operator_target, None))
        for channel, target, thread_id in destinations:
            try:
                adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
                if channel == "telegram" and target == origin_target and telegram_message:
                    try:
                        from .approval_cards import card_from_row, schedule_terminal_text

                        stored = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
                        if stored and stored["status"] == "expired":
                            card = card_from_row(stored)
                            terminal = schedule_terminal_text(card, status="expired", telegram=True)
                            if self._fits_card(channel, adapter, terminal) and await adapter.edit_message_text(
                                target, telegram_message, terminal, {"inline_keyboard": []},
                                plain_text=True, thread_id=thread_id,
                            ):
                                continue
                    except Exception:  # best effort, fall back to the expiry notice
                        _LOG.warning("Could not update expired Telegram approval")
                await self._send_notice(
                    adapter, target, text, None,
                    plain=(channel == "telegram"), thread_id=thread_id,
                )
                self._sent += 1
            except Exception as exc:  # noqa: BLE001 - an announcement must never break a turn
                self._failed += 1
                _LOG.warning("approval expiry notice failed", extra={
                    "channel": channel,
                    "approval_id": payload.get("approval_id"),
                    "error": str(exc),
                })

    # -- handler -----------------------------------------------------------
    async def _card_presented(self, approval_id: str) -> bool:
        """True only when a full card reached a capable surface (shown_at)."""
        if not approval_id:
            return False
        from .. import db  # local import: the notifier loads before db

        try:
            row = await db.fetchone(
                "SELECT shown_at FROM approvals WHERE id=?", (approval_id,)
            )
        except Exception:  # noqa: BLE001 - a lookup must not stop a notification
            return False
        return row is not None and bool(row["shown_at"])

    async def _still_actionable(self, approval_id: str) -> bool:
        """True only while the approval is pending and inside its own timeout.

        Announcements can be replayed (a retry, a re-emitted event, an operator
        sweeping old rows). Pushing a decision the human can no longer make trains
        them to ignore the ones they can.
        """
        from .. import db  # local import: the notifier is imported before db is initialised

        try:
            row = await db.fetchone(
                "SELECT status, created_at, kind, expires_at FROM approvals WHERE id=?",
                (approval_id,),
            )
        except Exception:  # noqa: BLE001 - a lookup must not stop a real notification
            return True
        if row is None:
            return False
        if str(row["status"]) != "pending":
            return False
        if is_schedule_kind(row["kind"]):
            # A schedule card has its own deadline (min of the timeout and the
            # first run it showed). Never announce one that already passed.
            expires = str(row["expires_at"] or "").strip()
            if expires:
                try:
                    deadline = datetime.fromisoformat(expires)
                    if deadline.tzinfo is None:
                        return True
                    return datetime.now(deadline.tzinfo) < deadline
                except (TypeError, ValueError):
                    return True
            return True
        timeout = float(getattr(self.settings.security, "approval_timeout_seconds", 900))
        try:
            created = datetime.fromisoformat(str(row["created_at"]))
            age = (datetime.now(created.tzinfo) - created).total_seconds()
        except (TypeError, ValueError):
            return True
        return age <= timeout

    @staticmethod
    def _accepts_plain(send: Any) -> bool:
        try:
            params = inspect.signature(send).parameters
        except (TypeError, ValueError):
            return False
        return "plain_text" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    def _fits_card(self, channel: str, adapter: Any, text: str) -> bool:
        """Whether this channel can present the *whole* literal card body."""
        caps = SURFACE_CAPABILITIES.get(channel, INCAPABLE_SURFACE)
        if caps.max_card_chars is not None and len(text) > caps.max_card_chars:
            return False
        if not caps.full_text and not AdapterCapabilities.for_adapter(adapter).full_text:
            return False
        try:
            chunks = split_plain_text(str(text), TELEGRAM_MAX_CHARS, MAX_MESSAGE_CHUNKS)
        except MessagingError:
            return False
        return bool(chunks) and "".join(chunks) == text

    async def _send_approval_poll(
        self, adapter: Any, target: str, payload: dict[str, Any],
    ) -> None:
        """Send the tappable Approve/Deny poll after a WhatsApp origin notice.

        Best-effort: the plain-text notice already reached the chat, so a
        poll failure only loses the tap — the operator can still reply
        APPROVE <id> / DENY <id> in text. The poll message id is recorded in
        the approval's metadata so the serve loop maps a vote back to it."""
        send_poll = getattr(adapter, "send_poll", None)
        if not callable(send_poll):
            return
        approval_id = str(payload.get("approval_id") or "")
        if not approval_id:
            return
        question = _poll_question(payload)
        if len(question) > 255:
            question = question[:254] + "?"
        try:
            result = await send_poll(target, question, ["Approve", "Deny"])
            poll_id = str(result.get("message_id") or result.get("id") or "")
            if not poll_id:
                return
            from .. import db  # local import: db is initialised after this module loads

            await db.execute(
                "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
                "'$.poll_message_id',?) WHERE id=?",
                (poll_id, approval_id),
            )
        except Exception as exc:  # noqa: BLE001 - the text notice already landed
            _LOG.warning(
                "approval poll failed",
                extra={"approval_id": approval_id, "error": str(exc)},
            )

    async def _send_notice(
        self, adapter: Any, target: str, text: str,
        keyboard: dict[str, Any] | None, *, plain: bool,
        thread_id: str | None = None,
    ) -> None:
        """Send once, with literal text on adapters that support it."""
        extra: dict[str, Any] = {}
        if keyboard is not None:
            extra["reply_markup"] = keyboard
        if thread_id not in (None, ""):
            # A forum topic is part of the destination: a card sent without
            # its thread lands in the group root, away from the conversation
            # that asked for the decision.
            extra["thread_id"] = str(thread_id)
        if plain and self._accepts_plain(adapter.send):
            extra["plain_text"] = True
        try:
            await adapter.send(target, text, **extra)
        except TypeError:
            if not extra:
                raise
            await adapter.send(target, text)
            _LOG.info(
                "approval notification sent without a keyboard",
                extra={"target_kind": type(target).__name__},
            )

    async def _record_delivery(
        self, approval_id: str, channel: str, target: str | None,
    ) -> None:
        """Persist the chat that actually received the schedule card.

        A fallback or replay card can legitimately land somewhere other than
        the origin chat; the tap binding needs that address to accept a
        decision where the human actually saw it.
        """
        if not approval_id or not target:
            return
        from .. import db  # local import: the notifier is imported before db

        try:
            await db.execute(
                "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
                "'$.delivered_channel',?,'$.delivered_target',?) WHERE id=?",
                (str(channel), str(target), str(approval_id)),
            )
        except Exception as exc:  # noqa: BLE001 - routing bookkeeping is best effort
            _LOG.warning(
                "approval delivery record failed",
                extra={"approval_id": approval_id, "error": str(exc)},
            )

    def _plaintext_approval_message(self, payload: dict[str, Any]) -> str:
        """The approval as plain English, not a log line.

        WhatsApp cannot render a button card, so the origin chat gets the
        approval itself. The poll that follows is the decision, so this
        message only needs to say what LEO wants to do and why it is risky —
        the raw command and the long id move out of the way. The id stays as
        one compact line at the end, so the text reply still works if the
        poll ever fails to send.
        """
        approval_id = str(payload.get("approval_id") or "?")
        lines = self._command_body(payload)
        lines += [
            "",
            "Tap Approve or Deny in the poll below.",
            f"Or reply: APPROVE {approval_id} / DENY {approval_id}",
        ]
        return "\n".join(lines)

    def _schedule_origin_notice(self, payload: dict[str, Any]) -> str:
        """A non-decision line for a chat that cannot carry the consent card."""
        approval_id = str(payload.get("approval_id") or "?")
        return "\n".join([
            "⏰ A schedule job is waiting for consent.",
            f"id: {approval_id}",
            "This chat cannot decide it. Open it in the LEO app or TUI.",
        ])

    def _destination_for(
        self, payload: dict[str, Any], operator_channel: str, operator_target: str,
    ) -> tuple[str, str, tuple[str, str, str] | None]:
        """Where a command approval is asked, and what the origin is told.

        The card goes to the chat the work started in when that chat can carry
        a decision (a button tap the resolver can answer). Otherwise it goes
        to the configured operator channel. A WhatsApp origin cannot render a
        card, but it can answer in plain text, so it gets the full approval
        with APPROVE/DENY reply steps instead of a pointer to Telegram. Any
        other unanswerable origin gets a short notice. A turn with no origin,
        or an origin that names no target, is the old behaviour: operator
        channel only.
        """
        origin_channel = str(payload.get("origin_channel") or "").strip()
        origin_target = str(payload.get("origin_target") or "").strip()
        if not origin_channel or not origin_target:
            return operator_channel, operator_target, None
        if self._answerable(origin_channel):
            return origin_channel, origin_target, None
        if origin_channel == operator_channel:
            return operator_channel, origin_target, None
        approval_id = str(payload.get("approval_id") or "?")
        if origin_channel == "whatsapp_web":
            notice = self._plaintext_approval_message(payload)
        else:
            notice = "\n".join([
                "Approval needed — I can't show the buttons here.",
                f"id: {approval_id}",
                f"Answer it on {operator_channel}.",
            ])
        return operator_channel, operator_target, (origin_channel, origin_target, notice)

    async def _on_requested(self, event: Event) -> None:
        resolved = self._resolved()
        if resolved is None:
            self._skipped += 1
            return
        operator_channel, operator_target = resolved
        payload = event.payload if isinstance(event.payload, dict) else {}
        if not await self._still_actionable(str(payload.get("approval_id") or "")):
            self._skipped += 1
            _LOG.info("approval notification skipped: no longer actionable", extra={
                "channel": operator_channel, "approval_id": payload.get("approval_id")})
            return
        kind = str(payload.get("kind") or KIND_COMMAND)
        is_schedule = is_schedule_kind(kind)
        # Every kind routes the same way now: the chat the work started in
        # when it can carry a decision, else the operator channel. Schedule
        # cards used to be pinned to the operator target, so a job proposed
        # inside a group topic asked for consent somewhere else entirely.
        origin_channel = str(payload.get("origin_channel") or "").strip()
        origin_target = str(payload.get("origin_target") or "").strip()
        flow_presents = bool(
            is_schedule_kind(kind)
            and payload.get("present_on_origin")
            and origin_channel
            and origin_target
            and self._answerable(origin_channel)
        )
        # The request event runs before the transport. Let a live presenter
        # own this destination and use its failure event for the fallback.
        same_chat = (
            flow_presents and origin_channel == operator_channel == "telegram"
            and origin_target == str(operator_target)
            and not payload.get("origin_thread_id")
        )
        if event.topic == "approval.presentation_failed":
            if not same_chat:
                return
        elif same_chat and current_card_presenter() is not None:
            return
        announcement_to_operator = False
        if flow_presents:
            # The live turn's flow presenter already sends the full tappable
            # card to the origin chat. A second, buttonless copy there would
            # bury the operator's announcement, so this event announces to the
            # operator instead when the destinations differ or delivery failed.
            channel, target, origin_notice = operator_channel, operator_target, None
            announcement_to_operator = True
        else:
            channel, target, origin_notice = self._destination_for(
                payload, operator_channel, operator_target
            )
            if is_schedule and origin_notice is not None:
                # A schedule decision needs the frozen card and the shared
                # requester/operator binding. WhatsApp's plain-text approval
                # and Approve/Deny poll have no such binding, so the origin
                # gets an informational line only — never a vote invitation.
                notice_channel, notice_target, _ignored = origin_notice
                origin_notice = (
                    notice_channel, notice_target,
                    self._schedule_origin_notice(payload),
                )
        # A forum thread belongs to the origin chat. Sending it with an
        # operator-DM destination makes Telegram reject the message with
        # "message thread not found", which used to drop the announcement
        # entirely. Only carry the thread when the destination IS the origin.
        destination_thread = None
        if (
            not announcement_to_operator
            and origin_target
            and str(channel) == origin_channel
            and str(target) == origin_target
        ):
            destination_thread = str(payload.get("origin_thread_id") or "") or None
        answerable = self._answerable(channel)
        if is_schedule_kind(kind):
            # A schedule decision is only valid once the full card reached a
            # capable surface (shown_at). An announcement of a card that was
            # never presented must carry no decision buttons: taps would be
            # refused by the resolver anyway.
            answerable = answerable and await self._card_presented(
                str(payload.get("approval_id") or "")
            )
            text = self._schedule_message(payload, answerable=answerable)
        else:
            text = self._message(payload, channel=channel)
        keyboard: dict[str, Any] | None = None
        delivered_channel: str | None = None
        delivered_target: str | None = None
        try:
            adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
            action = str(payload.get("action") or "")
            if is_schedule_kind(kind):
                choices = [
                    str(item) for item in (payload.get("choices") or [])
                    if str(item).strip()
                ] or list(choices_for_kind(kind))
                labels = [str(item) for item in (payload.get("choice_labels") or [])]
                approval_id = str(payload.get("approval_id") or "")
                plain = channel == "telegram"
                fits = not plain or self._fits_card(channel, adapter, text)
                deny_only = bool(payload.get("deny_only")) or not fits
                if not fits and not payload.get("deny_only"):
                    marked = await mark_card_deny_only(
                        approval_id, reason="full card body does not fit this channel"
                    )
                    if marked is not None:
                        payload = {**payload, "deny_only": True}
                if not fits:
                    # Keep the full text in the frozen card/dashboard only. This
                    # message says plainly what the operator can still do.
                    text = "\n".join([
                        str(payload.get("title") or "⏰ Schedule approval"),
                        f"id: {approval_id}",
                        "The full approval text is in the LEO dashboard. "
                        "This channel can only deny it.",
                    ])
                keyboard = (
                    build_schedule_keyboard(
                        approval_id,
                        approval_kind=kind,
                        choices=choices,
                        choice_labels=labels,
                        deny_only=deny_only,
                    )
                    if answerable
                    else None
                )
            else:
                keyboard = build_keyboard(
                    str(payload.get("approval_id") or ""),
                    action,
                    # Path approvals scope Always by resource; shell/terminal
                    # scope it by the exact arguments digest. Either must be present.
                    resource=payload.get("resource"),
                    arguments_digest=payload.get("arguments_digest"),
                    trust_days=float(
                        getattr(self.settings.security, "workspace_trust_days", 30) or 30
                    ),
                    # A HIGH classifier reason cannot be covered by any grant,
                    # including the exact-command one. Do not offer buttons that
                    # would be refused on tap.
                    allow_command_grant=delegation_allowed(
                        action, payload.get("risk_trustable")
                    ),
                    allow_workspace_trust=delegation_allowed(
                        action, payload.get("risk_trustable")
                    ),
                    # manual mode ignores grants, so offering trust buttons there
                    # would promise something the resolver will not honor.
                    include_session=(
                        getattr(self.settings.security, "approval_mode", "smart")
                        == "smart"
                    ),
                )
            await self._send_notice(
                adapter, target, text, keyboard,
                # The copy is deliberately literal English on Telegram: no
                # Markdown interpretation of a classifier reason, and the
                # lossless splitter for a long one.
                plain=(channel == "telegram"),
                thread_id=destination_thread,
            )
            delivered_channel, delivered_target = channel, target
        except Exception as exc:  # noqa: BLE001 - never break the requesting call
            if delivered_channel is not None:
                # The card already went out; a late exception must not make us
                # post a second copy to the operator.
                _LOG.warning(
                    "approval delivered before a late failure",
                    extra={
                        "channel": delivered_channel,
                        "approval_id": payload.get("approval_id"),
                        "error": str(exc),
                    },
                )
            elif (channel, target) != (operator_channel, operator_target):
                # The origin chat is the right place to ask, but a bot that was
                # removed from the group (or a dead topic) can no longer reach
                # it. Falling back to the operator channel keeps the job
                # visible; without this the approval silently reached nobody.
                _LOG.warning(
                    "approval origin delivery failed; falling back to operator",
                    extra={
                        "channel": channel,
                        "approval_id": payload.get("approval_id"),
                        "error": str(exc),
                    },
                )
                try:
                    fallback = self.gateway._adapter(operator_channel)  # noqa: SLF001
                    await self._send_notice(
                        fallback, operator_target, text, keyboard,
                        plain=(operator_channel == "telegram"),
                        thread_id=None,
                    )
                    delivered_channel, delivered_target = operator_channel, operator_target
                except Exception as fallback_exc:  # noqa: BLE001 - nothing else to try
                    self._failed += 1
                    _LOG.warning(
                        "approval notification failed",
                        extra={
                            "channel": operator_channel,
                            "approval_id": payload.get("approval_id"),
                            "error": str(fallback_exc),
                        },
                    )
                    return
            else:
                self._failed += 1
                _LOG.warning(
                    "approval notification failed",
                    extra={
                        "channel": channel,
                        "approval_id": payload.get("approval_id"),
                        "error": str(exc),
                    },
                )
                return
        if delivered_channel is not None:
            # Remember the chat that actually received the actionable copy, so
            # a tap back in a fallback DM is bound to the delivered surface
            # rather than only the origin the job was proposed in.
            await self._record_delivery(
                str(payload.get("approval_id") or ""),
                delivered_channel, delivered_target,
            )
        if (
            is_schedule
            and not answerable
            and delivered_channel is not None
            and (delivered_channel, delivered_target)
            != (operator_channel, operator_target)
        ):
            # A buttonless copy in the origin is not a decision surface. Base
            # always told the operator a schedule card was waiting; keep that
            # announcement when the origin copy cannot be acted on.
            try:
                operator_adapter = self.gateway._adapter(operator_channel)  # noqa: SLF001
                await self._send_notice(
                    operator_adapter, operator_target, text, None,
                    plain=(operator_channel == "telegram"), thread_id=None,
                )
            except Exception as exc:  # noqa: BLE001 - best effort, card already sent
                _LOG.warning(
                    "schedule operator announcement failed",
                    extra={
                        "channel": operator_channel,
                        "approval_id": payload.get("approval_id"),
                        "error": str(exc),
                    },
                )
        if origin_notice is not None:
            # The card is delivered; the origin notice is best-effort and must
            # never turn a delivered card into a failed notification.
            notice_channel, notice_target, notice_text = origin_notice
            try:
                notice_adapter = self.gateway._adapter(notice_channel)  # noqa: SLF001 - same package
                await notice_adapter.send(notice_target, notice_text)
            except Exception as exc:  # noqa: BLE001 - the card already reached the operator
                _LOG.warning(
                    "approval origin notice failed",
                    extra={
                        "channel": notice_channel,
                        "approval_id": payload.get("approval_id"),
                        "error": str(exc),
                    },
                )
            else:
                # A WhatsApp origin cannot render a button card, but the
                # Approved/Deny poll is a decision surface with no
                # requester/operator binding. Schedule consent must never use
                # it: the frozen card and the shared tap rule are the only
                # safe decision path.
                if notice_channel == "whatsapp_web" and not is_schedule:
                    await self._send_approval_poll(
                        notice_adapter, notice_target, payload,
                    )
        self._sent += 1
        if is_schedule_kind(kind) and self.events is not None:
            # Shell notification path: bounded copy, no buttons, no shown_at.
            # Delivery of this event proves nothing about human attention or
            # answerability; only a real card presentation does that.
            from .approval_cards import card_from_row, schedule_notification_copy
            from .. import db

            approval_id = str(payload.get("approval_id") or "")
            row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (approval_id,))
            try:
                card = card_from_row(row) if row is not None else None
            except ValueError:
                card = None
            if card is not None:
                title, body = schedule_notification_copy(card)
                await self.events.emit(
                    SCHEDULE_NOTIFICATION_TOPIC,
                    approval_id=approval_id,
                    kind=kind,
                    title=title,
                    body=body,
                    notify_only=not answerable,
                    presented=False,
                )
        _LOG.info(
            "approval notification sent",
            extra={"channel": channel, "approval_id": payload.get("approval_id")},
        )

    # -- review announcements ----------------------------------------------
    async def _review_thread(self, payload: dict[str, Any]) -> str:
        """Topic of the conversation a review report belongs to.

        The review runs after the turn, so the live turn context is gone; the
        conversation row still knows the channel and subject. A subject of the
        form ``chat:topic:<id>`` (a Telegram forum topic) carries the thread.
        """
        conversation_id = str(payload.get("conversation_id") or "").strip()
        if not conversation_id:
            return ""
        try:
            row = await db.fetchone(
                "SELECT subject FROM conversations WHERE id=?", (conversation_id,)
            )
        except Exception:  # noqa: BLE001 - routing detail, never break the review
            return ""
        subject = str((row["subject"] if row is not None else "") or "")
        marker = ":topic:"
        return subject.split(marker, 1)[1].strip() if marker in subject else ""

    @staticmethod
    def _review_message(payload: dict[str, Any]) -> str | None:
        """One short notice for a finished background pass, or None to stay quiet.

        Silence is the default: a review that changed no skill is not news, and
        an announcement for every turn would train the operator to ignore the
        ones that matter. Applied creations, staged writes and failures are news.
        """
        status = str(payload.get("status") or "").strip().lower()
        mode = str(payload.get("mode") or "review").strip().lower()
        label = "learn" if mode == "learn" else "review"
        if status == "failed":
            error = " ".join(str(payload.get("error") or "").split())[:200]
            lines = [REVIEW_FAILED_PREFIX, f"pass: {label}"]
            if error:
                lines.append(f"error: {error}")
            lines.append("nothing was written; the artifact names the cause")
            return "\n".join(lines)
        created = [
            item for item in (payload.get("created") or [])
            if isinstance(item, Mapping) and item.get("skill")
        ]
        changed = [
            item for item in (payload.get("changed") or [])
            if isinstance(item, Mapping) and item.get("skill")
        ]
        staged = [
            item for item in (payload.get("staged") or [])
            if isinstance(item, Mapping) and item.get("skill")
        ]
        if not created and not changed and not staged:
            # A capped pass that changed nothing is journal news, not chat
            # news. The engine logs the reason; the operator is not interrupted.
            return None
        if created:
            lines = [REVIEW_CREATED_PREFIX]
        elif staged:
            lines = [REVIEW_STAGED_PREFIX]
        else:
            lines = [REVIEW_UPDATED_PREFIX]
        for item in created[:MAX_NAMED_CREATED]:
            skill = display_name(str(item.get("skill") or "?"))
            category = " ".join(str(item.get("category") or "uncategorized").split())[:64]
            description = " ".join(str(item.get("description") or "").split())[:160]
            lines.append(f"{skill} [{category}]")
            if description:
                lines.append(description)
        remaining_created = len(created) - min(len(created), MAX_NAMED_CREATED)
        if remaining_created > 0:
            lines.append(f"+{remaining_created} more created")
        if changed:
            if created or staged:
                lines.append(REVIEW_UPDATED_PREFIX)
            for item in changed[:MAX_NAMED_CREATED]:
                skill = display_name(str(item.get("skill") or "?"))
                action = str(item.get("action") or "updated").strip().lower()
                description = " ".join(str(item.get("description") or "").split())[:160]
                lines.append(f"{skill} — {action}")
                if description:
                    lines.append(description)
        if staged:
            if created:
                lines.append(REVIEW_STAGED_PREFIX)
            for item in staged[:MAX_NAMED_STAGED]:
                skill = display_name(str(item.get("skill") or "?"))
                action = str(item.get("action") or "write").strip().lower()
                category = " ".join(str(item.get("category") or "").split())[:64]
                description = " ".join(str(item.get("description") or "").split())[:160]
                detail = f"{action}: {skill}"
                if category:
                    detail += f" [{category}]"
                lines.append(f"{detail} ({item.get('proposal_id')})")
                if description:
                    lines.append(description)
            remaining = len(staged) - len(staged[:MAX_NAMED_STAGED])
            if remaining > 0:
                lines.append(f"+{remaining} more")
            lines += [
                "not applied yet. review and apply with:",
                "/skills pending",
                f"/skills approve {staged[0].get('proposal_id')}",
            ]
        if bool(payload.get("budget_exhausted")):
            lines.append("The review stopped early; the change above was applied.")
        return "\n".join(lines)

    async def _on_review(self, event: Event) -> None:
        resolved = self._resolved()
        if resolved is None:
            self._skipped += 1
            return
        channel, target = resolved
        payload = event.payload if isinstance(event.payload, dict) else {}
        text = self._review_message(payload)
        if text is None:
            self._skipped += 1
            return
        try:
            adapter = self.gateway._adapter(channel)  # noqa: SLF001 - same package
            # Skill ids are slugs. Telegram's Markdown would eat the underscores
            # and the line would read "installscriptdiagnosis", so the notice is
            # carried as literal text on adapters that support it.
            thread = await self._review_thread(payload)
            thread_kwargs = {"thread_id": thread} if thread else {}
            if self._accepts_plain(adapter.send):
                await adapter.send(target, text, plain_text=True, **thread_kwargs)
            else:
                await adapter.send(target, text, **thread_kwargs)
        except Exception as exc:  # noqa: BLE001 - never break the review
            self._failed += 1
            _LOG.warning(
                "review notification failed",
                extra={
                    "channel": channel,
                    "review_id": payload.get("review_id"),
                    "error": str(exc),
                },
            )
            return
        self._sent += 1
        _LOG.info(
            "review notification sent",
            extra={
                "channel": channel,
                "review_id": payload.get("review_id"),
                "status": payload.get("status"),
            },
        )

    def stats(self) -> dict[str, int | bool]:
        return {
            "subscribed": self._subscribed,
            "notify_only": not self._answerable(),
            "sent": self._sent,
            "failed": self._failed,
            "skipped": self._skipped,
        }


__all__ = [
    "ApprovalNotifier",
    "EXPIRED_TOPIC",
    "REQUESTED_TOPIC",
    "SCHEDULE_NOTIFICATION_TOPIC",
    "REVIEW_TOPICS",
]
