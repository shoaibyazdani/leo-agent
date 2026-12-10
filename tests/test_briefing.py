"""The proactivity dial, the worth-interrupting gate and the briefing template."""

from __future__ import annotations

import json
from datetime import datetime, time, timezone
from types import SimpleNamespace

import pytest

from leo import db
from leo.config import AutomationConfig, ProactivityConfig, QuietHoursConfig, Settings
from leo.contracts import TurnContext
from leo.events import EventBus
from leo.schedules.briefing import (
    BriefingRequest,
    briefing_create_arguments,
    briefing_sources_block,
    parse_sources,
)
from leo.schedules.clock import FrozenClock
from leo.schedules.compiler import ScheduleCompileError, ScheduleCompiler
from leo.schedules.delivery import task_delivery_plan
from leo.schedules.execution import ScheduleExecution
from leo.schedules.proactivity import (
    FINGERPRINT_KEY,
    MARKER_KEY,
    ProactivityPolicy,
    outcome_fingerprint,
    worth_interrupting,
)
from leo.schedules.proposals import schedule_payload
from leo.schedules.service import ScheduleService
from leo.schedules.store import ScheduleStore
from leo.security.permissions import PermissionManagerImpl
from leo.tasks import DurableTaskEngine, Scheduler

NOW = datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc)
NOON = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _settings(
    *,
    mode: str | None = None,
    start: str | None = None,
    end: str | None = None,
    zone: str | None = None,
) -> Settings:
    settings = Settings()
    settings.automation.proactivity = ProactivityConfig(
        mode=mode,
        quiet_hours=(
            QuietHoursConfig(start=start, end=end)
            if start is not None and end is not None
            else None
        ),
        timezone=zone,
    )
    return settings


def _execution(settings: Settings, now: datetime = NOW) -> tuple[ScheduleExecution, ScheduleStore]:
    clock = FrozenClock(now)
    store = ScheduleStore(clock=clock)
    return (
        ScheduleExecution(settings=settings, store=store, clock=clock),
        store,
    )


def _service() -> tuple[ScheduleService, ScheduleStore]:
    settings = Settings()
    events = EventBus()
    clock = FrozenClock(NOON)
    permissions = PermissionManagerImpl(settings, events, clock=clock)
    engine = DurableTaskEngine(settings, events)
    scheduler = Scheduler(engine, settings, events, clock=clock)
    store = ScheduleStore(clock=clock)
    service = ScheduleService(
        store=store,
        scheduler=scheduler,
        engine=engine,
        permissions=permissions,
        events=events,
        settings=settings,
        clock=clock,
    )
    return service, store


def _payload(*, important: bool = False) -> dict:
    return {
        "name": "digest",
        "prompt": "Summarize the day.",
        "delivery": [{"kind": "local", "platform": "local"}],
        "execution": {"important": important},
    }


def _task(task_id: str, schedule_id: str, payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=task_id,
        metadata={
            "schedule_id": schedule_id,
            "schedule": "digest",
            "schedule_payload": payload,
        },
    )


# ---------------------------------------------------------------------------
# config contract and back-compat


def test_absent_dial_keeps_legacy_delivery() -> None:
    settings = Settings()
    assert settings.automation.proactivity.mode is None
    policy = ProactivityPolicy.from_settings(settings)
    assert policy.configured is False
    decision = worth_interrupting(
        policy=policy,
        status="completed",
        text="the same text as last time",
        previous_fingerprint="already-seen",
        now=NOW,
    )
    assert decision.deliver is True


def test_proactive_mode_does_not_turn_on_the_dial() -> None:
    settings = Settings()
    settings.automation.proactive_mode = "off"
    # proactive_mode remains the guidance switch; the dial stays opt-in.
    assert ProactivityPolicy.from_settings(settings).configured is False


