"""DEV07 / M07: recovery of interrupted external actions.

Synthetic, offline evidence for the durable task engine. A fake external
service stands outside the task database (it survives a "restart" the way a
real provider does), so a duplicated call is visible as a second effect. The
task database is the suite's isolated per-test SQLite file.

Four interruption points are exercised, each followed by two restarts:

* before dispatch      -- the task was claimed but no external call happened;
* after success,
  before any record    -- the external call succeeded and nothing durable says so;
* after success,
  before receipt       -- the external call succeeded, no receipt was recorded;
* after receipt        -- the external call succeeded and its receipt is durable.

Recovery classifies the stranded work as pending (safe to reschedule),
uncertain (attempted, outcome unknown) or acknowledged (a receipt exists).
Only pending work is dispatched again; the other two are paused for an
operator, so a possibly completed non-idempotent action is never repeated.

Every restart runs the documented crash path (``recover_interrupted``) and then
``dispatch_ready`` with a worker registered that *would* duplicate the effect
if it were dispatched. Assertions cover duplicate effects, approval state and
false completion.

Evidence note: no approved redacted production trace was provided for DEV07.
These tests are synthetic fixtures only; production behaviour is unverified.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo import db
from leo.config import Settings
from leo.contracts import TaskStatus, utcnow
from leo.events import EventBus
from leo.tasks import DurableTaskEngine, TaskConflictError


class ProcessCrash(BaseException):
    """An abrupt process death.

    Deliberately a ``BaseException``: the engine handles ``Exception``,
    ``CancelledError`` and timeouts in-process, but a real crash gets no
    cleanup and no failure bookkeeping. The task row is left as it was.
    """


class FakeService:
    """In-memory stand-in for an external provider.

    ``send`` without a key is non-idempotent: every call is a new effect.
    ``send`` with a key models a provider that deduplicates on that key, which
    is how a reviewed uncertain outcome can be reconciled without a second
    effect. The service object outlives engine instances on purpose: it is the
    external world, not part of the restarted process.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.effects: list[str] = []
        self._by_key: dict[str, str] = {}

    def send(self, payload: str, *, key: str | None = None) -> str:
        if key is not None and key in self._by_key:
            self.calls.append({"payload": payload, "key": key, "deduplicated": True})
            return self._by_key[key]
        effect = f"effect-{len(self.effects) + 1}:{payload}"
        self.calls.append({"payload": payload, "key": key, "deduplicated": False})
        self.effects.append(effect)
        if key is not None:
            self._by_key[key] = effect
        return effect


@pytest.fixture
async def env(tmp_path):
    # The shared conftest autouse fixture also isolates the DB per test.
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    settings = Settings()
    events = EventBus()
    return SimpleNamespace(
        settings=settings,
        events=events,
        engine=DurableTaskEngine(settings, events),
    )


async def _pending_approval(task_id: str, approval_id: str = "apr-dev07") -> str:
    """A human approval row that is still waiting for an operator decision."""
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,action,resource,risk,reason,"
        "requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            approval_id,
            utcnow(),
            "pending",
            "task.external_action",
            task_id,
            "high",
            "operator approval required before the external action",
            "worker",
            "{}",
        ),
    )
    return approval_id


async def _approval_row(approval_id: str) -> dict:
    row = await db.fetchone(
        "SELECT status,resolved_at,actor,action,resource FROM approvals WHERE id=?",
        (approval_id,),
    )
    assert row is not None, "approval row disappeared"
    return dict(row)


def _assert_approval_untouched(row: dict, task_id: str) -> None:
    assert row["status"] == "pending", "recovery must not approve or reject"
    assert row["resolved_at"] is None
    assert row["actor"] is None
    assert row["action"] == "task.external_action"
    assert row["resource"] == task_id


async def _restart_twice(env, worker, name: str = "sender") -> list[SimpleNamespace]:
    """Two cold starts over the same DB, each running recovery then dispatch.

    Each restart registers ``worker`` so that a wrongly replayed task really
    would perform the external call again; the fake service makes that visible.
    """
    runs: list[SimpleNamespace] = []
    for _ in range(2):
        restarted = DurableTaskEngine(env.settings, EventBus())
        restarted.register_worker(name, worker)
        recovered = await restarted.recover_interrupted()
        dispatched = await restarted.dispatch_ready()
        runs.append(
            SimpleNamespace(engine=restarted, recovered=recovered, dispatched=dispatched)
        )
    return runs


