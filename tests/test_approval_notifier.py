"""Approval notifications must reach the operator and never grant authority."""

from __future__ import annotations

import json

import pytest

from leo.config import Settings
from leo.contracts import RiskLevel
from leo.events import Event, EventBus
from leo.security.notices import (
    REVIEW_CAPPED_PREFIX,
    REVIEW_CREATED_PREFIX,
    REVIEW_FAILED_PREFIX,
    REVIEW_STAGED_PREFIX,
    REVIEW_UPDATED_PREFIX,
    SELF_NOTICE_PREFIXES,
)
from leo.security.notifier import (
    MAX_NAMED_CREATED,
    MAX_NAMED_STAGED,
    REVIEW_TOPICS,
    ApprovalNotifier,
)


@pytest.fixture(autouse=True)
def _notifications_opt_in(monkeypatch):
    """The suite-wide kill switch is off here: this module tests the notifier."""
    monkeypatch.delenv("LEO_NO_NOTIFY", raising=False)


class FakeAdapter:
    channel = "telegram"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.raise_on_send: Exception | None = None

    async def send(self, target: str, text: str) -> dict:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent.append((target, text))
        return {"message_id": "1"}


class FakeGateway:
    def __init__(self, adapter: FakeAdapter | None = None, events: EventBus | None = None) -> None:
        self._adapters = {"telegram": adapter or FakeAdapter()}
        self.events = events

    def _adapter(self, channel: str):
        return self._adapters[channel]


def _settings(enabled: bool = True, channel: str = "telegram", target: str = "525083981") -> Settings:
    settings = Settings()
    settings.security.notify.enabled = enabled
    settings.security.notify.channel = channel
    settings.security.notify.target = target
    return settings


def _request(approval_id: str = "apr_test", action: str = "gateway.send") -> Event:
    return Event(
        topic="approval.requested",
        payload={
            "approval_id": approval_id,
            "actor": "gateway",
            "action": action,
            "resource": "telegram:525083981",
            "risk": "high",
        },
    )


async def _pending_approval(approval_id: str, action: str = "gateway.send") -> None:
    """A notification must correspond to a real, still-pending approval."""
    from leo import db
    from leo.contracts import utcnow

    await db.execute(
        "INSERT OR REPLACE INTO approvals(id,created_at,status,actor,action,resource,risk,"
        "reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (approval_id, utcnow(), "pending", "operator", action, None, "high",
         "test", "operator", "{}"),
    )


@pytest.mark.asyncio
async def test_request_is_pushed_to_operator_channel() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="gateway.send",
                   resource="telegram:525083981", risk="high")

    assert len(adapter.sent) == 1
    target, text = adapter.sent[0]
    assert target == "525083981"
    assert "LEO wants to send a message to telegram." in text
    assert "Risk: high" in text
    # The keyboard carries the id in its callback data; the bubble stays readable.
    assert "apr_1" not in text
    assert notifier.stats()["sent"] == 1


@pytest.mark.asyncio
async def test_disabled_does_not_subscribe() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(enabled=False), events=bus)

    assert notifier.start() is False
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_partial_config_is_not_enough() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    for settings in (_settings(channel=""), _settings(target="")):
        notifier = ApprovalNotifier(FakeGateway(adapter, bus), settings, events=bus)
        assert notifier.start() is False
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_a_foreign_database_never_announces(monkeypatch, tmp_path) -> None:
    """A scratch database must not push buttons the real gateway cannot resolve.

    Real symptom: an approval from a test/CLI process arrives on Telegram, the
    operator taps Approve, and the gateway answers "That approval no longer
    exists" because the row lives in a database it does not read.
    """
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    monkeypatch.setenv("LEO_DB_PATH", str(tmp_path / "elsewhere.db"))

    assert notifier.start() is False
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_a_scratch_database_without_an_explicit_owner_never_announces(monkeypatch) -> None:
    """No LEO_DB_PATH still means the configured database owns the buttons."""
    from leo import db

    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    monkeypatch.delenv("LEO_DB_PATH", raising=False)
    assert db.get_db_path() != _settings().db_path

    assert notifier.start() is False
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_the_owning_database_announces(monkeypatch) -> None:
    from leo import db

    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))

    assert notifier.start() is True
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")
    assert len(adapter.sent) == 1


@pytest.mark.asyncio
async def test_kill_switch_disables_notifications(monkeypatch) -> None:
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)

    assert notifier.start() is False
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_send_failure_never_breaks_the_requesting_call() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    adapter.raise_on_send = RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    notifier.start()

    # publish() gathers handlers with return_exceptions=True, so this must not raise.
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")

    assert adapter.sent == []
    assert notifier.stats()["failed"] == 1


@pytest.mark.asyncio
async def test_notifier_cannot_resolve_an_approval() -> None:
    """Notification is informational: it holds no permission manager."""
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    assert not hasattr(notifier, "permissions")
    assert not hasattr(notifier, "resolve_approval")


