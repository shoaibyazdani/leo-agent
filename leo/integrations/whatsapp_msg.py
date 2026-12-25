"""Run the linked WhatsApp session as a LEO chat surface.

This is the message loop behind ``leo whatsapp serve``. It reuses the pinned,
hardened device-link bridge: inbound text arrives over the authenticated
loopback API, each admitted sender gets a durable LEO conversation, and the
agent's reply is sent back through the same linked session.

Safety posture:

* Fail closed. Without an explicit ``--allow`` number (or an explicit
  ``--allow-all``) nothing is answered at all.
* Only direct chats are answered by default; groups need ``--groups``.
* Messages from the linked account itself are filtered by the bridge.
* Message text is untrusted external content and is handled by the normal LEO
  turn (including its high-risk approval gates). This module never executes
  instructions found in a message.
* Outbound text is split to the bridge's 2000-character bound.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Callable

from ..config import Settings
from ..core import LeoApp
from ..security.approval_cards import is_schedule_kind, schedule_decider_refusal
from . import inbound
from .messaging import MessagingAdapter
from .whatsapp_bridge import BridgeConfig, BridgeError, BridgeTimeout, WhatsAppBridgeManager
from .whatsapp_link import CONNECTED, LinkUnavailable, bridge_status, ensure_ready

CHANNEL = "whatsapp_web"
MAX_REPLY_CHARS = 1900
POLL_TIMEOUT = 5.0
CONNECT_TIMEOUT = 60.0


@dataclass
class MessageServeResult:
    state: str
    replied: int = 0
    ignored: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.state == CONNECTED,
            "state": self.state,
            "replied": self.replied,
            "ignored": self.ignored,
            "failed": self.failed,
        }


def _digits(value: str) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _sender_key(jid: str) -> str:
    # Drop the device suffix (``123:7@s.whatsapp.net``) and any domain.
    local = str(jid or "").split("@", 1)[0].split(":", 1)[0]
    return local


def _is_pn(jid: Any) -> bool:
    return isinstance(jid, str) and jid.endswith("@s.whatsapp.net")


def _prefer_pn(primary: Any, alt: Any) -> str:
    """Prefer the phone-number JID over a privacy LID when both are supplied."""
    if _is_pn(primary):
        return str(primary)
    if _is_pn(alt):
        return str(alt)
    return str(primary or alt or "")


class _TypingKeepalive:
    """Re-publish WhatsApp "typing…" for one chat while a turn is running.

    The composing state expires after a few seconds on the recipient side, so a
    single call is not enough for a slow model turn. Presence is cosmetic: every
    failure here is swallowed so a broken presence call can never break a reply.
    """

    INTERVAL_SECONDS = 4.0

    def __init__(self, manager: Any, owner: str, auth: str, jid: str) -> None:
        self._manager = manager
        self._owner = owner
        self._auth = auth
        self._jid = jid
        self._task: asyncio.Task[None] | None = None

    async def _send(self, state: str) -> None:
        try:
            await self._manager.typing(
                owner_id=self._owner, to=self._jid, state=state, auth=self._auth,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.INTERVAL_SECONDS)
            await self._send("composing")

    async def start(self) -> None:
        await self._send("composing")
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._send("paused")


def missing_model_env(app: LeoApp) -> list[str]:
    """Environment names the default provider declares but the process lacks.

    A linked WhatsApp session does not imply a working model. The runner still
    starts (so the owner can fix the environment), but it says up front which
    names are unset instead of only failing on the first inbound message.
    """
    providers = getattr(getattr(app, "settings", None), "models", None)
    default = getattr(providers, "default", None)
    provider = (getattr(providers, "providers", None) or {}).get(default)
    if provider is None:
        return []
    names = [provider.api_key_env, *(provider.extra_header_env or {}).values()]
    return [name for name in dict.fromkeys(names) if name and not os.getenv(name)]


def _media_prompt(stored: dict[str, Any], media: dict[str, Any]) -> str:
    """The text a media-only message carries into the turn."""
    kind = str(media.get("kind") or "file")
    name = stored.get("name") or "this file"
    size = int(stored.get("size") or 0)
    if kind == "image":
        return f"[The user sent a photo: {name}, {size} bytes. It is attached.]"
    if kind == "document":
        return f"[The user sent a document: {name}, {size} bytes. It is attached.]"
    if kind == "video":
        return f"[The user sent a video: {name}, {size} bytes. It is attached.]"
    return f"[The user sent a {kind}: {name}, {size} bytes. It is attached.]"


async def _store_inbound_media(
    app: Any,
    manager: Any,
    message: dict[str, Any],
    owner: str,
    auth: str | None,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch one inbound media descriptor and store it as an attachment.

    Returns ``(stored, failure_note)``. A media the store refuses (an
    unsupported mime, an oversized payload) yields a note rather than an
    exception so the rest of the turn still happens.
    """
    media = message.get("media")
    if not isinstance(media, dict):
        return None, ""
    media_id = media.get("id")
    message_id = message.get("id")
    if not isinstance(media_id, str) or not isinstance(message_id, str):
        return None, ""
    raw, mime = await manager.download(
        owner_id=owner, media_id=media_id, message_id=message_id, auth=auth,
    )
    # The descriptor's own mime was already validated against the bridge schema.
    # Prefer it when the download response carried no usable type, otherwise the
    # attachment store rejects a valid photo as "application/octet-stream".
    descriptor_mime = media.get("mime")
    if (
        isinstance(descriptor_mime, str)
        and descriptor_mime
        and (not mime or mime == "application/octet-stream")
    ):
        mime = descriptor_mime
    name = str(media.get("name") or "").strip()
    if not name:
        extension = {
            "image/png": "png", "image/jpeg": "jpg", "image/webp": "webp",
            "image/gif": "gif", "application/pdf": "pdf", "audio/ogg": "ogg",
            "audio/mpeg": "mp3", "text/plain": "txt", "video/mp4": "mp4",
            "video/quicktime": "mov", "video/webm": "webm", "video/3gpp": "3gp",
        }.get(mime, "bin")
        name = f"whatsapp-{media.get('kind') or 'file'}.{extension}"
    try:
        stored = await app.attachments.save(
            name,
            mime,
            base64.b64encode(raw).decode("ascii"),
            conversation_id=f"wa-web:{message_id}",
        )
    except Exception as exc:
        return None, str(getattr(exc, "code", "") or type(exc).__name__)
    return stored, ""