# ----------------------------------------------------------------------
# Crash before dispatch: the claim exists, the external call never happened
# ----------------------------------------------------------------------
async def test_crash_before_dispatch_restarts_twice_run_the_action_once(env):
    fake = FakeService()
    task = await env.engine.create(
        "send welcome email",
        owner_agent="sender",
        metadata={"approval_state": "pending", "external_operation": "welcome-email"},
    )
    approval_id = await _pending_approval(task.id)

    # The runner claimed the task, then the process died before the worker ran.
    assert await env.engine._claim(task.id, "dispatch", owner="dispatch") is not None
    assert fake.effects == []

    async def sender(task_record, engine):
        receipt = fake.send("welcome email")
        await engine.complete(
            task_record.id,
            {"receipt": receipt},
            [{"source": "fake-service", "receipt": receipt}],
        )

    runs = await _restart_twice(env, sender)

    # First restart: no side-effect signal, so the clean task is rescheduled and
    # runs exactly once. Second restart: nothing left to recover or dispatch.
    assert [item.id for item in runs[0].recovered] == [task.id]
    assert runs[0].recovered[0].status is TaskStatus.READY
    assert "pending" in runs[0].recovered[0].metadata["recovery_reason"]
    assert [item.id for item in runs[0].dispatched] == [task.id]
    assert runs[1].recovered == [] and runs[1].dispatched == []

    assert len(fake.effects) == 1, "the external action must run exactly once"
    stored = await env.engine.get(task.id)
    assert stored.status is TaskStatus.COMPLETED
    assert stored.evidence == [{"source": "fake-service", "receipt": fake.effects[0]}]
    assert stored.metadata["approval_state"] == "pending"
    assert stored.metadata["external_operation"] == "welcome-email"
    _assert_approval_untouched(await _approval_row(approval_id), task.id)


async def test_crash_before_dispatch_with_idempotency_key_pauses_instead_of_replaying(env):
    """A key is a possible side-effect signal: recovery blocks, never replays."""
    fake = FakeService()
    task = await env.engine.create(
        "send invoice",
        owner_agent="sender",
        idempotency_key="ext-invoice-1",
    )
    assert await env.engine._claim(task.id, "dispatch", owner="dispatch") is not None

    async def would_send(task_record, engine):
        fake.send("send invoice")
        await engine.complete(
            task_record.id, {"sent": True}, [{"source": "fake-service", "claim": "sent"}]
        )

    runs = await _restart_twice(env, would_send)

    assert [item.id for item in runs[0].recovered] == [task.id]
    assert runs[0].recovered[0].status is TaskStatus.BLOCKED
    assert "uncertain" in runs[0].recovered[0].metadata["recovery_reason"]
    assert "idempotency_key" in runs[0].recovered[0].metadata["recovery_reason"]
    assert runs[0].dispatched == [] and runs[1].dispatched == []
    assert fake.effects == [], "a blocked task must not be dispatched automatically"
    stored = await env.engine.get(task.id)
    assert stored.status is TaskStatus.BLOCKED
    assert stored.metadata["idempotency_key"] == "ext-invoice-1"
    assert stored.completed_at is None


# ----------------------------------------------------------------------
# The durable attempt marker is written under contention, never skipped
# ----------------------------------------------------------------------
async def test_marker_conflict_reloads_then_records_the_attempt(env, monkeypatch):
    invocations: list[str] = []
    task = await env.engine.create("retried marker", owner_agent="sender")
    real = env.engine._record_dispatch_attempt
    conflicts = [1]

    async def once_conflicted(current):
        if conflicts[0]:
            conflicts[0] -= 1
            raise TaskConflictError("simulated concurrent writer")
        return await real(current)

    async def worker(task_record, engine):
        invocations.append(task_record.id)

    monkeypatch.setattr(env.engine, "_record_dispatch_attempt", once_conflicted)
    env.engine.register_worker("sender", worker)

    await env.engine.dispatch_ready()

    assert invocations == [task.id], "one conflict must be retried, not dropped"
    stored = await env.engine.get(task.id)
    assert stored.metadata["dispatch_attempts"] == 1


