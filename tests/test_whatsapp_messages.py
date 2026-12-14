"""Offline tests for WhatsApp message transport and the reply runner.

No Node process, WhatsApp socket or model call is used.
"""

from __future__ import annotations

import asyncio

import pytest

from leo.integrations.whatsapp_bridge import manager as bridge_manager
from leo.integrations.whatsapp_msg import (
    MAX_REPLY_CHARS,
    _digits,
    _media_prompt,
    _prefer_pn,
    _sender_key,
    run_message_agent,
    split_text,
)


def test_sender_helpers_strip_device_and_domain():
    assert _digits("+1 (555) 123-4567") == "15551234567"
    assert _sender_key("15551234567:7@s.whatsapp.net") == "15551234567"
    assert _sender_key("1203630@g.us") == "1203630"


def test_prefer_pn_resolves_a_lid_to_the_phone_number():
    lid = "100000000000001@lid"
    pn = "15551234567@s.whatsapp.net"
    assert _prefer_pn(lid, pn) == pn
    assert _prefer_pn(pn, lid) == pn
    assert _prefer_pn("", "") == ""


def test_split_text_prefers_paragraphs_and_respects_limit():
    first = "a" * 1200
    second = "b" * 1200
    chunks = split_text(f"{first}\n\n{second}", limit=1400)
    assert chunks == [first, second]
    assert all(len(chunk) <= 1400 for chunk in chunks)

    hard = "x" * (MAX_REPLY_CHARS * 2 + 5)
    chunks = split_text(hard)
    assert all(len(chunk) <= MAX_REPLY_CHARS for chunk in chunks)
    assert "".join(chunks) == hard


def test_public_message_accepts_media_without_text():
    """A photo with no caption must survive normalization, not vanish."""
    base = {
        "id": "ABCDEF123",
        "chat": "15551234567@s.whatsapp.net",
        "sender": "15551234567@s.whatsapp.net",
        "text": "",
        "timestamp": 1_700_000_000,
        "is_group": False,
    }
    media = {
        "id": "m7",
        "kind": "image",
        "mime": "image/jpeg",
        "size": 2048,
        "name": "photo.jpg",
        "voice": False,
    }
    public = bridge_manager.WhatsAppBridgeManager._public_message({**base, "media": media})
    assert public is not None
    assert public["media"] == media
    # Neither text nor media is still rejected.
    assert bridge_manager.WhatsAppBridgeManager._public_message(base) is None
    # A junk descriptor is dropped, and with no text the message goes with it.
    for bad in (
        {**media, "id": "../../etc/passwd"},
        {**media, "kind": "sticker"},
        {**media, "mime": "image/jpeg\r\nX-Evil: 1"},
        {**media, "id": ""},
        "not-a-dict",
    ):
        assert bridge_manager.WhatsAppBridgeManager._public_message({**base, "media": bad}) is None


def test_public_media_bounds_size_and_name():
    media = {
        "id": "m1", "kind": "document", "mime": "application/pdf",
        "size": 10 ** 12, "name": "x" * 400, "voice": False,
    }
    public = bridge_manager.WhatsAppBridgeManager._public_media(media)
    assert public is not None
    assert public["size"] <= bridge_manager.MAX_MEDIA_BYTES
    assert len(public["name"]) <= bridge_manager.MAX_MEDIA_NAME_CHARS


async def test_download_rejects_bad_ids_without_calling_the_bridge():
    manager = object.__new__(bridge_manager.WhatsAppBridgeManager)
    manager._owner_id = "owner"
    manager._client = None
    for media_id, message_id in (("../x", "id"), ("m1", ""), ("", "id"), ("m" + "9" * 40, "id")):
        with pytest.raises(bridge_manager.BridgeError):
            await manager.download(owner_id="owner", media_id=media_id, message_id=message_id, auth=None)


def test_media_prompt_names_the_kind():
    stored = {"name": "photo.jpg", "size": 12}
    assert "photo" in _media_prompt(stored, {"kind": "image"})
    assert "document" in _media_prompt(stored, {"kind": "document"})