def test_proactivity_config_validates_mode_and_clocks() -> None:
    assert AutomationConfig().proactivity.mode is None
    loaded = AutomationConfig.model_validate(
        {
            "proactivity": {
                "mode": "normal",
                "quiet_hours": {"start": "22:00", "end": "07:00"},
            }
        }
    )
    assert loaded.proactivity.mode == "normal"
    assert loaded.proactivity.quiet_hours.start == "22:00"
    with pytest.raises(ValueError):
        AutomationConfig.model_validate({"proactivity": {"mode": "yolo"}})
    with pytest.raises(ValueError):
        AutomationConfig.model_validate(
            {"proactivity": {"quiet_hours": {"start": "25:00", "end": "07:00"}}}
        )


def test_quiet_hours_wrap_midnight_and_are_empty_when_equal() -> None:
    policy = ProactivityPolicy(
        configured=True,
        mode="normal",
        quiet_start=time(22, 0),
        quiet_end=time(7, 0),
    )
    assert policy.in_quiet_hours(NOW) is True
    assert policy.in_quiet_hours(NOON) is False
    empty = ProactivityPolicy(
        configured=True,
        mode="normal",
        quiet_start=time(9, 0),
        quiet_end=time(9, 0),
    )
    assert empty.in_quiet_hours(NOON) is False


# ---------------------------------------------------------------------------
# the worth-interrupting ladder


def test_important_mode_only_lets_important_results_through() -> None:
    policy = ProactivityPolicy(configured=True, mode="important")
    routine = worth_interrupting(policy=policy, status="completed", text="new stuff")
    assert routine.deliver is False
    marked = worth_interrupting(
        policy=policy, status="completed", text="new stuff", important=True
    )
    assert marked.deliver is True


def test_eager_mode_delivers_a_repeated_outcome() -> None:
    policy = ProactivityPolicy(configured=True, mode="eager")
    decision = worth_interrupting(
        policy=policy,
        status="completed",
        text="same",
        previous_fingerprint=outcome_fingerprint("completed", "same"),
    )
    assert decision.deliver is True


def test_a_question_is_never_suppressed_even_when_off() -> None:
    policy = ProactivityPolicy(configured=True, mode="off")
    decision = worth_interrupting(
        policy=policy,
        status="completed",
        text="Approval required: choose a destination for the report.",
    )
    assert decision.deliver is True
    assert decision.reason == "needs a decision"


# ---------------------------------------------------------------------------
# the gate on the scheduled outcome path


async def test_unchanged_outcome_is_suppressed_on_the_second_run() -> None:
    execution, _store = _execution(_settings(mode="normal"), NOON)
    engine = DurableTaskEngine(Settings(), EventBus())
    payload = _payload()
    task = await engine.create(
        "digest",
        metadata={
            "schedule_id": "sch_unchanged",
            "schedule": "digest",
            "schedule_payload": payload,
        },
    )
    context = {"schedule_payload": payload}

    await execution.record_outcome(
        task=task, context=context, status="completed", text="Today: 3 new items."
    )
    first = await engine.get(task.id)
    plan, _ = task_delivery_plan(first.metadata["schedule_payload"], lane="result")
    assert plan.suppressed is False

    await execution.record_outcome(
        task=task, context=context, status="completed", text="Today: 3 new items."
    )
    second = await engine.get(task.id)
    plan, _ = task_delivery_plan(second.metadata["schedule_payload"], lane="result")
    assert plan.suppressed is True
    assert plan.suppression_reason == "unchanged outcome"
    # A suppression is not "nowhere": the destination exists, it was held back.
    assert plan.nowhere is False
    audit = await db.fetchone(
        "SELECT * FROM audit_log WHERE action='schedule.delivery_suppressed'"
    )
    assert audit is not None
    assert audit["reason"] == "unchanged outcome"


async def test_quiet_hours_hold_back_then_release_the_same_outcome() -> None:
    quiet = _settings(mode="normal", start="22:00", end="07:00")
    execution, store = _execution(quiet, NOW)
    payload = _payload()
    task = _task("task_quiet", "sch_quiet", payload)

    await execution.record_outcome(
        task=task, context={"schedule_payload": payload},
        status="completed", text="A genuinely new finding.",
    )
    marker = task.metadata["schedule_payload"][MARKER_KEY]
    assert marker["action"] == "suppress"
    assert marker["reason"] == "quiet hours"
    # Held back, not delivered: the fingerprint is not advanced.
    assert await store.runtime_get("sch_quiet", FINGERPRINT_KEY) is None

    daytime = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
    later, later_store = _execution(quiet, daytime)
    released = _task("task_quiet_2", "sch_quiet", _payload())
    await later.record_outcome(
        task=released, context={"schedule_payload": _payload()},
        status="completed", text="A genuinely new finding.",
    )
    assert MARKER_KEY not in released.metadata["schedule_payload"]
    assert await later_store.runtime_get("sch_quiet", FINGERPRINT_KEY)