async def test_persistent_marker_conflict_never_runs_an_unrecorded_worker(env, monkeypatch):
    invocations: list[str] = []
    task = await env.engine.create("contended send", owner_agent="sender")

    async def conflicting(task_record):
        raise TaskConflictError("simulated concurrent writer")

    async def worker(task_record, engine):
        invocations.append(task_record.id)

    monkeypatch.setattr(env.engine, "_record_dispatch_attempt", conflicting)
    env.engine.register_worker("sender", worker)

    dispatched = await env.engine.dispatch_ready()

    assert invocations == [], "a worker must not run without a durable attempt marker"
    assert [item.id for item in dispatched] == [task.id]
    stored = await env.engine.get(task.id)
    assert stored.status is TaskStatus.RUNNING, "the claim stays for the watchdog, never faked"
    assert "dispatch_attempt" not in stored.metadata


# ----------------------------------------------------------------------
# The attempt marker is claim-conditional: only the live RUNNING claim writes it
# ----------------------------------------------------------------------
async def _claim_for_dispatch(env, objective: str = "guarded send"):
    task = await env.engine.create(objective, owner_agent="sender")
    claim = await env.engine._claim(task.id, "dispatch", owner="dispatch")
    assert claim is not None
    return task


async def test_live_claim_records_one_attempt_and_runs_the_worker_once(env):
    invocations: list[str] = []
    task = await _claim_for_dispatch(env)

    async def worker(task_record, engine):
        invocations.append(task_record.id)
        await engine.complete(
            task_record.id, {"ok": True}, [{"source": "fake-service", "ok": True}]
        )

    finished = await env.engine._execute_claimed(task.id, worker, timeout=None, context={})

    assert invocations == [task.id]
    assert finished.status is TaskStatus.COMPLETED
    stored = await env.engine.get(task.id)
    assert stored.metadata["dispatch_attempts"] == 1


@pytest.mark.parametrize("lost", ["lost", "blocked", "replaced"])
async def test_marker_refused_when_the_claim_is_no_longer_live(env, lost):
    invocations: list[str] = []
    task = await _claim_for_dispatch(env)
    if lost == "lost":
        # This runner no longer holds the claim at all.
        env.engine._active_claims.pop(task.id)
    elif lost == "blocked":
        # A recoverer paused the stranded row before the worker started.
        recovered = await DurableTaskEngine(env.settings, EventBus()).recover_interrupted()
        assert [item.id for item in recovered] == [task.id]
        assert recovered[0].status is not TaskStatus.RUNNING
    else:
        # Another runner replaced the lease without this one noticing.
        stored = await env.engine._load(task.id)
        stored.metadata["lease_owner"] = "replacement-runner"
        await env.engine._save(stored)

    async def worker(task_record, engine):
        invocations.append(task_record.id)

    await env.engine._execute_claimed(task.id, worker, timeout=None, context={})

    assert invocations == [], "a worker must not run without a live claim"
    stored = await env.engine.get(task.id)
    assert "dispatch_attempts" not in stored.metadata


async def test_marker_conflict_revalidates_the_claim_before_retrying(env, monkeypatch):
    invocations: list[str] = []
    task = await _claim_for_dispatch(env)
    real = env.engine._record_dispatch_attempt
    calls = [0]

    async def lose_claim_once(current):
        calls[0] += 1
        if calls[0] == 1:
            stored = await env.engine._load(task.id)
            stored.metadata["lease_owner"] = "replacement-runner"
            await env.engine._save(stored)
            raise TaskConflictError("simulated takeover during the marker write")
        return await real(current)

    monkeypatch.setattr(env.engine, "_record_dispatch_attempt", lose_claim_once)

    async def worker(task_record, engine):
        invocations.append(task_record.id)

    await env.engine._execute_claimed(task.id, worker, timeout=None, context={})

    assert calls[0] == 1, "the reload must revalidate the claim, not retry blindly"
    assert invocations == [], "a replaced claim must never run the worker"
    stored = await env.engine.get(task.id)
    assert "dispatch_attempts" not in stored.metadata


async def test_conditional_marker_write_cannot_land_after_a_state_change(env, monkeypatch):
    task = await _claim_for_dispatch(env)
    recovered = await DurableTaskEngine(env.settings, EventBus()).recover_interrupted()
    assert recovered[0].status is TaskStatus.READY
    # Even if the in-memory pre-check is fooled, the conditional UPDATE requires
    # the row to still be RUNNING, so the marker can never land on a moved row.
    monkeypatch.setattr(env.engine, "_live_claim_owner", lambda *args, **kwargs: "dispatch")

    with pytest.raises(TaskConflictError):
        await env.engine._record_dispatch_attempt(await env.engine._load(task.id))

    stored = await env.engine.get(task.id)
    assert "dispatch_attempts" not in stored.metadata