def test_public_message_rejects_malformed_payloads():
    good = {
        "id": "ABCDEF123",
        "chat": "15551234567@s.whatsapp.net",
        "sender": "15551234567@s.whatsapp.net",
        "chat_alt": "100000000000001@lid",
        "sender_alt": "15551234567@s.whatsapp.net",
        "text": "hello",
        "timestamp": 1_700_000_000,
        "is_group": False,
    }
    assert bridge_manager.WhatsAppBridgeManager._public_message(good) == {**good, "media": None}
    # A LID-only direct chat is valid on its own (the alt fields are optional).
    lid_only = {**good, "chat": "100000000000001@lid", "chat_alt": None}
    assert bridge_manager.WhatsAppBridgeManager._public_message(lid_only) is not None

    for mutation in (
        {"id": ""},
        {"chat": "bad id with spaces"},
        {"sender": ""},
        {"text": ""},
        {"text": "x" * (bridge_manager.MAX_MESSAGE_TEXT_CHARS + 1)},
    ):
        assert bridge_manager.WhatsAppBridgeManager._public_message({**good, **mutation}) is None


async def test_message_runner_refuses_without_an_allowlist(monkeypatch):
    from leo.integrations import whatsapp_msg

    monkeypatch.setattr(whatsapp_msg, "ensure_ready", lambda: None)
    monkeypatch.setattr(whatsapp_msg, "bridge_status", lambda _owner: {"linked": True})

    with pytest.raises(whatsapp_msg.LinkUnavailable):
        await run_message_agent("owner", allow=())


async def test_typing_keepalive_repeats_then_pauses():
    """The keepalive refreshes "typing…" and always clears it afterwards."""
    from leo.integrations import whatsapp_msg

    class FakeManager:
        def __init__(self) -> None:
            self.states: list[str] = []
            self.fail = False

        async def typing(self, owner_id=None, *, to, state="composing", auth=None):
            self.states.append(state)
            if self.fail:
                raise RuntimeError("presence unavailable")

    manager = FakeManager()
    keepalive = whatsapp_msg._TypingKeepalive(
        manager, "owner", "auth", "15551234567@s.whatsapp.net",
    )
    keepalive.INTERVAL_SECONDS = 0.01
    await keepalive.start()
    assert manager.states == ["composing"]
    await asyncio.sleep(0.05)
    assert manager.states.count("composing") >= 2
    await keepalive.stop()
    assert manager.states[-1] == "paused"
    # A failing presence call must never raise into the reply path.
    manager.fail = True
    await keepalive.start()
    await keepalive.stop()


async def test_message_runner_sends_presence_around_a_slow_turn(monkeypatch):
    """A turn publishes composing and pauses before the reply is sent."""
    from leo.integrations import whatsapp_msg

    order: list[str] = []

    class FakeManager:
        session_auth = "auth"

        def __init__(self, _config) -> None:
            pass

        async def start(self, owner_id=None, auth=None):
            return {"state": "connected"}

        async def wait_for_connection(self, owner_id=None, timeout=None, auth=None):
            return {"state": "connected", "linked": True}

        async def messages(self, owner_id=None, after=0, timeout=0, auth=None):
            if order and "asked" in order:
                raise asyncio.CancelledError
            return {
                "sequence": 1,
                "messages": [{
                    "id": "ABC123",
                    "chat": "15551234567@s.whatsapp.net",
                    "sender": "15551234567@s.whatsapp.net",
                    "text": "hello",
                    "timestamp": 1_700_000_000,
                    "is_group": False,
                }],
            }

        async def typing(self, owner_id=None, *, to, state="composing", auth=None):
            order.append(f"typing:{state}")

        async def send(self, owner_id=None, *, to, text, auth=None):
            order.append("sent")

        async def stop(self, owner_id=None, auth=None):
            pass

        def diagnostics(self):
            return []

    class FakeApp:
        settings = None

        async def initialize(self):
            pass

        async def ask(self, text, **kwargs):
            order.append("asked")
            return {"content": "hi there"}

        async def shutdown(self):
            pass

    monkeypatch.setattr(whatsapp_msg, "ensure_ready", lambda: None)
    monkeypatch.setattr(whatsapp_msg, "bridge_status", lambda _owner: {"linked": True})
    monkeypatch.setattr(whatsapp_msg, "LeoApp", lambda _settings: FakeApp())
    monkeypatch.setattr(whatsapp_msg, "WhatsAppBridgeManager", FakeManager)
    monkeypatch.setattr(whatsapp_msg, "missing_model_env", lambda _app: [])
    monkeypatch.setattr(whatsapp_msg._TypingKeepalive, "INTERVAL_SECONDS", 3600.0)

    with pytest.raises(asyncio.CancelledError):
        await run_message_agent("owner", allow=["15551234567"])

    assert order[:3] == ["typing:composing", "asked", "typing:paused"]
    assert order[-1] == "sent"