@pytest.mark.asyncio
async def test_notifier_uses_adapter_directly_not_gateway_send() -> None:
    """Gateway.send would re-enter authorize(HIGH) and loop on itself."""
    calls: list[str] = []

    class RecordingGateway(FakeGateway):
        async def send(self, *args, **kwargs):  # pragma: no cover - must not run
            calls.append("gateway.send")
            raise AssertionError("notifier must not route through Gateway.send")

    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(RecordingGateway(adapter, bus), _settings(), events=bus)
    notifier.start()
    await _pending_approval("apr_1")
    await bus.emit("approval.requested", approval_id="apr_1", action="x", risk="high")

    assert calls == []
    assert len(adapter.sent) == 1


def test_message_contains_no_secret_material() -> None:
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    text = notifier._message(
        {"approval_id": "apr_1", "action": "gateway.send",
         "resource": "telegram:525083981", "risk": "high"}
    )
    assert "token" not in text.lower()
    # The destination channel is named; the numeric chat id is not a decision.
    assert "to telegram" in text
    assert "525083981" not in text


def test_message_says_what_leo_wants_in_plain_english() -> None:
    """The bubble is a sentence, not a log dump: no raw command, path or id."""
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    text = notifier._message({
        "approval_id": "apr_2", "action": "tool:shell",
        "resource": "/root/workspace", "risk": "high",
        "command": "rsvg-convert -z 2 -o girl.png girl.svg",
        "risk_reason": "unclassified command (rsvg-convert)",
    })
    assert text.startswith("🔐 Approval needed")
    assert "LEO wants to run a shell command in workspace." in text
    assert "Why: unclassified command (rsvg-convert)" in text
    assert "Risk: high" in text
    assert "Expires in 15 min." in text
    # Evidence that a reader cannot judge on a phone stays in the app.
    assert "command:" not in text
    assert "/root/workspace" not in text
    assert "apr_2" not in text


def test_a_high_risk_message_says_why_no_grant_buttons_are_offered() -> None:
    """A suppressed Always/Trust row is explained instead of silently missing."""
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    payload = {
        "approval_id": "apr_3", "action": "tool:shell",
        "resource": "/root/workspace", "risk": "high",
        "risk_reason": "command substitution runs a high-risk command",
    }
    assert "this one can only be approved once" in notifier._message(payload)
    medium = notifier._message(payload | {"risk": "medium"})
    assert "can only be approved once" not in medium
    assert "Risk: medium." in medium


def test_an_unanswerable_channel_keeps_the_id_and_the_cli_steps() -> None:
    """No buttons means the id is the only way to decide; keep it spelled out."""
    notifier = ApprovalNotifier(FakeGateway(), _settings(), notify_only=True)
    text = notifier._message({"approval_id": "apr_4", "action": "tool:shell",
                              "risk": "high"})
    assert "apr_4" in text
    assert "leo approval approve apr_4" in text
    assert "leo approval deny apr_4" in text
    assert "Tap a button" not in text


def test_start_is_idempotent() -> None:
    bus = EventBus(persist=False)
    notifier = ApprovalNotifier(FakeGateway(events=bus), _settings(), events=bus)
    assert notifier.start() is True
    assert notifier.start() is True
    handlers = bus._handlers["approval.requested"]
    assert len(handlers) == 1


def test_stop_unsubscribes() -> None:
    bus = EventBus(persist=False)
    notifier = ApprovalNotifier(FakeGateway(events=bus), _settings(), events=bus)
    notifier.start()
    notifier.stop()
    assert bus._handlers["approval.requested"] == []


# ---------------------------------------------------------------------------
# schedule copy and notify-only mode


class KeyboardAdapter(FakeAdapter):
    """Records whether a decision keyboard and a topic were attached."""

    def __init__(self) -> None:
        super().__init__()
        self.markups: list[dict | None] = []
        self.threads: list[str | None] = []

    async def send(
        self, target: str, text: str, *, reply_markup=None, thread_id=None
    ) -> dict:
        self.sent.append((target, text))
        self.markups.append(reply_markup)
        self.threads.append(thread_id)
        return {"message_id": "1"}


class TargetFailingAdapter(KeyboardAdapter):
    """Fails the way a bot removed from a group fails: only that chat."""

    def __init__(self, failing_target: str) -> None:
        super().__init__()
        self.failing_target = failing_target

    async def send(
        self, target: str, text: str, *, reply_markup=None, thread_id=None
    ) -> dict:
        if str(target) == self.failing_target:
            raise RuntimeError("chat not found")
        self.sent.append((target, text))
        self.markups.append(reply_markup)
        self.threads.append(thread_id)
        return {"message_id": "1"}


async def _schedule_card(
    *, body: str = 'Schedule "Water": drink water.', events: EventBus | None = None,
    origin_channel: str | None = None, origin_target: str | None = None,
    origin_thread_id: str | None = None,
):
    from leo.security.permissions import PermissionManagerImpl

    permissions = PermissionManagerImpl(_settings(), events)
    card = await permissions.create_schedule_card(
        kind="schedule_create",
        body=body,
        proposal_digest="notify-digest",
        requested_by="chat:web",
        conversation_id="conv-a",
        origin=origin_channel,
        origin_target=origin_target,
        origin_thread_id=origin_thread_id,
        shown_first_run=None,
    )
    return permissions, card