async def test_a_decision_or_an_important_job_interrupts_quiet_hours() -> None:
    quiet = _settings(mode="normal", start="22:00", end="07:00")
    execution, _store = _execution(quiet, NOW)

    decision = _task("task_decision", "sch_decision", _payload())
    await execution.record_outcome(
        task=decision,
        context={"schedule_payload": _payload()},
        status="completed",
        text="Needs your approval before I send the digest.",
    )
    assert MARKER_KEY not in decision.metadata["schedule_payload"]

    important = _task("task_important", "sch_important", _payload(important=True))
    await execution.record_outcome(
        task=important,
        context={"schedule_payload": _payload(important=True)},
        status="completed",
        text="Pager: production is down.",
    )
    assert MARKER_KEY not in important.metadata["schedule_payload"]


async def test_a_silent_noop_is_suppressed() -> None:
    execution, _store = _execution(_settings(mode="normal"), NOON)
    payload = _payload()
    task = _task("task_noop", "sch_noop", payload)
    await execution.record_outcome(
        task=task, context={"schedule_payload": payload},
        status="completed", text="No changes.",
    )
    marker = task.metadata["schedule_payload"][MARKER_KEY]
    assert marker["action"] == "suppress"
    assert marker["reason"] == "silent no-op"


async def test_a_manual_run_is_never_suppressed() -> None:
    execution, _store = _execution(_settings(mode="normal", start="22:00", end="07:00"), NOW)
    payload = _payload()
    task = _task("task_manual", "sch_manual", payload)
    task.metadata["manual_run"] = True
    await execution.record_outcome(
        task=task, context={"schedule_payload": payload},
        status="completed", text="Anything at all.",
    )
    assert MARKER_KEY not in task.metadata["schedule_payload"]


def test_failure_lane_is_not_silenced_by_result_suppression() -> None:
    payload = {
        "delivery": [{"kind": "local", "platform": "local"}],
        "failure_delivery": [{"kind": "local", "platform": "local"}],
        MARKER_KEY: {"action": "suppress", "reason": "quiet hours", "digest": "abc"},
    }
    result, _ = task_delivery_plan(payload, lane="result")
    assert result.suppressed is True
    failure, explicit = task_delivery_plan(payload, lane="failure")
    assert explicit is True
    assert failure.suppressed is False
    assert failure.targets


# ---------------------------------------------------------------------------
# briefing template


def _compiler() -> ScheduleCompiler:
    return ScheduleCompiler(clock=FrozenClock(NOON))


def test_parse_sources_accepts_comma_lists_and_dedupes() -> None:
    assert parse_sources("https://a.example, docs/notes.md\nhttps://a.example") == [
        "https://a.example",
        "docs/notes.md",
    ]


def test_briefing_compiles_to_a_normal_schedule() -> None:
    arguments = briefing_create_arguments(
        BriefingRequest(
            sources="https://example.com/feed, docs/notes.md",
            cadence="daily",
            at="08:00",
            deliver="local",
        )
    )
    result = _compiler().compile_create(arguments, operator=True)
    spec = result.spec
    assert spec.expression.kind == "cron"
    assert spec.config["briefing"] == {
        "sources": ["https://example.com/feed", "docs/notes.md"],
        "cadence": "daily",
    }
    assert "https://example.com/feed" in spec.prompt
    assert spec.delivery and spec.delivery[0].kind == "local"
    payload = schedule_payload(spec)
    assert payload["briefing"]["sources"] == [
        "https://example.com/feed",
        "docs/notes.md",
    ]