async def test_message_runner_refuses_an_unlinked_session(monkeypatch):
    from leo.integrations import whatsapp_msg

    monkeypatch.setattr(whatsapp_msg, "ensure_ready", lambda: None)
    monkeypatch.setattr(whatsapp_msg, "bridge_status", lambda _owner: {"linked": False})

    with pytest.raises(whatsapp_msg.LinkUnavailable):
        await run_message_agent("owner", allow=["15551234567"])


def test_a_chat_turn_cannot_restart_any_leo_service(monkeypatch) -> None:
    """A self-restart kills the turn before it can send its answer.

    Live 2026-11-28: "why not replying" → model asks shell to restart
    leo-whatsapp → systemd stops the process 5 s later → no reply, fresh listener.
    Live 2026-11-29: the same loop via `systemctl restart leo-agent.service`
    from a whatsapp_web turn — the guard only named leo-whatsapp and only
    fired inside the serve process, so it never engaged. WhatsApp is bound to
    leo-agent (BindsTo), so restarting leo-agent restarts WhatsApp too.
    """
    from leo.config import Settings
    from leo.tools.shell_policy import preflight

    settings = Settings()
    monkeypatch.setenv("LEO_WHATSAPP_SERVE", "1")

    for command in (
        "systemctl restart leo-whatsapp.service",
        "sudo systemctl restart leo-agent.service leo-whatsapp.service; sleep 6",
        "service leo-whatsapp restart",
        "systemctl try-restart leo-whatsapp",
        # Restarting leo-agent alone is the same kill: BindsTo drags WhatsApp down.
        "systemctl restart leo-agent.service",
        "sudo systemctl restart leo-agent.service",
    ):
        reason = preflight("shell", {"command": command}, settings)
        assert reason and "inside a chat turn" in reason, command

    # Read-only diagnosis stays available.
    assert preflight("shell", {"command": "systemctl is-active leo-whatsapp.service"}, settings) is None
    assert preflight("shell", {"command": "systemctl status leo-agent.service"}, settings) is None


def test_the_guard_applies_on_any_channel(monkeypatch) -> None:
    """The serve marker is only set on the whatsapp serve process.

    Turns on whatsapp_web (and any other channel) never had it, so the old
    guard was inactive there and the restart loop ran straight through.
    The guard now applies to every shell turn, marker or not.
    """
    from leo.config import Settings
    from leo.tools.shell_policy import preflight

    monkeypatch.delenv("LEO_WHATSAPP_SERVE", raising=False)
    for command in (
        "systemctl restart leo-whatsapp.service",
        "systemctl restart leo-agent.service",
    ):
        reason = preflight("shell", {"command": command}, Settings())
        assert reason and "inside a chat turn" in reason, command