@pytest.mark.asyncio
async def test_schedule_notification_renders_full_body_and_all_choices(monkeypatch) -> None:
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = KeyboardAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    long_body = (
        'Schedule "Brief" (every day at 8am, first run Wed Nov 25 08:00 UTC): '
        + "Summarize updates. " * 40
    )
    permissions, card = await _schedule_card(body=long_body)
    # Only a card that reached a capable surface may offer decision buttons.
    await permissions.present_schedule_card(card.approval_id, surface="telegram")
    await bus.emit("approval.requested", **card.event_payload())

    assert len(adapter.sent) == 1
    target, text = adapter.sent[0]
    assert target == "525083981"
    assert long_body in text, "schedule copy is never truncated"
    assert "Tap a button below" in text
    assert adapter.markups[0] is not None
    buttons = [
        button for row in adapter.markups[0]["inline_keyboard"] for button in row
    ]
    assert [button["text"] for button in buttons] == [
        "Allow", "Allow for this chat", "Always allow new jobs", "Deny"
    ]
    assert notifier.stats()["notify_only"] is False
    # The notifier itself never presents; presentation was the schedule flow's.
    row = await db.fetchone(
        "SELECT presented_surface FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["presented_surface"] == "telegram"


@pytest.mark.asyncio
async def test_schedule_notification_of_an_unpresented_card_offers_no_buttons(monkeypatch) -> None:
    """A tap on a card nobody could have seen would be refused by the resolver."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = KeyboardAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    _permissions, card = await _schedule_card()
    await bus.emit("approval.requested", **card.event_payload())

    assert len(adapter.sent) == 1
    text = adapter.sent[0][1]
    assert card.body in text
    assert "Notification only" in text
    assert adapter.markups == [None]
    row = await db.fetchone(
        "SELECT shown_at FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["shown_at"] is None


@pytest.mark.asyncio
async def test_notify_only_sends_no_keyboard_and_never_marks_shown(monkeypatch) -> None:
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = KeyboardAdapter()
    notifier = ApprovalNotifier(
        FakeGateway(adapter, bus), _settings(), events=bus, notify_only=True
    )
    assert notifier.start() is True

    _permissions, card = await _schedule_card()
    await bus.emit("approval.requested", **card.event_payload())

    assert len(adapter.sent) == 1
    text = adapter.sent[0][1]
    assert card.body in text
    assert "Notification only" in text
    assert adapter.markups == [None], "a notification must never offer a decision"
    assert notifier.stats()["notify_only"] is True
    row = await db.fetchone(
        "SELECT shown_at, presented_surface FROM approvals WHERE id=?",
        (card.approval_id,),
    )
    assert row["shown_at"] is None and row["presented_surface"] is None


def test_notify_only_is_distinct_from_an_operator_remote_answerable_target() -> None:
    answerable = ApprovalNotifier(FakeGateway(), _settings())
    notify_only = ApprovalNotifier(FakeGateway(), _settings(), notify_only=True)
    assert answerable._answerable() is True
    assert notify_only._answerable() is False
    assert answerable.stats()["notify_only"] is False
    assert notify_only.stats()["notify_only"] is True


def test_schedule_message_has_deadline_and_id_but_no_secret() -> None:
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    text = notifier._message({
        "approval_id": "apr_sched",
        "kind": "schedule_create",
        "title": "LEO wants to schedule a job",
        "body": 'Schedule "Water": drink water.',
        "deadline": "If you don't answer within 15 minutes the job will NOT be created.",
        "choices": ["once", "session", "always", "deny"],
        "choice_labels": ["Allow", "Allow for this chat", "Always allow new jobs", "Deny"],
    })
    assert "apr_sched" in text
    assert "15 minutes" in text
    assert 'Schedule "Water": drink water.' in text
    assert "token" not in text.lower()
    assert "secret" not in text.lower()


# ---------------------------------------------------------------------------
# background review notices
#
# A staged skill write used to be announced nowhere: ``review.completed`` was
# emitted with no subscriber, so a write could sit pending for days. These tests
# pin the announcement, not the review itself.


@pytest.mark.asyncio
async def test_staged_skill_write_is_announced() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    await bus.emit(
        "review.completed",
        review_id="rev_1",
        conversation_id="conv_1",
        status="completed",
        mode="review",
        actions=3,
        staged=[{
            "proposal_id": "sprop_abc", "skill": "repo_change_review", "action": "create",
            "category": "development", "description": "Use when reviewing repository changes.",
        }],
    )

    assert len(adapter.sent) == 1
    target, text = adapter.sent[0]
    assert target == "525083981"
    assert text.startswith(REVIEW_STAGED_PREFIX)
    assert "Repo Change Review" in text
    assert "development" in text
    assert "Use when reviewing repository changes." in text
    assert "/skills approve sprop_abc" in text


@pytest.mark.asyncio
async def test_applied_skill_creation_is_announced_with_purpose() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    await bus.emit(
        "review.completed",
        review_id="rev_created",
        conversation_id="conv_created",
        status="completed",
        mode="review",
        actions=1,
        created=[{
            "skill": "release_checklist",
            "category": "development",
            "description": "Use when preparing a release checklist.",
        }],
        staged=[],
    )

    assert len(adapter.sent) == 1
    target, text = adapter.sent[0]
    assert target == "525083981"
    assert text.startswith(REVIEW_CREATED_PREFIX)
    assert "Release Checklist [development]" in text
    assert "Use when preparing a release checklist." in text
    assert "/skills approve" not in text


def test_many_applied_creations_are_summarized_not_dumped() -> None:
    created = [
        {
            "skill": f"skill-{index}",
            "category": "development",
            "description": f"Purpose {index}.",
        }
        for index in range(7)
    ]
    text = ApprovalNotifier._review_message({
        "status": "completed", "mode": "review", "created": created, "staged": [],
    })
    assert text is not None
    # Three names are shown, and the "+4 more created" roll-up is one line.
    assert text.count("[development]") == MAX_NAMED_CREATED
    assert "Skill 0 [development]" in text
    assert "Skill 3" not in text
    assert "+4 more created" in text


@pytest.mark.asyncio
async def test_a_capped_review_without_a_change_stays_quiet() -> None:
    """A capped background pass is journal news, not chat news.

    The engine logs the progress report. The operator is only interrupted when
    the pass actually changed a skill.
    """
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    notifier.start()
    report = (
        "Progress report:\nDone so far: skill_list\n"
        "Not finished: nothing was authored\n"
        "Next options: rerun with a larger round budget"
    )

    await bus.emit(
        "review.completed", review_id="rev_cap", status="completed",
        mode="review", actions=2, created=[], changed=[], staged=[],
        budget_exhausted=True, progress_report=report,
    )

    assert adapter.sent == []
    assert REVIEW_CAPPED_PREFIX in SELF_NOTICE_PREFIXES


def test_a_capped_review_without_a_report_stays_quiet() -> None:
    assert ApprovalNotifier._review_message({
        "status": "completed", "mode": "review", "created": [], "changed": [],
        "staged": [], "budget_exhausted": True, "progress_report": "",
    }) is None


def test_a_capped_review_with_a_change_names_it_and_says_it_stopped() -> None:
    text = ApprovalNotifier._review_message({
        "status": "completed", "mode": "review", "created": [], "staged": [],
        "changed": [{
            "skill": "reminder_scheduling", "action": "patch",
            "description": "Add the pending-approval recovery step.",
        }],
        "budget_exhausted": True, "progress_report": "Progress report: ...",
    })
    assert text is not None
    assert text.startswith(REVIEW_UPDATED_PREFIX)
    assert "Reminder Scheduling — patch" in text
    assert "stopped early" in text
    assert REVIEW_UPDATED_PREFIX in SELF_NOTICE_PREFIXES


@pytest.mark.asyncio
async def test_the_review_event_carries_the_progress_report() -> None:
    """The notifier can only show what the engine actually emitted."""
    bus = EventBus(persist=False)
    seen: list[dict] = []
    bus.subscribe("review.completed", lambda payload: seen.append(payload))

    await bus.emit(
        "review.completed", review_id="rev_cap", status="completed",
        mode="review", actions=0, created=[], staged=[],
        budget_exhausted=True, progress_report="Progress report: done so far",
    )

    assert seen and seen[0].payload["budget_exhausted"] is True
    assert seen[0].payload["progress_report"].startswith("Progress report")


@pytest.mark.asyncio
async def test_a_review_that_staged_nothing_stays_quiet() -> None:
    """Silence is the default: no news is not a notification."""
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    notifier.start()

    await bus.emit(
        "review.completed", review_id="rev_2", status="completed",
        mode="review", actions=2, staged=[],
    )

    assert adapter.sent == []


@pytest.mark.asyncio
async def test_a_failed_learn_pass_is_announced() -> None:
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    notifier.start()

    await bus.emit(
        "learn.failed", review_id="learn_1", status="failed", mode="learn",
        actions=0, error="TimeoutError: learn exceeded 120s",
    )

    assert len(adapter.sent) == 1
    text = adapter.sent[0][1]
    assert text.startswith(REVIEW_FAILED_PREFIX)
    assert "learn" in text and "120s" in text


def test_many_staged_writes_are_summarized_not_dumped() -> None:
    staged = [
        {"proposal_id": f"sprop_{index}", "skill": f"skill-{index}", "action": "create"}
        for index in range(7)
    ]
    text = ApprovalNotifier._review_message({
        "status": "completed", "mode": "review", "staged": staged,
    })
    assert text is not None
    assert text.count("sprop_") == MAX_NAMED_STAGED + 1  # +1 from the approve hint
    assert "+4 more" in text


@pytest.mark.asyncio
async def test_review_notices_are_off_without_operator_config() -> None:
    """The same opt-in gates review notices: no channel named, no message."""
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(
        FakeGateway(adapter, bus), _settings(enabled=False), events=bus
    )

    assert notifier.start() is False
    await bus.emit("review.completed", review_id="rev_3", status="completed",
                   mode="review", staged=[{"proposal_id": "sprop_x", "skill": "x"}])
    assert adapter.sent == []


# ---------------------------------------------------------------------------
# origin routing: the card is asked where the work started
#
# A command approval used to go to the configured operator channel whatever
# chat the work started in, so a WhatsApp turn or a group turn always bounced
# the operator to their main DM. Now the card goes to the turn's origin chat
# when that chat can carry a decision; an origin that cannot gets a short
# text notice there and the card still goes to the operator channel. Schedule
# cards route the same way: the consent belongs in the chat that asked for the
# job.


class OriginGateway:
    """A gateway with a telegram adapter and a WhatsApp adapter."""

    def __init__(self, adapters: dict[str, KeyboardAdapter], events: EventBus | None = None) -> None:
        self._adapters = adapters
        self.events = events

    def _adapter(self, channel: str):
        return self._adapters[channel]


def _origin_event(approval_id: str, origin_channel: str | None, origin_target: str | None) -> dict:
    payload: dict[str, object] = {
        "approval_id": approval_id,
        "actor": "chat:telegram",
        "action": "tool:shell",
        "resource": "/root/workspace",
        "risk": "high",
        "command": "ls /tmp",
    }
    if origin_channel is not None:
        payload["origin_channel"] = origin_channel
    if origin_target is not None:
        payload["origin_target"] = origin_target
    return payload


class PollAdapter(KeyboardAdapter):
    """A WhatsApp adapter that can send a poll as the approval card."""

    def __init__(self) -> None:
        super().__init__()
        self.polls: list[tuple[str, str, list[str]]] = []

    async def send_poll(self, target: str, question: str, options: list[str]) -> dict:
        self.polls.append((target, question, list(options)))
        return {"message_id": "poll_3EB0test"}


@pytest.mark.asyncio
async def test_whatsapp_origin_gets_a_tappable_poll_after_the_notice(monkeypatch) -> None:
    """WhatsApp has no buttons, but a poll is tappable on a personal account:
    after the plain-text approval, the origin chat gets an Approve/Deny poll,
    and the poll message id is recorded in the approval's metadata so the
    serve loop can map a vote back to the approval it decides."""
    import json

    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = PollAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_poll", action="tool:shell")
    await bus.emit("approval.requested", **_origin_event(
        "apr_poll", "whatsapp_web", "923066163246@s.whatsapp.net"))

    assert len(whatsapp.sent) == 1, "the plain-text approval still goes first"
    assert len(whatsapp.polls) == 1, "then the tappable poll"
    target, question, options = whatsapp.polls[0]
    assert target == "923066163246@s.whatsapp.net"
    assert question == "Run a shell command in workspace?", question
    assert "tool:shell" not in question, "the poll names the action, not the tool id"
    assert options == ["Approve", "Deny"]
    row = await db.fetchone("SELECT metadata FROM approvals WHERE id=?", ("apr_poll",))
    metadata = json.loads(row[0] or "{}")
    assert metadata.get("poll_message_id") == "poll_3EB0test"


def test_poll_question_names_the_action_in_plain_words() -> None:
    """The poll question carries the friendly action name, never the tool id.

    The live failure (30 Nov 2026): the poll asked \"Approve: tool:shell?\",
    which names nothing. A shell approval names the action and its workspace;
    a file approval names the file. The risk reason stays in the message above
    the poll: repeating it here made the question hundreds of characters long
    (review S1 on PR #134).
    """
    from leo.security.notifier import _poll_question

    assert _poll_question({
        "action": "tool:shell", "risk_reason": "python runs arbitrary code",
    }) == "Run a shell command?"
    assert _poll_question({
        "action": "tool:write_file",
        "resource": "/root/hermes-workspace/leo-agent-import/leo/security/notifier.py",
    }) == "Change a file leo/security/notifier.py?"
    assert _poll_question({"action": "tool:shell"}) == "Run a shell command?"
    assert _poll_question({}) == "Do something?"


def test_a_long_reason_cannot_flood_the_poll_question() -> None:
    """A 300-character classifier reason must not reach the poll at all."""
    from leo.security.notifier import _poll_question

    reason = "command substitution runs a high-risk command (" + "x" * 300 + ")"
    question = _poll_question({
        "action": "tool:shell", "resource": "/root/workspace",
        "risk_reason": reason,
    })
    assert "x" * 20 not in question
    assert len(question) <= 255


@pytest.mark.asyncio
async def test_command_approval_goes_to_origin_chat_when_answerable(monkeypatch) -> None:
    """A group turn is asked in the group, not bounced to the operator DM."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_origin", action="tool:shell")
    await bus.emit("approval.requested", **_origin_event("apr_origin", "telegram", "-100123456"))

    assert len(telegram.sent) == 1
    assert telegram.sent[0][0] == "-100123456"
    # The origin chat can tap: the id lives in the keyboard, not the bubble.
    assert "LEO wants to run a shell command" in telegram.sent[0][1]
    assert telegram.markups[0] is not None, "the origin chat gets the decision buttons"
    assert whatsapp.sent == []
    assert notifier.stats()["sent"] == 1


def test_command_shown_keeps_the_command_the_operator_is_approving():
    """A command card names the exact command, bounded, and nothing when
    the approval carries no command (a memory delete, a file write)."""
    from leo.security.approval_cards import command_shown

    assert command_shown({
        "action": "tool:shell",
        "command": "git pull origin main --ff-only",
    }) == "git pull origin main --ff-only"
    assert command_shown({"action": "tool:memory_forget"}) == ""
    long = command_shown({"command": "x" * 400})
    assert len(long) == 300 and long.endswith("\u2026")


def test_friendly_what_says_what_leo_wants_to_do():
    """The friendly approval sentence is plain English: the action as a
    phrase, a file tool naming the file, a shell command carrying the risk
    reason. The raw command is never shown."""
    from leo.security.notifier import _friendly_what

    assert _friendly_what({
        "action": "tool:shell", "risk_reason": "git history or remote rewrite",
    }) == "LEO wants to run a shell command — git history or remote rewrite."
    assert _friendly_what({
        "action": "tool:shell",
    }) == "LEO wants to run a shell command."
    assert _friendly_what({
        "action": "tool:patch",
        "resource": "/root/hermes-workspace/leo-agent-import/leo/security/notifier.py",
    }) == "LEO wants to change a file leo/security/notifier.py."
    assert _friendly_what({
        "action": "tool:memory_forget",
        "risk_reason": "deletes a stored memory row; there is no undelete",
    }) == "LEO wants to delete a stored memory — deletes a stored memory row; there is no undelete."


@pytest.mark.asyncio
async def test_command_approval_falls_back_to_operator_for_whatsapp_origin(monkeypatch) -> None:
    """WhatsApp cannot carry a card: the operator DM gets it, and WhatsApp gets
    the full approval as plain text with APPROVE/DENY reply steps — not a
    pointer to Telegram. The reply is the decision; there is no keyboard."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_wa", action="tool:shell")
    await bus.emit("approval.requested", **_origin_event(
        "apr_wa", "whatsapp_web", "923066163246@s.whatsapp.net"))

    assert len(telegram.sent) == 1
    assert telegram.sent[0][0] == "525083981"
    assert telegram.markups[0] is not None
    assert len(whatsapp.sent) == 1
    assert whatsapp.sent[0][0] == "923066163246@s.whatsapp.net"
    assert "apr_wa" in whatsapp.sent[0][1]
    assert "APPROVE apr_wa" in whatsapp.sent[0][1]
    assert "DENY apr_wa" in whatsapp.sent[0][1]
    assert "can't show the buttons here" not in whatsapp.sent[0][1]
    assert whatsapp.markups[0] is None, "the plain-text approval has no keyboard"


@pytest.mark.asyncio
async def test_command_approval_without_origin_uses_operator(monkeypatch) -> None:
    """No origin in the payload is the old behaviour: operator channel only."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_no_origin", action="tool:shell")
    await bus.emit("approval.requested", **_origin_event("apr_no_origin", None, None))

    assert len(telegram.sent) == 1
    assert telegram.sent[0][0] == "525083981"
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_origin_without_target_falls_back_silently(monkeypatch) -> None:
    """An origin channel with no target cannot be addressed: no notice, no card there."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_no_target", action="tool:shell")
    await bus.emit("approval.requested", **_origin_event("apr_no_target", "whatsapp_web", None))

    assert len(telegram.sent) == 1
    assert telegram.sent[0][0] == "525083981"
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_schedule_approval_follows_the_origin_group_topic(monkeypatch) -> None:
    """A job proposed in a group topic is asked there, with its thread.

    The payload is not hand-built: the card's own production emit
    (``create_schedule_card`` -> ``approval.requested``) must carry the
    address, or the notifier cannot route it.
    """
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _schedule_card(
        events=bus,
        origin_channel="telegram",
        origin_target="-100123456",
        origin_thread_id="61",
    )

    assert len(telegram.sent) == 2
    assert telegram.sent[0][0] == "-100123456"
    assert telegram.threads[0] == "61"
    # The origin copy is notification-only (not presented yet), so the operator
    # still gets its announcement — without the group's foreign thread.
    assert telegram.sent[1][0] == "525083981"
    assert telegram.threads[1] is None
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_schedule_approval_follows_the_origin_private_chat(monkeypatch) -> None:
    """The same production emit routes a plain chat to the chat, no thread."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _schedule_card(
        events=bus,
        origin_channel="telegram",
        origin_target="777000111",
    )

    assert len(telegram.sent) == 2
    assert telegram.sent[0][0] == "777000111"
    assert telegram.threads[0] is None
    assert telegram.sent[1][0] == "525083981"
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_expired_notice_reaches_the_origin_chat_and_the_operator(monkeypatch) -> None:
    """The chat that saw the ask must see that it lapsed, not just the operator."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_expired", action="tool:shell")
    await db.execute(
        "UPDATE approvals SET metadata=? WHERE id=?",
        (json.dumps({"delivered_target": "-100123456"}), "apr_expired"),
    )
    await bus.emit(
        "approval.expired",
        approval_id="apr_expired",
        action="tool:shell",
        resource="/root/workspace",
        risk="high",
        origin_channel="telegram",
        origin_target="-100123456",
        origin_thread_id="61",
    )

    assert [target for target, _text in telegram.sent] == ["-100123456", "525083981"]
    assert telegram.threads == ["61", None]
    assert "expired" in telegram.sent[0][1].lower()
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_expiry_skips_an_origin_the_card_never_reached(monkeypatch) -> None:
    """A fallback card only landed in the operator DM; don't tell the group."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_exp_fallback", action="tool:shell")
    await db.execute(
        "UPDATE approvals SET metadata=? WHERE id=?",
        (json.dumps({"delivered_target": "525083981"}), "apr_exp_fallback"),
    )
    await bus.emit(
        "approval.expired",
        approval_id="apr_exp_fallback",
        action="tool:shell",
        resource="/root/workspace",
        risk="high",
        origin_channel="telegram",
        origin_target="-100123456",
        origin_thread_id="61",
    )

    assert [target for target, _text in telegram.sent] == ["525083981"]
    assert telegram.threads == [None]
    assert whatsapp.sent == []