async def test_declarations_and_empty_acks_are_uncertain_not_acknowledged(env):
    declared = await env.engine.create(
        "notify ops", owner_agent="sender", metadata={"delivery": "telegram"}
    )
    await env.engine._claim(declared.id, "dispatch", owner="dispatch")
    empty_ack = await env.engine.create("empty ack", owner_agent="sender")
    await env.engine.checkpoint(empty_ack.id, {"receipt": None})
    await env.engine._claim(empty_ack.id, "dispatch", owner="dispatch")

    restarted = DurableTaskEngine(env.settings, EventBus())
    by_id = {item.id: item for item in await restarted.recover_interrupted()}

    for task_id in (declared.id, empty_ack.id):
        assert by_id[task_id].status is TaskStatus.BLOCKED
        assert "uncertain" in by_id[task_id].metadata["recovery_reason"]


# ----------------------------------------------------------------------
# Crash after external success, before the receipt was recorded
# ----------------------------------------------------------------------
async def test_crash_after_success_before_receipt_restarts_twice_never_replay(env):
    fake = FakeService()
    invocations: list[str] = []

    async def crashing(task_record, engine):
        invocations.append(task_record.id)
        # Intent is durable before the effect: the supported recovery pattern.
        await engine.checkpoint(
            task_record.id,
            {"stage": "dispatching", "idempotency_key": task_record.metadata.get("idempotency_key")},
        )
        fake.send("charge card")  # non-idempotent: a replay is a second charge
        raise ProcessCrash("power loss before the receipt was recorded")

    task = await env.engine.create(
        "charge card",
        owner_agent="sender",
        idempotency_key="ext-charge-1",
        metadata={"approval_state": "pending"},
    )
    approval_id = await _pending_approval(task.id)
    env.engine.register_worker("sender", crashing)

    with pytest.raises(ProcessCrash):
        await env.engine.dispatch_ready()
    assert len(fake.effects) == 1

    async def would_duplicate(task_record, engine):
        invocations.append("replayed")
        fake.send("charge card")
        await engine.complete(
            task_record.id, {"charged": True}, [{"source": "fake-service", "claim": "charged"}]
        )

    runs = await _restart_twice(env, would_duplicate)

    assert [item.id for item in runs[0].recovered] == [task.id]
    assert runs[0].recovered[0].status is TaskStatus.BLOCKED
    assert "uncertain" in runs[0].recovered[0].metadata["recovery_reason"]
    assert "checkpoints" in runs[0].recovered[0].metadata["recovery_reason"]
    assert runs[0].dispatched == [] and runs[1].dispatched == []
    assert invocations == [task.id], "the uncertain operation must not be retried"
    assert len(fake.effects) == 1, "no duplicate external effect"

    stored = await env.engine.get(task.id)
    assert stored.status is TaskStatus.BLOCKED
    assert stored.completed_at is None
    assert stored.evidence == [] and stored.result is None, "no false completion"
    assert stored.metadata["approval_state"] == "pending"
    _assert_approval_untouched(await _approval_row(approval_id), task.id)


# ----------------------------------------------------------------------
# Crash after the receipt was recorded
# ----------------------------------------------------------------------
async def test_crash_after_receipt_restarts_twice_keep_receipt_and_pause(env):
    fake = FakeService()
    invocations: list[str] = []

    async def crashing(task_record, engine):
        invocations.append(task_record.id)
        receipt = fake.send("ship order")
        await engine.checkpoint(
            task_record.id, {"stage": "receipt", "receipt": receipt}
        )
        raise ProcessCrash("power loss after the receipt")

    task = await env.engine.create(
        "ship order", owner_agent="sender", metadata={"approval_state": "pending"}
    )
    approval_id = await _pending_approval(task.id)
    env.engine.register_worker("sender", crashing)

    with pytest.raises(ProcessCrash):
        await env.engine.dispatch_ready()
    assert len(fake.effects) == 1

    async def would_duplicate(task_record, engine):
        invocations.append("replayed")
        fake.send("ship order")
        await engine.complete(
            task_record.id, {"shipped": True}, [{"source": "fake-service", "claim": "shipped"}]
        )

    runs = await _restart_twice(env, would_duplicate)

    assert [item.id for item in runs[0].recovered] == [task.id]
    assert runs[0].recovered[0].status is TaskStatus.BLOCKED
    assert "acknowledged" in runs[0].recovered[0].metadata["recovery_reason"]
    assert runs[0].dispatched == [] and runs[1].dispatched == []
    assert invocations == [task.id]
    assert len(fake.effects) == 1, "no duplicate external effect"

    stored = await env.engine.get(task.id)
    assert stored.status is TaskStatus.BLOCKED
    assert stored.completed_at is None
    assert stored.evidence == [] and stored.result is None, "no false completion"
    checkpoints = await env.engine.checkpoints(task.id)
    assert checkpoints[-1]["state"]["receipt"] == fake.effects[0], "receipt must not be lost"
    _assert_approval_untouched(await _approval_row(approval_id), task.id)