def test_parse_approval_reply_accepts_only_a_bare_decision():
    from leo.integrations.whatsapp_msg import parse_approval_reply

    assert parse_approval_reply("APPROVE apr_abc123") == (True, "apr_abc123")
    assert parse_approval_reply("deny apr_xyz") == (False, "apr_xyz")
    assert parse_approval_reply("  Approve   apr_1  ") == (True, "apr_1")
    # A message that merely mentions an approval is never a decision.
    assert parse_approval_reply("APPROVE apr_abc extra") is None
    assert parse_approval_reply("please approve apr_abc") is None
    assert parse_approval_reply("APPROVE") is None
    assert parse_approval_reply("") is None


@pytest.mark.asyncio
async def test_whatsapp_web_adapter_sends_through_the_bridge():
    from leo.integrations.whatsapp_msg import WhatsAppWebAdapter

    sent: list[tuple[str, str, str]] = []

    class FakeManager:
        async def send(self, *, owner_id, to, text, auth=None):
            sent.append((owner_id, to, text))
            return {"id": "wamid.1"}

    adapter = WhatsAppWebAdapter(manager=FakeManager(), owner_id="owner", auth="tok")
    assert adapter.channel == "whatsapp_web"

    await adapter.send("259721185489091@lid", "hello")
    assert sent == [("owner", "259721185489091@lid", "hello")]

    # A bare sender key is normalised to a JID: a long opaque id is a LID,
    # a shorter one a phone number.
    await adapter.send("259721185489091", "hi")
    assert sent[-1][1] == "259721185489091@lid"
    await adapter.send("923066163246", "hi")
    assert sent[-1][1] == "923066163246@s.whatsapp.net"

    # Long text is chunked under the bridge cap.
    before = len(sent)
    await adapter.send("259721185489091@lid", "x" * 2500)
    assert len(sent) - before == 2
    assert all(len(text) <= 1900 for _, _, text in sent[before:])


@pytest.mark.asyncio
async def test_resolve_whatsapp_approval_checks_the_origin_chat():
    import json

    from leo import db
    from leo.contracts import Decision, RiskLevel, utcnow
    from leo.integrations.whatsapp_msg import resolve_whatsapp_approval

    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,risk,"
        "reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("apr_origin", utcnow(), "pending", "chat:whatsapp_web", "tool:shell", None,
         "high", "test", "chat:whatsapp_web",
         json.dumps({"origin_channel": "whatsapp_web", "origin_target": "111@lid"})),
    )

    calls: list[tuple[str, bool, str]] = []

    class FakePermissions:
        async def resolve_approval(self, approval_id, approved, resolver="user"):
            calls.append((approval_id, approved, resolver))
            return Decision(allowed=approved, reason="ok", risk=RiskLevel.HIGH,
                            approval_id=approval_id)

    class FakeApp:
        permissions = FakePermissions()

    # The chat that raised it: resolves, and the resolver names WhatsApp.
    outcome = await resolve_whatsapp_approval(
        FakeApp(), approval_id="apr_origin", approved=True, sender="111", reply_to="111@lid"
    )
    assert outcome == "approved: apr_origin"
    assert calls == [("apr_origin", True, "whatsapp:111")]

    # Another chat: refused, and nothing is resolved.
    calls.clear()
    outcome = await resolve_whatsapp_approval(
        FakeApp(), approval_id="apr_origin", approved=True, sender="222", reply_to="222@lid"
    )
    assert "another chat" in outcome
    assert calls == []

    # Unknown id.
    outcome = await resolve_whatsapp_approval(
        FakeApp(), approval_id="apr_nope", approved=True, sender="111", reply_to="111@lid"
    )
    assert "Unknown approval" in outcome