@pytest.mark.asyncio
async def test_schedule_card_never_gets_a_whatsapp_poll(monkeypatch) -> None:
    """A schedule card must not invite a vote a stranger could cast."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = PollAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _schedule_card(
        events=bus,
        origin_channel="whatsapp_web",
        origin_target="111@lid",
    )

    assert telegram.sent and telegram.sent[0][0] == "525083981"
    assert whatsapp.polls == [], "a schedule card has no poll decision path"
    assert len(whatsapp.sent) == 1
    assert "APPROVE" not in whatsapp.sent[0][1]
    assert "Approve" not in whatsapp.sent[0][1]


@pytest.mark.asyncio
async def test_a_buttonless_origin_copy_still_announces_to_the_operator(monkeypatch) -> None:
    """The origin copy may be notification-only; the operator still hears about it."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = KeyboardAdapter()
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    await _schedule_card(
        events=bus,
        origin_channel="telegram",
        origin_target="-100123456",
        origin_thread_id="61",
    )

    assert [target for target, _text in telegram.sent] == ["-100123456", "525083981"]
    assert telegram.threads == ["61", None]
    assert telegram.markups == [None, None]


@pytest.mark.asyncio
async def test_failed_origin_delivery_falls_back_to_the_operator(monkeypatch) -> None:
    """A bot that lost the group must still reach the operator, not nobody."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    telegram = TargetFailingAdapter("-100123456")
    whatsapp = KeyboardAdapter()
    gateway = OriginGateway({"telegram": telegram, "whatsapp_web": whatsapp}, bus)
    notifier = ApprovalNotifier(gateway, _settings(), events=bus)
    assert notifier.start() is True

    _permissions, card = await _schedule_card(
        events=bus,
        origin_channel="telegram",
        origin_target="-100123456",
        origin_thread_id="61",
    )

    assert telegram.sent and telegram.sent[0][0] == "525083981"
    assert telegram.threads[0] is None
    assert notifier.stats()["sent"] == 1
    row = await db.fetchone("SELECT metadata FROM approvals WHERE id=?", (card.approval_id,))
    metadata = json.loads(row["metadata"] or "{}")
    assert metadata["delivered_target"] == "525083981"


@pytest.mark.asyncio
async def test_authorize_emits_origin_from_turn_context(monkeypatch) -> None:
    """The event carries the origin so the notifier can route it."""
    from leo import db
    from leo.contracts import TurnContext, set_turn_context, reset_turn_context
    from leo.security.permissions import PermissionManagerImpl

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    seen: list[dict] = []

    async def _capture(event) -> None:
        seen.append(event.payload if isinstance(event.payload, dict) else {})

    bus.subscribe("approval.requested", _capture)
    permissions = PermissionManagerImpl(_settings(), events=bus)
    turn = TurnContext(
        channel="telegram", target="-100123456",
        conversation_id="conv-group", surface="chat",
    )
    token = set_turn_context(turn)
    try:
        decision = await permissions.authorize(
            "chat:telegram", "tool:shell", None, RiskLevel.HIGH,
            command_preview="ls /tmp", risk_reason="unclassified command (ls)",
        )
    finally:
        reset_turn_context(token)

    assert decision.requires_approval is True
    assert len(seen) == 1
    assert seen[0]["origin_channel"] == "telegram"
    assert seen[0]["origin_target"] == "-100123456"
    assert seen[0]["origin_conversation_id"] == "conv-group"


@pytest.mark.asyncio
async def test_whatsapp_origin_gets_the_full_plaintext_approval() -> None:
    """A WhatsApp origin cannot render a button card, so it gets the approval
    itself as plain text with APPROVE/DENY reply steps — not a pointer to
    Telegram. The card still goes to the operator channel as well.
    """
    bus = EventBus(persist=False)
    telegram = FakeAdapter()
    whatsapp = FakeAdapter()
    whatsapp.channel = "whatsapp_web"

    class GatewayWithWhatsApp(FakeGateway):
        def __init__(self) -> None:
            super().__init__(telegram, bus)
            self._adapters["whatsapp_web"] = whatsapp

    notifier = ApprovalNotifier(GatewayWithWhatsApp(), _settings(), events=bus)
    assert notifier.start() is True

    await _pending_approval("apr_wa", action="tool:shell")
    await bus.emit(
        "approval.requested", approval_id="apr_wa", action="tool:shell",
        resource="/root", risk="high", command="rm -rf /tmp/x",
        origin_channel="whatsapp_web", origin_target="259721185489091@lid",
        origin_conversation_id="wa-web:259721185489091",
    )

    assert len(telegram.sent) == 1
    assert len(whatsapp.sent) == 1
    wa_target, wa_text = whatsapp.sent[0]
    assert wa_target == "259721185489091@lid"
    assert "apr_wa" in wa_text
    assert "APPROVE apr_wa" in wa_text
    assert "DENY apr_wa" in wa_text
    # Friendly, not a log line: plain English, no action code, and the exact
    # command the operator is deciding on (that is the point of the card).
    assert "LEO wants to run a shell command" in wa_text
    assert "Command: rm -rf /tmp/x" in wa_text
    assert "tool:shell" not in wa_text
    assert "Risk: high" in wa_text
    assert "Tap Approve or Deny in the poll below" in wa_text
    assert "Answer it on telegram" not in wa_text
@pytest.mark.asyncio
async def test_expiry_says_what_waited_without_dumping_the_command(monkeypatch) -> None:
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = FakeAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True

    await bus.emit(
        "approval.expired", approval_id="apr_expired", action="tool:shell",
        command="pytest tests/test_x.py", risk_reason="python runs arbitrary code",
        risk_trustable=False, reason="approval expired: the action was not run",
    )

    assert len(adapter.sent) == 1
    text = adapter.sent[0][1]
    assert "expired" in text.lower()
    # Same privacy rule as the live card: plain English, no raw command dump.
    assert "LEO wants to run a shell command" in text
    assert "Why: python runs arbitrary code" in text
    assert "pytest tests/test_x.py" not in text
    assert "not run" in text


@pytest.mark.asyncio
async def test_ordinary_shell_approval_offers_workspace_trust(monkeypatch) -> None:
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = KeyboardAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True
    await _pending_approval("apr_python", action="tool:shell")

    await bus.emit(
        "approval.requested", approval_id="apr_python", action="tool:shell",
        resource="/root/workspace", risk="high",
        risk_reason="ordinary command", risk_trustable=True, arguments_digest="a" * 64,
        command="rsvg-convert in.png out.png",
    )

    labels = [
        button["text"] for row in (adapter.markups[0] or {}).get("inline_keyboard", [])
        for button in row
    ]
    assert any("Trust workspace" in text for text in labels)
    # Phase 2 renamed the session grant to "Always (30d)": a pattern grant
    # for the kind of work, lasting 30 days and global across sessions.
    assert any("Always" in text for text in labels)


@pytest.mark.asyncio
async def test_hardline_shell_approval_offers_no_grant_buttons(monkeypatch) -> None:
    """The exact-command grant can never cover a HIGH classifier reason."""
    from leo import db

    monkeypatch.setenv("LEO_DB_PATH", str(db.get_db_path()))
    bus = EventBus(persist=False)
    adapter = KeyboardAdapter()
    notifier = ApprovalNotifier(FakeGateway(adapter, bus), _settings(), events=bus)
    assert notifier.start() is True
    await _pending_approval("apr_hardline", action="tool:shell")

    await bus.emit(
        "approval.requested", approval_id="apr_hardline", action="tool:shell",
        resource="/root/workspace", risk="high",
        risk_reason="git push publishes a change to a remote",
        risk_trustable=False, arguments_digest="a" * 64,
        command="git push origin main",
    )

    labels = [
        button["text"] for row in (adapter.markups[0] or {}).get("inline_keyboard", [])
        for button in row
    ]
    assert not any("This command" in text for text in labels)
    assert not any("Trust workspace" in text for text in labels)
    assert any("Approve" in text for text in labels)


def test_learning_note_card_names_the_note_it_wants_to_save() -> None:
    """Regression (#313): background learning approvals rendered as a
    generic high-risk action with no note content and expired unrecognized."""
    notifier = ApprovalNotifier(FakeGateway(), _settings())
    text = notifier._message({
        "approval_id": "apr_learn", "action": "learning.note",
        "resource": "learning/note/project/tool", "risk": "high",
        "title": "learn a durable memory note",
        "content_preview": "Shoaib prefers concise bullet replies.",
    })
    assert "LEO wants to save a durable memory note." in text
    assert "Note: Shoaib prefers concise bullet replies." in text