def split_text(text: str, limit: int = MAX_REPLY_CHARS) -> list[str]:
    """Split a reply into bridge-sized chunks, preferring paragraph breaks."""
    text = str(text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = text.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunk = text[:cut].strip()
        if chunk:
            chunks.append(chunk)
        text = text[cut:].strip()
    if text:
        chunks.append(text)
    return chunks


class WhatsAppWebAdapter(MessagingAdapter):
    """Send through the linked Baileys session, under the ``whatsapp_web`` name.

    The gateway only knows ``whatsapp`` (the Cloud API adapter), but the serve
    loop's channel is ``whatsapp_web``. Without an adapter under that name the
    approval notifier's origin notice fails with "no adapter registered" and
    WhatsApp hears nothing — the card lands on Telegram and the chat that
    raised the approval gets no word at all. This adapter wraps the bridge
    manager the serve loop already owns, so a plain-text approval can reach
    the chat it started in. It carries no credentials of its own: the bridge
    session is the transport.
    """

    channel = "whatsapp_web"
    credential_env: tuple[str, ...] = ()
    verification_env: tuple[str, ...] = ()
    supports_webhook = False
    supports_polling = False

    def __init__(
        self,
        *,
        manager: WhatsAppBridgeManager,
        owner_id: str,
        auth: str | None = None,
    ) -> None:
        super().__init__(require_verification=False)
        self._manager = manager
        self._owner_id = owner_id
        self._auth = auth

    @staticmethod
    def _to_jid(target: str) -> str:
        """A bare sender key is not a JID; the bridge requires an @domain."""
        target = str(target or "").strip()
        if "@" in target:
            return target
        digits = _digits(target)
        if not digits:
            raise BridgeError("Invalid WhatsApp target.", code="invalid_target")
        # The serve loop passes the full JID, so this is only a fallback for
        # approvals raised before that change. A LID is a long opaque id; a
        # phone number is shorter.
        domain = "lid" if len(digits) >= 15 else "s.whatsapp.net"
        return f"{digits}@{domain}"

    async def send(self, target: str, text: str, **kwargs: Any) -> dict[str, Any]:
        jid = self._to_jid(target)
        last: dict[str, Any] = {}
        for chunk in split_text(text):
            last = await self._manager.send(
                owner_id=self._owner_id, to=jid, text=chunk, auth=self._auth
            )
        if last:
            # The bridge answers with ``id``; callers (the progress reporter)
            # track a sent message by ``message_id``.
            last = {**last, "message_id": last.get("id") or last.get("message_id") or ""}
        return last or {"to": jid, "text": "", "message_id": ""}

    async def send_poll(
        self, target: str, question: str, options: list[str],
    ) -> dict[str, Any]:
        """Send a poll — the tappable approval card on a personal account.
        Returns the poll message id under ``message_id`` so the caller can
        map a vote back to the approval it decides."""
        jid = self._to_jid(target)
        result = await self._manager.send_poll(
            owner_id=self._owner_id, to=jid, question=question,
            options=list(options), auth=self._auth,
        )
        return {**result, "message_id": result.get("id") or ""}


_APPROVAL_REPLY_RE = re.compile(r"^\s*(APPROVE|DENY)\s+(apr_[A-Za-z0-9]+)\s*$", re.IGNORECASE)


def parse_approval_reply(text: str) -> tuple[bool, str] | None:
    """Parse a plain-text approval reply: ``APPROVE apr_...`` / ``DENY apr_...``.

    Returns (approved, approval_id), or None when the text is not an approval
    reply. The match is anchored so a chat message that merely mentions an
    approval id is never treated as a decision.
    """
    match = _APPROVAL_REPLY_RE.match(str(text or ""))
    if not match:
        return None
    return (match.group(1).upper() == "APPROVE", match.group(2))


async def resolve_whatsapp_approval(
    app: LeoApp,
    *,
    approval_id: str,
    approved: bool,
    sender: str,
    reply_to: str,
) -> str:
    """Resolve a pending approval from a WhatsApp APPROVE/DENY reply.

    Only the operator (an allowlisted sender) reaches this function — the
    serve loop filters by allowlist before it is called. The approval must
    still be pending, and when it records an origin chat it must be this one,
    so a reply in one chat cannot resolve an approval raised in another.
    Returns a short human-readable outcome for the chat.
    """
    from .. import db  # local import: db is initialised after this module loads

    row = await db.fetchone(
        "SELECT metadata, kind, requested_by FROM approvals WHERE id=?",
        (approval_id,),
    )
    if row is None:
        return f"Unknown approval: {approval_id}"
    try:
        origin_target = str((json.loads(row["metadata"] or "{}") or {}).get("origin_target") or "")
    except Exception:  # noqa: BLE001 - a corrupt metadata blob must not end the turn
        origin_target = ""
    if origin_target and origin_target not in {str(reply_to), str(sender)}:
        return f"That approval belongs to another chat — not resolving {approval_id}."
    if is_schedule_kind(row["kind"]):
        # A schedule decision needs the same binding as a button tap. A
        # channel allowlist (or a poll anyone in the chat can vote on) must
        # never let a stranger create, change or remove someone else's job.
        refusal = schedule_decider_refusal(
            requested_by=row["requested_by"],
            metadata=row["metadata"],
            settings=app.settings,
            channel=CHANNEL,
            sender=sender,
            chats=(reply_to, sender),
        )
        if refusal:
            return f"Cannot resolve: {refusal}"
    try:
        decision = await app.permissions.resolve_approval(
            approval_id, approved, resolver=f"whatsapp:{sender}"
        )
    except KeyError:
        return f"Unknown approval: {approval_id}"
    except ValueError as exc:
        return f"Already resolved: {approval_id} ({exc})"
    except PermissionError as exc:
        return f"Cannot resolve: {exc}"
    verdict = "approved" if decision.allowed else "denied"
    return f"{verdict}: {approval_id}"


async def resolve_poll_vote(
    app: LeoApp,
    *,
    poll_id: str,
    option: str,
    sender: str,
    reply_to: str,
) -> str | None:
    """Resolve a pending approval from a WhatsApp poll vote.

    The poll message id maps back to the approval through the
    ``poll_message_id`` the notifier recorded in the approval's metadata
    when it sent the poll. Only the operator (an allowlisted sender) reaches
    this function — the serve loop filters by allowlist before it is called.
    Returns a short human-readable outcome, or None when no pending approval
    carries this poll (not an approval poll: ignore it silently).
    """
    from .. import db  # local import: db is initialised after this module loads

    option = str(option or "").strip()
    if option not in {"Approve", "Deny"}:
        return None
    rows = await db.fetchall(
        "SELECT id, metadata FROM approvals WHERE status='pending'"
    )
    approval_id = ""
    for row in rows:
        try:
            metadata = json.loads(row[1] or "{}") or {}
        except Exception:  # noqa: BLE001 - a corrupt metadata blob is not this poll
            continue
        if str(metadata.get("poll_message_id") or "") == poll_id:
            approval_id = str(row[0])
            break
    if not approval_id:
        return None
    return await resolve_whatsapp_approval(
        app, approval_id=approval_id, approved=(option == "Approve"),
        sender=sender, reply_to=reply_to,
    )


async def run_message_agent(
    owner: str = "owner",
    *,
    allow: list[str] | tuple[str, ...] = (),
    allow_all: bool = False,
    include_groups: bool = False,
    debug: bool = False,
    notify: Callable[[str, Any], None] | None = None,
) -> MessageServeResult:
    """Serve the linked session until cancelled (Ctrl+C) or the link ends."""
    ensure_ready()
    # A dedicated serve process: its shell tool must refuse commands that kill
    # this very listener before the turn can deliver an answer.
    os.environ["LEO_WHATSAPP_SERVE"] = "1"
    if not allow_all and not [_digits(item) for item in allow if _digits(item)]:
        raise LinkUnavailable(
            "Refusing to answer WhatsApp messages without an allowlist. "
            "Pass --allow +15551234567 (repeatable) or --allow-all explicitly."
        )
    if not bridge_status(owner)["linked"]:
        raise LinkUnavailable(
            "No linked WhatsApp session. Run `leo whatsapp link` first, then retry."
        )

    emit = notify or (lambda _kind, _data: None)
    allowed = {_digits(item) for item in allow if _digits(item)}
    app = LeoApp(Settings.load())
    # The serve loop shares the primary agent's database, so it must not stamp
    # runtime:last_boot or answer the restart notice: doing that made the main
    # agent's own boot look seconds old and it muted itself as a crash loop.
    # Set on the instance rather than passed to the constructor so test doubles
    # that replace LeoApp keep working.
    app.announces_boot = False
    manager = WhatsAppBridgeManager(BridgeConfig(
        owner_id=owner,
        actor="default",
        enabled=True,
        # wait() bounds its timeout by this ceiling; leave headroom above the
        # connect window so a slow first sync is not rejected outright.
        max_wait_seconds=90.0,
    ))
    auth = manager.session_auth
    sequence = 0
    result = MessageServeResult(state="idle")

    try:
        await app.initialize()
        missing = missing_model_env(app)
        if missing:
            emit("warning", {"missing": missing})
        await manager.start(owner_id=owner, auth=auth)
        # The gateway only knows the Cloud API "whatsapp" adapter. Register the
        # Baileys bridge under "whatsapp_web" so the approval notifier can reach
        # this chat: without it the origin notice fails and WhatsApp hears nothing.
        # Defensive: test doubles of the app may not carry a gateway.
        gateway = getattr(app, "gateway", None)
        register = getattr(gateway, "register", None)
        if callable(register):
            register(WhatsAppWebAdapter(manager=manager, owner_id=owner, auth=auth))
        async def wait_connected() -> dict[str, Any]:
            return await manager.wait_for_connection(
                owner_id=owner, timeout=CONNECT_TIMEOUT, auth=auth
            )

        try:
            status = await wait_connected()
        except BridgeTimeout:
            # A stalled socket is recoverable without destroying the link.
            repaired = await manager.repair(owner_id=owner, forget=False, auth=auth)
            try:
                status = repaired if str(repaired.get("state")) == CONNECTED else await wait_connected()
            except BridgeTimeout:
                status = await manager.status(owner_id=owner, auth=auth)
                raise BridgeError(
                    "WhatsApp did not connect in time "
                    f"(state={status.get('state')}, error={status.get('error')}). Try again.",
                    code="connect_timeout",
                ) from None
        state = str(status.get("state") or "unknown")
        if state != CONNECTED:
            result = MessageServeResult(state=state)
            emit("status", status)
            return result
        emit("status", status)
        result = MessageServeResult(state=CONNECTED)
        seen_diagnostics: set[str] = set()

        # Tell the operator the restart landed. This process is the one that
        # actually hosts the whatsapp_web adapter, so the agent's own boot-time
        # attempt defers to here; it must not stamp the boot time itself, and the
        # agent's fresh stamp would read as a crash loop, so the age is ignored
        # and the marker's TTL bounds a stale announcement instead.
        from ..core.restart_notice import announce_restart_if_pending

        asyncio.create_task(
            announce_restart_if_pending(
                app, wait_seconds=30, ignore_boot_age=True,
                only_marker_channel="whatsapp_web",
            )
        )

        def dump_diagnostics() -> None:
            if not debug:
                return
            for line in manager.diagnostics():
                if line not in seen_diagnostics:
                    seen_diagnostics.add(line)
                    emit("diagnostic", line)

        dump_diagnostics()
        while True:
            batch = await manager.messages(owner_id=owner, after=sequence, timeout=POLL_TIMEOUT, auth=auth)
            sequence = max(sequence, int(batch.get("sequence") or 0))
            dump_diagnostics()
            for message in batch.get("messages") or []:
                if message.get("is_group") and not include_groups:
                    result.ignored += 1
                    continue
                # Direct chats may be addressed by LID; the bridge supplies the
                # phone-number alternative. Match the allowlist against every
                # identity and reply to the PN JID when one is present.
                identities = [
                    message.get("sender"), message.get("sender_alt"),
                    message.get("chat"), message.get("chat_alt"),
                ]
                digits = {
                    _digits(_sender_key(jid))
                    for jid in identities if isinstance(jid, str) and jid
                }
                if not allow_all and not (digits & allowed):
                    result.ignored += 1
                    emit("ignored", {"sender": _sender_key(str(message.get("sender") or ""))})
                    continue
                sender_jid = _prefer_pn(message.get("sender"), message.get("sender_alt"))
                sender = _sender_key(sender_jid or str(message.get("sender") or ""))
                reply_to = _prefer_pn(message.get("chat"), message.get("chat_alt"))
                if not _is_pn(reply_to) and not message.get("is_group"):
                    # A direct chat addressed only by LID: the participant's PN
                    # alternative is the same account, so reply there.
                    reply_to = sender_jid or reply_to
                reply_to = reply_to or str(message.get("chat") or "")
                if not reply_to:
                    result.ignored += 1
                    continue
                # One durable identity per bridge message. The sequence cursor
                # is in memory, so a restart replays the bridge's queue and two
                # serve loops see the same batch; the claim makes sure only one
                # of them runs this message, once.
                update_identity = inbound.identity(
                    channel=CHANNEL,
                    message_id=str(message.get("id") or "") or None,
                    chat_id=reply_to,
                    sender_id=sender,
                    text=str(message.get("text") or ""),
                )
                if not await inbound.claim_for_processing(update_identity):
                    result.ignored += 1
                    emit("duplicate", {"sender": sender})
                    continue

                async def settle_claim(ok: bool) -> None:
                    """Settle the claim; bookkeeping must never break the loop."""
                    try:
                        await inbound.settle_once(update_identity, ok=ok)
                    except Exception:  # noqa: BLE001 - stale takeover is the backstop
                        emit("settle_failed", {"sender": sender})

                emit("message", {"sender": sender, "chars": len(str(message.get("text") or ""))})
                # A poll vote is a decision, not a chat message: resolve it
                # here and never hand it to the agent. Only allowlisted
                # senders reach this point. A vote for a poll that is not an
                # approval poll resolves to None and is ignored silently.
                if message.get("type") == "poll_vote":
                    outcome = await resolve_poll_vote(
                        app, poll_id=str(message.get("poll_id") or ""),
                        option=str(message.get("option") or ""),
                        sender=sender, reply_to=reply_to,
                    )
                    if outcome is not None:
                        try:
                            for chunk in split_text(outcome):
                                await manager.send(owner_id=owner, to=reply_to, text=chunk, auth=auth)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # a failed send is retryable
                            result.failed += 1
                            emit("failed", {"sender": sender, "error": type(exc).__name__})
                            await settle_claim(False)
                            continue
                        result.replied += 1
                        emit("replied", {"sender": sender, "chars": len(outcome)})
                    else:
                        result.ignored += 1
                    await settle_claim(True)
                    continue
                # A photo, voice note or document carries the payload, not the
                # text. Fetch it once and store it as a real attachment so the
                # turn can see it; without this the message arrived as "" and
                # the operator got silence.
                body = str(message.get("text") or "")
                attachment_ids: list[str] = []
                failure_note = ""
                try:
                    stored, failure_note = await _store_inbound_media(
                        app, manager, message, owner, auth,
                    )
                    attachment_ids = [stored["id"]] if stored else []
                    if stored and not body.strip():
                        body = _media_prompt(stored, message.get("media") or {})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # a bad download must not kill the turn
                    failure_note = type(exc).__name__
                    emit("media_failed", {"sender": sender, "error": failure_note})
                if failure_note and body.strip() and not attachment_ids:
                    # Caption + failed media: name the failure instead of
                    # answering the caption as if no file was sent.
                    media = message.get("media") or {}
                    kind = str(media.get("kind") or "file")
                    body = (
                        f"{body}\n\n[Attachment note: the user sent a {kind} "
                        f"but it could not be downloaded or stored ({failure_note}). "
                        "Tell the user honestly and ask them to resend a smaller "
                        "copy if needed. Do not claim only text was sent.]"
                    )
                if not body.strip() and not attachment_ids:
                    if failure_note:
                        # Name the failure instead of answering nothing at all.
                        body = (
                            "I could not open the media you sent "
                            f"({failure_note}). Please resend it, or paste the text."
                        )
                    else:
                        result.ignored += 1
                        await settle_claim(True)
                        continue
                # WhatsApp expires a composing state after a few seconds, so a
                # background task repeats it for as long as the turn is running.
                presence = _TypingKeepalive(manager, owner, auth, reply_to)
                await presence.start()
                try:
                    # A plain-text approval reply is a decision, not a chat
                    # message: resolve it here and never hand it to the agent.
                    # Only allowlisted senders reach this point.
                    parsed = parse_approval_reply(str(message.get("text") or ""))
                    if parsed is not None:
                        approved, approval_id = parsed
                        outcome = await resolve_whatsapp_approval(
                            app, approval_id=approval_id, approved=approved,
                            sender=sender, reply_to=reply_to,
                        )
                        for chunk in split_text(outcome):
                            await manager.send(owner_id=owner, to=reply_to, text=chunk, auth=auth)
                        result.replied += 1
                        emit("replied", {"sender": sender, "chars": len(outcome)})
                        await settle_claim(True)
                        continue
                    # The subject is the full chat JID (not the bare sender key)
                    # so the turn's origin target is a sendable address: the
                    # approval notifier uses it to reach this chat.
                    from ..update.progress import follow, label

                    async def report(stage: str, elapsed: int) -> None:
                        await manager.send(owner_id=owner, to=reply_to, text=label(stage, elapsed), auth=auth)

                    async with follow(body, report, watch_compaction=True):
                        answer = await app.ask(
                            body,
                            channel=CHANNEL,
                            subject=reply_to,
                            conversation_id=f"wa-web:{reply_to if message.get('is_group') else sender}",
                            attachments=attachment_ids or None,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # one bad turn must not stop the loop
                    result.failed += 1
                    emit("failed", {"sender": sender, "error": type(exc).__name__})
                    # Retryable: a redelivery may run it again; a successful
                    # run is what makes the next delivery a duplicate.
                    await settle_claim(False)
                    continue
                finally:
                    await presence.stop()
                # Compaction lines queued by the turn (#429): progress
                # normally already went live through the stage sink, the
                # single completion notice follows here, before the reply.
                for notice in [
                    *(answer.get("compaction_progress") or []),
                    *(answer.get("compaction_notices") or []),
                ]:
                    await manager.send(
                        owner_id=owner, to=reply_to, text=str(notice), auth=auth
                    )
                reply = str(answer.get("content") or "").strip()
                if not reply:
                    result.ignored += 1
                    await settle_claim(True)
                    continue
                try:
                    for chunk in split_text(reply):
                        await manager.send(owner_id=owner, to=reply_to, text=chunk, auth=auth)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # a failed send is retryable
                    result.failed += 1
                    emit("failed", {"sender": sender, "error": type(exc).__name__})
                    await settle_claim(False)
                    continue
                result.replied += 1
                emit("replied", {"sender": sender, "chars": len(reply)})
                await settle_claim(True)
        # Unreachable; the loop runs until cancelled.
    finally:
        try:
            await manager.stop(owner_id=owner, auth=auth)
        except Exception:
            pass
        try:
            await app.shutdown()
        except Exception:
            pass


__all__ = [
    "CHANNEL",
    "MAX_REPLY_CHARS",
    "MessageServeResult",
    "WhatsAppWebAdapter",
    "missing_model_env",
    "parse_approval_reply",
    "resolve_poll_vote",
    "resolve_whatsapp_approval",
    "run_message_agent",
    "split_text",
]