@pytest.mark.asyncio
async def test_whatsapp_schedule_vote_is_bound_to_requester_or_operator():
    """A poll/text vote must obey the same rule as a schedule button tap."""
    import json

    from leo import db
    from leo.config import Settings
    from leo.contracts import Decision, RiskLevel, utcnow
    from leo.integrations.whatsapp_msg import resolve_whatsapp_approval

    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,risk,"
        "reason,requested_by,metadata,kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        ("apr_sched_wa", utcnow(), "pending", "999999999", "schedule:create", None,
         "high", "test", "999999999",
         json.dumps({"origin_channel": "whatsapp_web", "origin_target": "111@lid"}),
         "schedule_create"),
    )

    calls: list[tuple[str, bool, str]] = []

    class FakePermissions:
        async def resolve_approval(self, approval_id, approved, resolver="user"):
            calls.append((approval_id, approved, resolver))
            return Decision(allowed=approved, reason="ok", risk=RiskLevel.HIGH,
                            approval_id=approval_id)

    class FakeApp:
        permissions = FakePermissions()
        settings = Settings()

    # A different allowlisted member voting in the origin chat is refused.
    outcome = await resolve_whatsapp_approval(
        FakeApp(), approval_id="apr_sched_wa", approved=True,
        sender="777777777", reply_to="111@lid",
    )
    assert "Cannot resolve" in outcome
    assert calls == []

    # The requester may decide it.
    outcome = await resolve_whatsapp_approval(
        FakeApp(), approval_id="apr_sched_wa", approved=True,
        sender="999999999", reply_to="111@lid",
    )
    assert outcome == "approved: apr_sched_wa"
    assert calls == [("apr_sched_wa", True, "whatsapp:999999999")]

    # The configured operator (notify target) may decide it too.
    calls.clear()
    operator_app = FakeApp()
    operator_app.settings = Settings()
    operator_app.settings.security.notify.enabled = True
    operator_app.settings.security.notify.channel = "whatsapp_web"
    operator_app.settings.security.notify.target = "777777777"
    outcome = await resolve_whatsapp_approval(
        operator_app, approval_id="apr_sched_wa", approved=False,
        sender="777777777", reply_to="111@lid",
    )
    assert outcome == "denied: apr_sched_wa"
    assert calls == [("apr_sched_wa", False, "whatsapp:777777777")]


@pytest.mark.asyncio
async def test_resolve_poll_vote_maps_the_poll_to_its_approval():
    """A tap on the Approve/Deny poll resolves the approval the notifier
    recorded under that poll message id. A vote for an unknown poll, or for
    an option that is not Approve/Deny, is ignored silently."""
    import json

    from leo import db
    from leo.contracts import Decision, RiskLevel, utcnow
    from leo.integrations.whatsapp_msg import resolve_poll_vote

    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,risk,"
        "reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("apr_poll", utcnow(), "pending", "chat:whatsapp_web", "tool:shell", None,
         "high", "test", "chat:whatsapp_web",
         json.dumps({"origin_channel": "whatsapp_web", "origin_target": "111@lid",
                     "poll_message_id": "poll_3EB0test"})),
    )

    calls: list[tuple[str, bool, str]] = []

    class FakePermissions:
        async def resolve_approval(self, approval_id, approved, resolver="user"):
            calls.append((approval_id, approved, resolver))
            return Decision(allowed=approved, reason="ok", risk=RiskLevel.HIGH,
                            approval_id=approval_id)

    class FakeApp:
        permissions = FakePermissions()

    outcome = await resolve_poll_vote(
        FakeApp(), poll_id="poll_3EB0test", option="Approve",
        sender="111", reply_to="111@lid",
    )
    assert outcome == "approved: apr_poll"
    assert calls == [("apr_poll", True, "whatsapp:111")]

    # An unknown poll is not an approval poll: nothing resolves.
    calls.clear()
    outcome = await resolve_poll_vote(
        FakeApp(), poll_id="poll_other", option="Approve",
        sender="111", reply_to="111@lid",
    )
    assert outcome is None
    assert calls == []

    # An option that is not Approve/Deny is not a decision.
    outcome = await resolve_poll_vote(
        FakeApp(), poll_id="poll_3EB0test", option="Maybe",
        sender="111", reply_to="111@lid",
    )
    assert outcome is None
    assert calls == []