def test_briefing_sources_survive_an_edit_and_count_as_a_change() -> None:
    compiler = _compiler()
    created = compiler.compile_create(
        briefing_create_arguments(
            BriefingRequest(sources="https://a.example", cadence="daily")
        ),
        operator=True,
    )
    edited = compiler.compile_update(
        created.spec,
        {"prompt": "Write the brief in three bullets."},
        operator=True,
        base_revision=1,
        current_next_run=created.next_run_at,
    )
    assert edited.changed is True
    assert edited.spec.config["briefing"]["sources"] == ["https://a.example"]

    re_sourced = compiler.compile_update(
        edited.spec,
        {"briefing": {"sources": ["https://b.example"], "cadence": "daily"}},
        operator=True,
        base_revision=2,
        current_next_run=edited.next_run_at,
    )
    assert re_sourced.changed is True
    assert re_sourced.spec.config["briefing"]["sources"] == ["https://b.example"]


def test_model_cannot_mark_a_job_important() -> None:
    compiler = _compiler()
    with pytest.raises(ScheduleCompileError) as caught:
        compiler.compile_create(
            {
                "schedule": "every day at 9am",
                "prompt": "Summarize.",
                "deliver": "local",
                "important": True,
            }
        )
    assert caught.value.code == "operator_only_field"


def test_a_non_operator_can_still_attach_a_briefing_template() -> None:
    # The briefing field grants nothing: without an operator the create stays a
    # proposal/card, but the template itself is accepted through the compiler.
    compiler = _compiler()
    result = compiler.compile_create(
        {
            "schedule": "every day at 9am",
            "prompt": "Summarize the sources.",
            "deliver": "local",
            "briefing": {"sources": ["https://a.example"]},
        }
    )
    assert result.spec.config["briefing"]["sources"] == ["https://a.example"]


def test_briefing_runtime_block_only_names_new_sources() -> None:
    prompt = "Brief me on https://a.example every morning."
    block = briefing_sources_block(prompt, ["https://a.example", "https://b.example"])
    assert "https://b.example" in block
    assert "https://a.example" not in block


def test_briefing_cadences_use_the_existing_grammar() -> None:
    from leo.schedules.briefing import briefing_schedule_expression

    assert briefing_schedule_expression("daily", "08:00") == "every day at 08:00"
    assert briefing_schedule_expression("weekdays", "09:30") == "weekdays at 09:30"
    assert briefing_schedule_expression("weekly", "07:00") == "every monday 07:00"
    assert briefing_schedule_expression("hourly") == "every hour"


async def test_briefing_create_goes_through_the_schedule_service() -> None:
    service, store = _service()
    turn = TurnContext(
        principal="operator:cli", channel="cli", surface="cli", source="operator"
    )
    arguments = briefing_create_arguments(
        BriefingRequest(
            sources="https://example.com/feed",
            cadence="daily",
            at="08:00",
            deliver="local",
        )
    )
    outcome = await service.create(arguments, actor="operator:cli", turn=turn)
    assert outcome["status"] == "created"
    view = await store.get(outcome["schedule_id"])
    assert view is not None
    assert view.config["briefing"]["sources"] == ["https://example.com/feed"]
    assert view.payload["briefing"]["sources"] == ["https://example.com/feed"]
    assert view.payload["prompt"] == arguments["prompt"]


async def test_briefing_slash_command_creates_through_the_service() -> None:
    from leo.commands.builtins import briefing_command
    from leo.commands.registry import CommandContext, CommandRegistry

    service, store = _service()
    ctx = CommandContext(
        app=SimpleNamespace(schedule_service=service),
        principal="operator:cli",
        surface="cli",
        channel="cli",
        argv=[
            "create",
            "--sources", "https://example.com/feed,docs/notes.md",
            "--cadence", "daily",
            "--at", "08:00",
            "--deliver", "local",
        ],
        raw="/briefing create --sources https://example.com/feed,docs/notes.md",
        registry=CommandRegistry(),
    )
    result = await briefing_command(ctx)
    assert result.success is True
    schedules = await store.list()
    assert len(schedules) == 1
    assert schedules[0].config["briefing"]["sources"] == [
        "https://example.com/feed",
        "docs/notes.md",
    ]