# ----------------------------------------------------------------------
# Explicit reconciliation after review (the only path back to work)
# ----------------------------------------------------------------------
async def test_reviewed_reconciliation_with_the_idempotency_key_has_one_effect(env):
    fake = FakeService()

    async def crashing(task_record, engine):
        key = task_record.metadata["idempotency_key"]
        await engine.checkpoint(task_record.id, {"stage": "dispatching"})
        fake.send("transfer funds", key=key)  # provider dedupes on the key
        raise ProcessCrash("power loss before the receipt was recorded")

    task = await env.engine.create(
        "transfer funds", owner_agent="sender", idempotency_key="ext-transfer-1"
    )
    env.engine.register_worker("sender", crashing)
    with pytest.raises(ProcessCrash):
        await env.engine.dispatch_ready()
    assert len(fake.effects) == 1

    restarted = DurableTaskEngine(env.settings, EventBus())
    recovered = await restarted.recover_interrupted()
    assert [item.id for item in recovered] == [task.id]
    assert recovered[0].status is TaskStatus.BLOCKED

    async def reconcile(task_record, engine):
        key = task_record.metadata["idempotency_key"]
        receipt = fake.send("transfer funds", key=key)
        await engine.complete(
            task_record.id,
            {"receipt": receipt},
            [{"source": "fake-service", "idempotency_key": key, "receipt": receipt}],
        )

    continued = await restarted.continue_task(
        task.id,
        actor="zoe",
        reason="provider dashboard shows the transfer; reconcile with the same key",
        worker=reconcile,
        wait=True,
    )

    assert continued.status is TaskStatus.COMPLETED
    assert len(fake.effects) == 1, "the provider key must absorb the reconciliation call"
    assert fake.calls[-1]["deduplicated"] is True
    assert continued.metadata["continued_by"] == "zoe"


# ----------------------------------------------------------------------
# Crash after the external success with no durable record at all
# ----------------------------------------------------------------------
async def test_crash_after_success_with_no_record_is_not_retried(env):
    fake = FakeService()
    invocations: list[str] = []

    async def crashing(task_record, engine):
        invocations.append(task_record.id)
        fake.send("non-idempotent send")
        raise ProcessCrash("died before recording intent, receipt or result")

    task = await env.engine.create(
        "send notice", owner_agent="sender", metadata={"approval_state": "pending"}
    )
    approval_id = await _pending_approval(task.id)
    env.engine.register_worker("sender", crashing)
    with pytest.raises(ProcessCrash):
        await env.engine.dispatch_ready()
    assert len(fake.effects) == 1

    async def would_duplicate(task_record, engine):
        invocations.append("replayed")
        fake.send("non-idempotent send")
        await engine.complete(
            task_record.id, {"sent": True}, [{"source": "fake-service", "claim": "sent"}]
        )

    runs = await _restart_twice(env, would_duplicate)

    assert [item.id for item in runs[0].recovered] == [task.id]
    assert runs[0].recovered[0].status is TaskStatus.BLOCKED
    assert "uncertain" in runs[0].recovered[0].metadata["recovery_reason"]
    assert "dispatch_attempt" in runs[0].recovered[0].metadata["recovery_reason"]
    assert runs[0].dispatched == [] and runs[1].dispatched == []
    assert invocations == [task.id], "the uncertain operation must not be retried"
    assert len(fake.effects) == 1, "an uncertain non-idempotent operation must not be retried"

    stored = await env.engine.get(task.id)
    assert stored.id == task.id and stored.objective == "send notice", "task identity preserved"
    assert stored.status is TaskStatus.BLOCKED
    assert stored.completed_at is None
    assert stored.evidence == [] and stored.result is None, "no false completion"
    assert stored.metadata["approval_state"] == "pending"
    _assert_approval_untouched(await _approval_row(approval_id), task.id)