@pytest.mark.asyncio
async def test_whatsapp_web_adapter_send_returns_a_message_id():
    """The progress reporter tracks a sent message by ``message_id``; the bridge
    answers with ``id``, so the adapter maps it."""
    from leo.integrations.whatsapp_msg import WhatsAppWebAdapter

    class FakeManager:
        async def send(self, *, owner_id, to, text, auth=None):
            return {"to": to, "id": "wamid.123"}

    adapter = WhatsAppWebAdapter(manager=FakeManager(), owner_id="owner", auth="tok")
    result = await adapter.send("259721185489091@lid", "hello")
    assert result["message_id"] == "wamid.123"
    assert result["to"] == "259721185489091@lid"


@pytest.mark.parametrize("failure", ["turn", "send"])
async def test_runner_retries_a_failed_delivery_once(monkeypatch, failure):
    """A failure after the claim must be retryable, and only once.

    The Web loop has no durable outbox: it claims the bridge message, runs the
    turn and settles the claim. If a failure left the claim ``processing`` the
    bridge's redelivery would be discarded and the message lost forever; if a
    successful redelivery stayed claimable the user would get two answers.
    Both a failed turn and a failed final send settle as retryable.
    """
    from leo.integrations import whatsapp_msg

    asks = 0
    sent: list[str] = []
    send_failed = False
    message = {
        "id": "ABC123",
        "chat": "15551234567@s.whatsapp.net",
        "sender": "15551234567@s.whatsapp.net",
        "text": "hello",
        "timestamp": 1_700_000_000,
        "is_group": False,
    }
    # The same bridge message is delivered three times (a retry after the
    # failure, then one more copy after success).
    batches = [
        {"sequence": 1, "messages": [message]},
        {"sequence": 2, "messages": [message]},
        {"sequence": 3, "messages": [message]},
    ]

    class FakeManager:
        session_auth = "auth"

        def __init__(self, _config) -> None:
            pass

        async def start(self, owner_id=None, auth=None):
            return {"state": "connected"}

        async def wait_for_connection(self, owner_id=None, timeout=None, auth=None):
            return {"state": "connected", "linked": True}

        async def messages(self, owner_id=None, after=0, timeout=0, auth=None):
            if not batches:
                raise asyncio.CancelledError
            return batches.pop(0)

        async def typing(self, owner_id=None, *, to, state="composing", auth=None):
            pass

        async def send(self, owner_id=None, *, to, text, auth=None):
            nonlocal send_failed
            if failure == "send" and text == "hi there" and not send_failed:
                send_failed = True
                raise RuntimeError("transport down")
            sent.append(text)

        async def stop(self, owner_id=None, auth=None):
            pass

        def diagnostics(self):
            return []

    class FakeApp:
        settings = None

        async def initialize(self):
            pass

        async def ask(self, text, **kwargs):
            nonlocal asks
            asks += 1
            if failure == "turn" and asks == 1:
                raise RuntimeError("model died")
            return {"content": "hi there"}

        async def shutdown(self):
            pass

    class FakeSettings:
        @classmethod
        def load(cls):
            return None

    monkeypatch.setattr(whatsapp_msg, "ensure_ready", lambda: None)
    monkeypatch.setattr(whatsapp_msg, "bridge_status", lambda _owner: {"linked": True})
    monkeypatch.setattr(whatsapp_msg, "Settings", FakeSettings)
    monkeypatch.setattr(whatsapp_msg, "LeoApp", lambda _settings: FakeApp())
    monkeypatch.setattr(whatsapp_msg, "WhatsAppBridgeManager", FakeManager)
    monkeypatch.setattr(whatsapp_msg, "missing_model_env", lambda _app: [])
    monkeypatch.setattr(whatsapp_msg._TypingKeepalive, "INTERVAL_SECONDS", 3600.0)

    with pytest.raises(asyncio.CancelledError):
        await run_message_agent("owner", allow=["15551234567"])

    assert asks == 2, "the failed delivery was retried once"
    assert sent == ["hi there"], "the redelivery replied once, not twice"
