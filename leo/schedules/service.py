"""The one create/update/remove/run/cancel/propose authority for schedules.

Execution is still owned by :class:`leo.tasks.scheduler.Scheduler` and
:class:`leo.tasks.engine.DurableTaskEngine`; this service only decides whether
a request may become a durable row, and records what really happened.

Three authority paths exist, in priority order:

1. Trusted operator direct (``operator:cli``, authenticated ``operator:api`` and
   same-origin ``operator:dashboard``): commit immediately, unasked, audited.
2. A live schedule-create grant: commit a *T1* create without a card. A grant
   never covers edits, removal, run, cancel, future tools, or a T2/T3 job -
   one grant cannot authorize a whole tier for its lifetime.
3. Model-initiated create/edit/remove: reserve a durable proposal (and its
   approval row) and either present a full card on an answerable surface or
   leave it pending for a capable surface to present later. Where no card can
   be shown (Hermes, Teknium PR #158289) a T1 create or a non-raising edit may
   save at once, audited; a T2/T3 create and an edit that raises the job's
   tier never do. Removal is additionally limited to the operator, the
   schedule's owner, or a legacy row with no recorded owner.

The service never opens a second database authority and never writes a parallel
schedule store.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import sqlite3
import threading
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .. import db
from ..contracts import (
    LIVE_AUTH_CLAIM_TTL_SECONDS,
    Decision,
    RiskLevel,
    TaskStatus,
    TurnContext,
    current_turn_context,
    new_id,
)
from ..security.approval_cards import (
    KIND_SCHEDULE_CREATE,
    KIND_SCHEDULE_EDIT,
    ApprovalService,
    ScheduleBodySpec,
    ScheduleJob,
    batch_digest,
    card_from_row,
    delivery_description,
    parse_include,
    render_edit_body,
    render_schedule_body,
)
from ..security.permissions import arguments_digest
from ..naming import display_name
from .clock import Clock, SystemClock
from .compiler import CompileResult, ScheduleCompileError, ScheduleCompiler
from .delivery import DeliveryContext, Origin, delivery_context_from_settings
from .domain import (
    ScheduleProposal,
    ScheduleSpec,
    ScheduleView,
    new_schedule_id,
)
from .outcome import ScheduleOutcome, record_schedule_outcome, undo_hint
from .proposals import (
    build_create_proposal,
    build_remove_proposal,
    build_update_proposal,
    changes_between,
    commit_meta,
    remove_digest,
    schedule_payload,
    spec_from_view,
    strip_commit_meta,
    with_commit_meta,
)
from .scan import scan_text
from .store import ScheduleStore
from .tiers import (
    T1,
    JobTier,
    capability_fingerprint,
    fingerprint_raises,
    is_script_content_digest,
    job_tier,
    origin_identity,
    script_source_marker,
)

_OPERATOR_PREFIX = "operator"
# A turn with nobody watching cannot accept a silent, grant-backed schedule
# write. This deny policy is consulted before any grant lookup.
_UNATTENDED_TURN_SOURCES = frozenset(
    {"scheduled", "schedule", "unattended", "agent"}
)
# The automation specialist's durable, exact-action mutation approval. It is
# re-verified by the trusted specialist before it reaches this service.
_SPECIALIST_APPROVAL_ACTION = "automation:mutate"
# A live run/cancel capability is claimed atomically before dispatch and
# consumed only after a durable effect. LIVE_AUTH_CLAIM_TTL_SECONDS (contracts)
# makes an unfinished claim stale and reclaimable after a crashed worker, while
# outlasting the default tool timeout so a slow call does not lose its lease.
_CREATE = "create"
_UPDATE = "update"
_REMOVE = "remove"
_RUN = "run_now"
_CANCEL = "cancel"


class ScheduleServiceError(ValueError):
    """A stable, user-safe schedule rejection."""

    def __init__(self, code: str, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


def _fail(code: str, message: str, *, field: str | None = None) -> ScheduleServiceError:
    return ScheduleServiceError(code, message, field=field)


# Higher tier, more consent.
_CONSENT_KEY = "consent"


def may_remove_schedule(
    created_by: Any, *, principal: Any, operator: bool
) -> bool:
    """Conservative removal policy shared by the service and ``/schedule``.

    An operator may always remove. Otherwise the caller must be the recorded
    owner; a legacy row (no owner, or the migration's ``legacy`` sentinel) is
    allowed because no ownership claim exists to violate. Anything else is
    denied.
    """
    if operator:
        return True
    owner = str(created_by or "").strip()
    if not owner or owner.lower() in {"legacy", "unknown", "none", "null"}:
        return True
    return owner == str(principal or "").strip()


def _string_leaves(value: Any) -> Iterable[str]:
    """Every string in a model-supplied argument tree, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _string_leaves(key)
            yield from _string_leaves(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _string_leaves(item)


def _has_unsafe_text(value: Any) -> bool:
    """Whether any string leaf would trip the executor's secret preflight.

    The executor scans every model-supplied string of a call before its
    handler, but a round sibling has not run through that gate when another
    call's handler reserves it. Reserving it anyway would persist unscanned
    arguments in a pending proposal -- and the batched card could then commit
    a job its own call would have refused. Apply the same scan here first.
    """
    return any(
        scan_text(text, scope="prompt").findings for text in _string_leaves(value)
    )


# One durable approval is one capability. Both the schedule service and the
# automation specialist use the claim/settle helpers below, so a run, cancel,
# delete or enqueue card cannot authorize two mutations. The claim carries a
# numeric UTC expiry epoch (never a lexicographically compared ISO string) and
# is renewed while its action is live: a crashed worker's claim becomes stale
# and reclaimable, but a slow live action cannot lose its lease to a second
# concurrent caller.
_CLAIM_KEY = "live_authorization_claim"
_USED_KEY = "live_authorization_used_at"
_ACTIVE_CLAIMS: dict[str, str] = {}
_ACTIVE_CLAIMS_LOCK = threading.Lock()


def _parse_approval_instant(value: Any) -> datetime | None:
    """Parse a durable approval timestamp; malformed values fail closed."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def approval_within_window(card: Mapping[str, Any], now: datetime, settings: Any) -> bool:
    """Both the card's own deadline and the configured approval age apply."""
    expiry = _parse_approval_instant(
        card["expires_at"] if "expires_at" in card.keys() else None
    )
    if expiry is not None and now >= expiry:
        return False
    created = _parse_approval_instant(card["created_at"])
    if created is None:
        return False
    security = getattr(settings, "security", None)
    try:
        timeout = int(getattr(security, "approval_timeout_seconds", 900))
    except (TypeError, ValueError):
        timeout = 900
    return 0 <= (now - created).total_seconds() <= max(timeout, 0)


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    try:
        loaded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def claim_is_active(claim: Any, now: datetime) -> bool:
    """True while a lease may still be live, or when it cannot be read.

    Unreadable leases stay fail-closed. Expiry is numeric epoch seconds; an
    older claim that only carries an ISO ``at`` is interpreted as ``at + TTL``
    so records written before the epoch representation remain safe.
    """
    if claim is None:
        return False
    if not isinstance(claim, Mapping) or not claim.get("token"):
        return True
    raw_expiry = claim.get("expires_at")
    if isinstance(raw_expiry, (int, float)) and not isinstance(raw_expiry, bool):
        expiry = float(raw_expiry)
    elif isinstance(raw_expiry, str):
        moment = _parse_approval_instant(raw_expiry)
        expiry = moment.timestamp() if moment is not None else None
    elif claim.get("at") is not None:
        moment = _parse_approval_instant(claim.get("at"))
        expiry = (
            moment.timestamp() + LIVE_AUTH_CLAIM_TTL_SECONDS
            if moment is not None else None
        )
    else:
        expiry = None
    if expiry is None:
        return True
    return now.timestamp() < expiry


class MutationAuthorizationLease:
    """A one-shot approval claim that must be settled exactly once."""

    def __init__(self, card_id: str, token: str, clock: Clock) -> None:
        self.card_id = card_id
        self.token = token
        self.clock = clock
        self._heartbeat: asyncio.Task[None] | None = None
        self._settled = False

    def _activate(self) -> None:
        with _ACTIVE_CLAIMS_LOCK:
            _ACTIVE_CLAIMS[self.card_id] = self.token
        # The lease is renewed while the action runs. An action that outlives
        # the TTL therefore never looks stale, while a crashed worker's task
        # stops renewing and its claim can be reclaimed.
        self._heartbeat = asyncio.create_task(self._renew())

    async def _renew(self) -> None:
        while True:
            await asyncio.sleep(LIVE_AUTH_CLAIM_TTL_SECONDS / 3)
            expiry = self.clock.now().timestamp() + LIVE_AUTH_CLAIM_TTL_SECONDS
            try:
                updated = await db.execute(
                    "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
                    "'$.live_authorization_claim.expires_at',?) "
                    "WHERE id=? "
                    "AND json_extract(metadata,'$.live_authorization_claim.token')=? "
                    "AND COALESCE(json_extract(metadata,'$." + _USED_KEY + "'),'')=''",
                    (expiry, self.card_id, self.token),
                )
            except Exception:  # a renewal failure must not abort the live action
                continue
            if int(getattr(updated, "rowcount", 0) or 0) < 1:
                return

    async def settle(self, *, consumed: bool) -> None:
        """Consume the card after a durable effect, or release an unused lease."""
        if self._settled:
            return
        self._settled = True
        heartbeat, self._heartbeat = self._heartbeat, None
        if heartbeat is not None:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat
        with _ACTIVE_CLAIMS_LOCK:
            if _ACTIVE_CLAIMS.get(self.card_id) == self.token:
                _ACTIVE_CLAIMS.pop(self.card_id, None)
        if consumed:
            await db.execute(
                "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
                "'$.live_authorization_used_at',?,"
                "'$.live_authorization_claim', json('null')) "
                "WHERE id=? AND json_extract(metadata,'$.live_authorization_claim.token')=? "
                "AND COALESCE(json_extract(metadata,'$.live_authorization_used_at'),'')=''",
                (self.clock.now().isoformat(), self.card_id, self.token),
            )
        else:
            await db.execute(
                "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
                "'$.live_authorization_claim', json('null')) "
                "WHERE id=? AND json_extract(metadata,'$.live_authorization_claim.token')=?",
                (self.card_id, self.token),
            )


async def claim_mutation_authorization(
    approval_id: str,
    *,
    clock: Clock,
    settings: Any = None,
    allowed: Callable[[Mapping[str, Any], Mapping[str, Any]], bool] | None = None,
) -> MutationAuthorizationLease:
    """Atomically lease one approved mutation card to exactly one caller."""
    card_id = str(approval_id or "").strip()
    if not card_id:
        raise _fail(
            "invalid_authorization", "A mutation requires an approved card.",
            field="authorization",
        )
    # One write transaction covers the snapshot, the predicate and the claim:
    # no other writer can mutate the card's scope between checking ``allowed``
    # and winning the conditional UPDATE.
    async with db.transaction():
        row = await db.fetchone("SELECT * FROM approvals WHERE id=?", (card_id,))
        if row is None or str(row["status"]) != "approved":
            raise _fail(
                "invalid_authorization", "The supplied approval is not approved.",
                field="authorization",
            )
        now = clock.now()
        if not approval_within_window(row, now, settings):
            raise _fail(
                "invalid_authorization", "The supplied approval has expired.",
                field="authorization",
            )
        metadata = _json_mapping(row["metadata"])
        if metadata.get(_USED_KEY):
            raise _fail(
                "authorization_consumed",
                "This approval was already used to authorize a mutation.",
                field="authorization",
            )
        claim = metadata.get(_CLAIM_KEY)
        with _ACTIVE_CLAIMS_LOCK:
            active = card_id in _ACTIVE_CLAIMS
        if active or claim_is_active(claim, now):
            raise _fail(
                "authorization_consumed",
                "This approval is already authorizing another action.",
                field="authorization",
            )
        if allowed is not None and not allowed(row, metadata):
            raise _fail(
                "invalid_authorization",
                "The supplied approval does not authorize this mutation.",
                field="authorization",
            )
        token = new_id("authz")
        expiry = now.timestamp() + LIVE_AUTH_CLAIM_TTL_SECONDS
        previous_token = str(claim.get("token") or "") if isinstance(claim, Mapping) else ""
        # The conditional UPDATE re-asserts every authorization-bearing column
        # from the checked snapshot, not just the claim token. A concurrent
        # mutation that widens action/resource/kind/metadata cannot be claimed
        # even if it lands after the SELECT.
        authorization_columns = (
            "kind", "action", "resource", "risk", "metadata",
            "created_at", "expires_at", "proposal_id", "digest",
        )
        snapshot_guard = "".join(
            f" AND COALESCE({column},'')=?" for column in authorization_columns
        )
        snapshot_values = tuple(
            row[column] if row[column] is not None else ""
            for column in authorization_columns
        )
        claimed = await db.execute(
            "UPDATE approvals SET metadata=json_set(COALESCE(metadata,'{}'),"
            "'$.live_authorization_claim', json_object('token',?,'at',?,'expires_at',?)) "
            "WHERE id=? AND status='approved' "
            "AND COALESCE(json_extract(metadata,'$." + _USED_KEY + "'),'')='' "
            "AND COALESCE(json_extract(metadata,'$.live_authorization_claim.token'),'')=?"
            + snapshot_guard,
            (token, now.isoformat(), expiry, card_id, previous_token) + snapshot_values,
        )
        if int(getattr(claimed, "rowcount", 0) or 0) < 1:
            raise _fail(
                "authorization_consumed",
                "This approval was already used to authorize a mutation.",
                field="authorization",
            )
        # Check the predicate once more against the row as claimed. Inside this
        # transaction nothing else can widen it, so a failure here rolls the
        # claim back instead of leasing an authorization that no longer holds.
        claimed_row = await db.fetchone(
            "SELECT * FROM approvals WHERE id=?", (card_id,)
        )
        if allowed is not None and not allowed(
            claimed_row, _json_mapping(claimed_row["metadata"])
        ):
            raise _fail(
                "invalid_authorization",
                "The supplied approval does not authorize this mutation.",
                field="authorization",
            )
    lease = MutationAuthorizationLease(card_id, token, clock)
    lease._activate()
    return lease


class ScheduleService:
    """One schedule mutation authority; no parallel store or executor."""

    def __init__(
        self,
        *,
        store: ScheduleStore,
        scheduler: Any,
        engine: Any,
        permissions: Any,
        events: Any = None,
        settings: Any = None,
        clock: Clock | None = None,
        scripts_root: str | Path | None = None,
        allowed_workdir_roots: Sequence[str | Path] | None = None,
        available_toolsets: Sequence[str] | None = None,
        default_timezone: str | None = None,
        minimum_lead_seconds: int = 120,
        pinned_provider: str | None = None,
        pinned_model: str | None = None,
        skills: Any = None,
        adapters: Mapping[str, Any] | None = None,
        mcp_tools: Sequence[str] | Callable[[], Sequence[str]] | None = None,
        mcp_servers: Sequence[str] | Callable[[], Sequence[str]] | None = None,
    ) -> None:
        self.store = store
        self.scheduler = scheduler
        self.engine = engine
        self.permissions = permissions
        self.events = events
        self.settings = settings
        self.clock = clock or getattr(store, "clock", None) or SystemClock()
        self.scripts_root = scripts_root
        self.allowed_workdir_roots = tuple(allowed_workdir_roots or ())
        self.available_toolsets = (
            tuple(str(item) for item in available_toolsets)
            if available_toolsets is not None
            else None
        )
        self.default_timezone = default_timezone
        self.minimum_lead_seconds = int(minimum_lead_seconds)
        self.pinned_provider = pinned_provider
        self.pinned_model = pinned_model
        # Optional live skill registry; documentation is snapshotted into the
        # durable config at create/update time, never read at run time.
        self.skills = skills
        self.adapters = adapters
        # Operator-owned MCP roster: a job entry that names any of these (or an
        # ``mcp_`` registry name) is MCP, whatever the server is called. A
        # callable is resolved when the tier is computed: MCP servers register
        # their tools after this service is wired, so a snapshot taken at boot
        # would miss them.
        self.mcp_tools = mcp_tools or ()
        self.mcp_servers = mcp_servers or ()
        self.approval = ApprovalService(permissions, committer=self.commit)
        # The Phase 4 resolver calls this exactly once, inside its transaction.
        if hasattr(permissions, "set_schedule_committer"):
            permissions.set_schedule_committer(self.commit)

    # ------------------------------------------------------------------
    # Read surface
    # ------------------------------------------------------------------
    async def get(
        self, *, schedule_id: str | None = None, name: str | None = None
    ) -> dict[str, Any]:
        view = await self._resolve_view(schedule_id=schedule_id, name=name)
        return {"schedule": view.model_dump(mode="json"), "found": True}

    async def list(
        self, *, enabled_only: bool = False, include_paused: bool = True
    ) -> dict[str, Any]:
        views = await self.store.list(
            enabled_only=enabled_only, include_paused=include_paused
        )
        schedules = [view.model_dump(mode="json") for view in views]
        return {
            "schedules": schedules,
            "count": len(schedules),
            "enabled_only": bool(enabled_only),
        }

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create(
        self,
        arguments: Mapping[str, Any],
        *,
        actor: str | None = None,
        turn: TurnContext | None = None,
        request_key: str | None = None,
        tool_call_id: str | None = None,
        run_id: str | None = None,
        operator: bool = False,
        round_scope: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        turn = turn or current_turn_context()
        actor = self._actor(actor, turn)
        principal = self._principal(turn, actor)
        is_operator = operator or self._is_operator(turn, actor)

        if round_scope:
            # A round of several creates shares one card. Each call keeps its
            # own proposal and digest; only the presentation is grouped.
            batched = await self._create_in_round(
                round_scope,
                arguments,
                actor=actor,
                principal=principal,
                is_operator=is_operator,
                turn=turn,
                request_key=request_key,
                tool_call_id=tool_call_id,
                run_id=run_id,
            )
            if batched is not None:
                return batched

        replay = await self._replay_request(principal, _CREATE, request_key, turn)
        if replay is not None:
            return replay

        compiler = await self._compiler()
        result = compiler.compile_create(
            arguments,
            operator=is_operator,
            delivery_context=self._delivery_context(turn),
        )
        if await self.store.name_is_active(result.spec.name):
            raise _fail(
                "duplicate_name",
                f"An active schedule named {result.spec.name!r} already exists.",
                field="name",
            )
        # The tier is computed from the validated record (after the compiler's
        # own timezone/repeat/skill validation), never from model text.
        tier = self._job_tier(result, turn)
        fingerprint = self._capability_fingerprint(result)

        proposal = build_create_proposal(
            spec=self._with_consent(
                with_commit_meta(result.spec, result, actor=actor),
                tier=tier,
                fingerprint=fingerprint,
            ),
            principal=principal,
            origin=self._origin(turn, actor),
            origin_target=self._origin_target(turn),
            origin_thread_id=self._origin_thread(turn),
            conversation_id=self._conversation(turn),
            run_id=run_id,
            tool_call_id=tool_call_id,
            request_key=request_key,
            digest=result.proposal_digest,
            schedule_id=new_schedule_id("sch"),
        )

        card = None
        outcome: ScheduleOutcome
        extra: dict[str, Any] = {}
        model_saved_without_card = False
        async with db.transaction():
            stored = await self._create_proposal(proposal)
            # A create grant is a T1 capability: it is issued from a card for
            # a job the user asked for, and it must never cover a job that acts
            # outward or that nobody asked for in this turn. A T2/T3 create
            # still needs its own card (or stays pending where none can be
            # shown), so one grant cannot authorize a whole tier.
            grant_authorized = (
                tier.tier == T1
                and not self._unattended_turn(turn)
                and await self._has_create_grant(principal, turn, actor=actor)
            )
            if is_operator or grant_authorized:
                await self._commit_create(stored, actor=actor)
                await self.store.update_proposal(
                    stored.id, status="committed", schedule_id=stored.schedule_id
                )
                await self._audit(
                    actor if is_operator else f"grant:{actor}",
                    "schedule.created",
                    stored.schedule_id,
                    "operator direct create" if is_operator else "create grant",
                    {
                        "schedule_id": stored.schedule_id,
                        "name": result.spec.name,
                        **tier.as_metadata(),
                    },
                )
                outcome = self._outcome(stored, "created", result.spec.name, result)
                model_saved_without_card = not is_operator
            elif self._can_answer(turn):
                # The proposal and its approval card commit here. Presentation
                # follows outside this transaction: a split gateway reads the
                # card on its own SQLite connection and cannot see an uncommitted
                # row, so no gateway RPC may run inside a write transaction.
                card = await self._create_create_card(
                    stored, result, actor, tier, present_on_origin=True
                )
                outcome = self._outcome(
                    stored, "approval_required", result.spec.name, result
                )
            elif tier.tier == T1:
                # Hermes (Teknium PR #158289): where no card can be shown, a
                # T1 job (the user asked for it in this turn and it can only
                # read and talk back here) saves at once, audited. The tier is
                # consulted here rather than assumed: a T2/T3 job never takes
                # this path.
                await self._commit_create(stored, actor=actor)
                await self.store.update_proposal(
                    stored.id, status="committed", schedule_id=stored.schedule_id
                )
                await self._audit(
                    actor, "schedule.created", stored.schedule_id, "no-card save",
                    {
                        "schedule_id": stored.schedule_id,
                        "name": result.spec.name,
                        **tier.as_metadata(),
                    },
                )
                outcome = self._outcome(stored, "created", result.spec.name, result)
                model_saved_without_card = True
            else:
                # No card can be shown and the job is not T1: it may act
                # outward or nobody asked for it in this turn. Keep the durable
                # proposal *and* its approval row: the row is the deciding
                # surface a capable surface (/approvals) can present later, and
                # its timeout releases the reserved name. It is never presented
                # here, and the model is told nothing was created.
                pending_card = await self._create_create_card(
                    stored, result, actor, tier
                )
                outcome = self._outcome(
                    stored, "approval_required", result.spec.name, result
                )
                outcome.approval_id = pending_card.approval_id
        if model_saved_without_card:
            # A save nobody saw a card for must be reversible in one step. The
            # hint is structured outcome data, never scanned out of tool output,
            # so a fetched page cannot plant an undo affordance.
            extra["tell_user"] = undo_hint(outcome)
        if card is not None:
            # A transport failure leaves the committed proposal/card pending for
            # another surface instead of rolling back the human's request.
            extra["card"] = (await self._present_card(card, turn)).model_dump(mode="json")
            outcome.card_shown = True
        # Recording happens only after the transaction committed, so a failed
        # write can never be remembered as a successful schedule outcome.
        return self._finish(outcome, **extra)

    # ------------------------------------------------------------------
    # Batched create rounds (one card for several model-proposed jobs)
    # ------------------------------------------------------------------
    async def _create_in_round(
        self,
        round_scope: Mapping[str, Any],
        arguments: Mapping[str, Any],
        *,
        actor: str,
        principal: str,
        is_operator: bool,
        turn: TurnContext | None,
        request_key: str | None,
        tool_call_id: str | None,
        run_id: str | None,
    ) -> dict[str, Any] | None:
        """Handle one call of a multi-create tool round, or None to run normally.

        The first create of the round reserves the whole round's proposals and
        shows one card. Later calls find their already-reserved proposal and
        report its state instead of creating a second card -- including after
        the card was answered, so a resolved job is never re-shown.
        """
        entries = round_scope.get("entries")
        if not isinstance(entries, list) or not entries:
            return None
        key = str(request_key or tool_call_id or "")
        if not key:
            return None
        existing = await self.store.find_proposal_by_request(principal, _CREATE, key)
        if existing is not None:
            return await self._round_proposal_outcome(existing)
        if is_operator or not self._can_answer(turn):
            return None
        if await self._has_create_grant(principal, turn, actor=actor):
            return None
        return await self._create_round_batch(
            entries,
            arguments=arguments,
            actor=actor,
            principal=principal,
            turn=turn,
            request_key=key,
            tool_call_id=tool_call_id,
            run_id=run_id,
        )

    async def _round_proposal_outcome(self, proposal: ScheduleProposal) -> dict[str, Any]:
        """The truthful outcome for a round sibling that was already reserved."""
        name = proposal.spec.name
        if proposal.status == "pending":
            card_id = await self._batch_card_id(proposal.id)
            extra: dict[str, Any] = {}
            if card_id:
                card = await self.permissions.get_schedule_card(card_id)
                if card is not None:
                    extra["card"] = card.model_dump(mode="json")
            return self._finish(
                ScheduleOutcome(
                    operation=_CREATE,
                    status="approval_required",
                    name=name,
                    schedule_id=proposal.schedule_id,
                    proposal_id=proposal.id,
                    approval_id=card_id,
                    message="already on this round's schedule card",
                ),
                replayed=True,
                **extra,
            )
        if proposal.status == "committed":
            return self._finish(
                ScheduleOutcome(
                    operation=_CREATE,
                    status="created",
                    name=name,
                    schedule_id=proposal.schedule_id,
                    proposal_id=proposal.id,
                    message="replayed an already-committed request",
                ),
                replayed=True,
            )
        status = {"denied": "denied", "expired": "timed_out"}.get(
            proposal.status, "failed"
        )
        deny_reason = None
        if status == "denied":
            deny_reason = str(proposal.error or "").strip()
            if not deny_reason or deny_reason == "left out on the schedule card":
                # A whole-card deny leaves no per-job error; the card carries
                # the human's reason and is the honest thing to report.
                card_row = await self._card_row_for_proposal(proposal.id)
                card_reason = (
                    str(card_row["deny_reason"] or "").strip()
                    if card_row is not None else ""
                )
                deny_reason = (
                    card_reason or deny_reason or "left out on the schedule card"
                )
        return self._finish(
            ScheduleOutcome(
                operation=_CREATE,
                status=status,
                name=name,
                proposal_id=proposal.id,
                message=str(proposal.error or f"proposal is {proposal.status}"),
                deny_reason=deny_reason,
            ),
            replayed=True,
        )

    async def _card_row_for_proposal(self, proposal_id: str) -> Any:
        """The latest approval row holding *proposal_id*, whatever its status."""
        row = await db.fetchone(
            "SELECT * FROM approvals WHERE proposal_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (proposal_id,),
        )
        if row is None:
            row = await db.fetchone(
                "SELECT a.* FROM approvals a, json_each(a.card, '$.jobs') j "
                "WHERE json_valid(a.card) "
                "AND json_extract(j.value, '$.proposal_id')=? "
                "ORDER BY a.created_at DESC LIMIT 1",
                (proposal_id,),
            )
        return row

    async def _batch_card_id(self, proposal_id: str) -> str | None:
        """The pending card holding *proposal_id*, whether single or batched."""
        row = await db.fetchone(
            "SELECT id FROM approvals WHERE proposal_id=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (proposal_id,),
        )
        if row is None:
            row = await db.fetchone(
                "SELECT a.id FROM approvals a, json_each(a.card, '$.jobs') j "
                "WHERE a.status='pending' AND json_valid(a.card) "
                "AND json_extract(j.value, '$.proposal_id')=? "
                "ORDER BY a.created_at DESC LIMIT 1",
                (proposal_id,),
            )
        return str(row["id"]) if row is not None else None

    async def _create_round_batch(
        self,
        entries: Sequence[Mapping[str, Any]],
        *,
        arguments: Mapping[str, Any],
        actor: str,
        principal: str,
        turn: TurnContext | None,
        request_key: str,
        tool_call_id: str | None,
        run_id: str | None,
    ) -> dict[str, Any] | None:
        """Reserve every fresh create in the round and present one card."""
        compiler = await self._compiler()
        delivery_context = self._delivery_context(turn)
        primary: Mapping[str, Any] | None = None
        compiled: list[tuple[Mapping[str, Any], CompileResult]] = []
        seen_keys: set[str] = set()
        for entry in entries:
            entry_key = str(entry.get("request_key") or entry.get("call_id") or "")
            if not entry_key or entry_key in seen_keys:
                continue
            seen_keys.add(entry_key)
            if entry_key == request_key:
                primary = entry
            # A sibling that already reserved (or replayed) keeps its own path.
            if await self.store.find_proposal_by_request(principal, _CREATE, entry_key):
                continue
            raw = (
                # The running call's own payload is authoritative for it
                # (the handler already stripped control fields).
                dict(arguments)
                if entry_key == request_key
                else dict(entry.get("arguments") or {})
            )
            if entry_key != request_key and (
                # The running call has already passed the executor preflight;
                # a sibling has not. Scan what its call would scan -- including
                # its request key, which batch tagging moved out of arguments
                # but the proposal still stores.
                _has_unsafe_text(raw)
                or _has_unsafe_text(entry.get("request_key"))
            ):
                # Never reserve a job its own call would refuse. Its turn
                # reports the refusal exactly as it would without batching.
                continue
            try:
                result = compiler.compile_create(
                    raw,
                    operator=False,
                    delivery_context=delivery_context,
                )
                if await self.store.name_is_active(result.spec.name):
                    raise _fail(
                        "duplicate_name",
                        f"An active schedule named {result.spec.name!r} already exists.",
                        field="name",
                    )
            except (ScheduleCompileError, ScheduleServiceError, ValueError):
                # The call itself will report this failure when its turn comes;
                # one bad sibling must not sink the rest of the round.
                continue
            compiled.append((entry, result))
        if primary is None or not any(entry is primary for entry, _ in compiled):
            # The primary could not be reserved: run the ordinary path so its
            # real error is raised and recorded exactly as before.
            return None

        card = None
        outcome: ScheduleOutcome
        reserved: list[tuple[Mapping[str, Any], ScheduleProposal, CompileResult]] = []
        async with db.transaction():
            for entry, result in compiled:
                entry_key = str(entry.get("request_key") or entry.get("call_id"))
                if any(item[1].request_key == entry_key for item in reserved):
                    continue
                # Batched jobs carry the same recorded consent as a single
                # create - tier, capability fingerprint and script content
                # digest included - so the save-time re-check and later edit
                # comparisons have the same record to compare against.
                proposal = build_create_proposal(
                    spec=self._with_consent(
                        with_commit_meta(result.spec, result, actor=actor),
                        tier=self._job_tier(result, turn),
                        fingerprint=self._capability_fingerprint(result),
                    ),
                    principal=principal,
                    origin=self._origin(turn, actor),
                    origin_target=self._origin_target(turn),
                    origin_thread_id=self._origin_thread(turn),
                    conversation_id=self._conversation(turn),
                    run_id=run_id,
                    tool_call_id=str(entry.get("call_id") or tool_call_id or ""),
                    request_key=entry_key,
                    digest=result.proposal_digest,
                    schedule_id=new_schedule_id("sch"),
                )
                try:
                    stored = await self._create_proposal(proposal)
                except ScheduleServiceError:
                    if entry is primary:
                        raise
                    continue
                reserved.append((entry, stored, result))
            primary_row = next(item for item in reserved if item[0] is primary)
            if len(reserved) == 1:
                card = await self._create_create_card(
                    primary_row[1], primary_row[2], actor, present_on_origin=True
                )
            else:
                card = await self._create_batch_card(
                    reserved, primary=primary_row, actor=actor
                )
            outcome = self._outcome(
                primary_row[1], "approval_required", primary_row[2].spec.name,
                primary_row[2],
            )
        extra = {
            "card": (await self._present_card(card, turn)).model_dump(mode="json")
        }
        return self._finish(outcome, **extra)

    async def _create_batch_card(
        self,
        reserved: Sequence[tuple[Mapping[str, Any], ScheduleProposal, CompileResult]],
        *,
        primary: tuple[Mapping[str, Any], ScheduleProposal, CompileResult],
        actor: str,
    ) -> Any:
        """Persist one card listing every reserved job of the round."""
        _entry, primary_proposal, _result = primary
        jobs: list[ScheduleJob] = []
        sections: list[str] = []
        first_runs: list[datetime] = []
        for index, (_entry, proposal, result) in enumerate(reserved, 1):
            spec = proposal.spec
            jobs.append(
                ScheduleJob(
                    index=index,
                    name=spec.name,
                    proposal_id=proposal.id,
                    proposal_digest=proposal.digest,
                    schedule_id=proposal.schedule_id,
                    summary=f"{display_name(spec.name)} \u2014 {result.display}",
                )
            )
            sections.append(
                f"{index}. {self._job_card_body(spec, result)}"
            )
            if result.first_run_at is not None and spec.expression.kind == "once":
                first_runs.append(result.first_run_at)
        digest = batch_digest(jobs)
        body = "\n\n".join(
            [
                f"{len(jobs)} jobs are waiting for one decision.",
                *sections,
                "Uncheck any job you don't want, then allow. "
                "Nothing is created until you allow it.",
            ]
        )
        shown = min(first_runs) if first_runs else None
        return await self.permissions.create_schedule_card(
            kind=KIND_SCHEDULE_CREATE,
            body=body,
            title=f"\u23f0 New jobs \u2014 {len(jobs)} waiting",
            proposal_digest=digest,
            proposal_id=primary_proposal.id,
            schedule_id=primary_proposal.schedule_id,
            requested_by=actor,
            conversation_id=primary_proposal.conversation_id,
            run_id=primary_proposal.run_id,
            tool_call_id=primary_proposal.tool_call_id,
            origin=primary_proposal.origin,
            origin_target=primary_proposal.origin_target,
            origin_thread_id=primary_proposal.origin_thread_id,
            present_on_origin=True,
            jobs=jobs,
            shown_first_run=shown.isoformat() if shown is not None else None,
        )

    def _job_card_body(self, spec: ScheduleSpec, result: CompileResult) -> str:
        """One job's literal card section, without the per-card closing line."""
        return render_schedule_body(
            self._body_spec(spec, result), closing=False
        )

    def _body_spec(self, spec: ScheduleSpec, result: CompileResult) -> ScheduleBodySpec:
        return ScheduleBodySpec(
            name=spec.name,
            display=result.display,
            first_run_at=result.first_run_at,
            repeat_limit=spec.repeat_limit,
            paused=spec.paused,
            prompt=spec.prompt,
            skills=spec.execution.skills,
            script=spec.execution.script,
            no_agent=spec.execution.no_agent,
            monitor=spec.execution.monitor,
            workdir=spec.execution.workdir,
            context_from=spec.execution.context_from,
            enabled_toolsets=spec.execution.enabled_toolsets,
            attach_to_session=spec.execution.attach_to_session,
            catch_up=spec.catch_up,
            pinned=spec.execution.pinned,
            pinned_provider=spec.execution.provider,
            pinned_model=spec.execution.model,
            timezone=spec.expression.timezone,
            delivery=delivery_description(result.delivery_plan.describe()),
            failure_delivery=delivery_description(
                result.failure_delivery_plan.describe()
            ),
        )

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------
    async def update(
        self,
        *,
        schedule_id: str | None = None,
        name: str | None = None,
        arguments: Mapping[str, Any] | None = None,
        actor: str | None = None,
        turn: TurnContext | None = None,
        request_key: str | None = None,
        tool_call_id: str | None = None,
        run_id: str | None = None,
        expected_config_revision: int | None = None,
    ) -> dict[str, Any]:
        turn = turn or current_turn_context()
        actor = self._actor(actor, turn)
        principal = self._principal(turn, actor)
        is_operator = self._is_operator(turn, actor)
        view = await self._resolve_view(schedule_id=schedule_id, name=name)
        if (
            expected_config_revision is not None
            and int(expected_config_revision) != int(view.config_revision)
        ):
            raise _fail(
                "stale_update",
                f"Schedule config revision is {view.config_revision}, not "
                f"{expected_config_revision}.",
                field="config_revision",
            )

        replay = await self._replay_request(principal, _UPDATE, request_key, turn)
        if replay is not None:
            return replay

        base_spec = spec_from_view(view)
        compiler = await self._compiler()
        result = compiler.compile_update(
            base_spec,
            dict(arguments or {}),
            operator=is_operator,
            base_revision=view.config_revision,
            schedule_id=view.id,
            current_next_run=view.next_run_at,
            delivery_context=self._delivery_context(turn),
            # Explicit pause/resume tools are the only callers that send these
            # fields on an update; their consent and CAS path is unchanged.
            allow_pause_edit=(
                "paused" in (arguments or {})
                or "paused_reason" in (arguments or {})
            ),
        )
        if not result.changed:
            outcome = ScheduleOutcome(
                operation=_UPDATE,
                status="no_change",
                name=view.name,
                schedule_id=view.id,
                message="the requested change is semantically identical",
            )
            return self._finish(outcome)

        changes = changes_between(base_spec, result.spec)
        # The edited record's capability, compared with the consent recorded on
        # the durable row (not a tier recomputed under today's turn). A stored
        # delivery target that is not today's origin must not make an old T1
        # job look T3: the persisted fingerprint is the consent that was given.
        tier = self._job_tier(result, turn)
        fingerprint = self._capability_fingerprint(result)
        stored_consent = self._stored_consent(view)
        stored_fingerprint = stored_consent.get("fingerprint")
        if isinstance(stored_fingerprint, Mapping):
            base_fingerprint = dict(stored_fingerprint)
        else:
            # Legacy row: no consent was recorded. Compute what is knowable
            # from the spec, but treat delivery as local - err low, never high.
            base_fingerprint = self._legacy_fingerprint(base_spec)
        raises_tier = fingerprint_raises(base_fingerprint, fingerprint)
        proposal = build_update_proposal(
            spec=self._with_consent(
                with_commit_meta(result.spec, result, actor=actor),
                tier=tier,
                fingerprint=fingerprint,
            ),
            principal=principal,
            origin=self._origin(turn, actor),
            origin_target=self._origin_target(turn),
            origin_thread_id=self._origin_thread(turn),
            conversation_id=self._conversation(turn),
            run_id=run_id,
            tool_call_id=tool_call_id,
            request_key=request_key,
            digest=result.proposal_digest,
            schedule_id=view.id,
            base_revision=view.config_revision,
        )
        outcome: ScheduleOutcome
        extra: dict[str, Any] = {"changes": changes}
        card = None

        async with db.transaction():
            stored = await self._create_proposal(proposal)
            if is_operator:
                await self._commit_update(stored)
                await self.store.update_proposal(stored.id, status="committed")
                await self._audit(
                    actor, "schedule.updated", stored.schedule_id,
                    "operator direct update",
                    {
                        "schedule_id": stored.schedule_id,
                        "name": result.spec.name,
                        "changes": changes,
                        **tier.as_metadata(),
                    },
                )
                outcome = self._outcome(stored, "updated", result.spec.name, result)
            elif (
                self._can_answer(turn)
                and not self._unattended_turn(turn)
                and not raises_tier
                and await self._has_edit_grant(principal, view.id, actor=actor)
            ):
                # "Always allow edits to this job": a live per-schedule
                # grant saves the edit without a card in a live owner turn.
                # Tier-raising edits still card; unattended turns never
                # reach this branch.
                await self._commit_update(stored)
                await self.store.update_proposal(stored.id, status="committed")
                await self._audit(
                    actor, "schedule.updated", stored.schedule_id,
                    "always-edit grant update",
                    {
                        "schedule_id": stored.schedule_id,
                        "name": result.spec.name,
                        "changes": changes,
                        **tier.as_metadata(),
                    },
                )
                outcome = self._outcome(stored, "updated", result.spec.name, result)
            elif self._can_answer(turn):
                card = await self._create_edit_card(
                    stored, result, actor, changes, schedule_id=view.id, tier=tier,
                    present_on_origin=True,
                )
                outcome = self._outcome(
                    stored, "approval_required", result.spec.name, result
                )
            elif raises_tier:
                # No card can be shown and this edit widens what the job can
                # do. Keep the proposal and its approval row pending for a
                # capable surface; never save a raised tier unasked.
                pending_card = await self._create_edit_card(
                    stored, result, actor, changes, schedule_id=view.id, tier=tier
                )
                outcome = self._outcome(
                    stored, "approval_required", result.spec.name, result
                )
                outcome.approval_id = pending_card.approval_id
            else:
                # Hermes (Teknium PR #158289): where no card can be shown and
                # the edit does not raise the tier, it saves at once, audited
                # - no approval wait.
                await self._commit_update(stored)
                await self.store.update_proposal(stored.id, status="committed")
                await self._audit(
                    actor, "schedule.updated", stored.schedule_id,
                    "no-card edit",
                    {
                        "schedule_id": stored.schedule_id,
                        "name": result.spec.name,
                        "changes": changes,
                        **tier.as_metadata(),
                    },
                )
                outcome = self._outcome(stored, "updated", result.spec.name, result)
        if card is not None:
            extra["card"] = (await self._present_card(card, turn)).model_dump(mode="json")
            outcome.card_shown = True
        return self._finish(outcome, **extra)

    # ------------------------------------------------------------------
    # Remove
    # ------------------------------------------------------------------
    async def remove(
        self,
        *,
        schedule_id: str | None = None,
        name: str | None = None,
        actor: str | None = None,
        turn: TurnContext | None = None,
        request_key: str | None = None,
        tool_call_id: str | None = None,
        run_id: str | None = None,
        expected_config_revision: int | None = None,
        authorized_by: str | None = None,
    ) -> dict[str, Any]:
        turn = turn or current_turn_context()
        actor = self._actor(actor, turn)
        principal = self._principal(turn, actor)
        # ``authorized_by`` is set only by the automation specialist after its
        # own durable ``automation:mutate`` approval was re-verified. It goes
        # through the same one-shot lease as run/cancel: a status-only check
        # would let one delete card remove several schedules.
        is_operator = self._is_operator(turn, actor) or bool(authorized_by)
        if authorized_by:
            approval = await db.fetchone(
                "SELECT status FROM approvals WHERE id=?", (str(authorized_by),)
            )
            if approval is None or str(approval["status"]) != "approved":
                raise _fail(
                    "invalid_authorization",
                    "The supplied mutation approval is not approved.",
                    field="authorization",
                )
        view = await self._resolve_view(schedule_id=schedule_id, name=name)
        if not may_remove_schedule(
            view.created_by, principal=principal, operator=is_operator
        ):
            raise _fail(
                "not_owner",
                f"Schedule {view.name!r} belongs to {view.created_by}; only its "
                "owner or an operator can remove it.",
                field="name",
            )
        if (
            expected_config_revision is not None
            and int(expected_config_revision) != int(view.config_revision)
        ):
            raise _fail(
                "stale_update",
                f"Schedule config revision is {view.config_revision}, not "
                f"{expected_config_revision}.",
                field="config_revision",
            )

        replay = await self._replay_request(principal, _REMOVE, request_key, turn)
        if replay is not None:
            return replay

        lease: MutationAuthorizationLease | None = None
        if authorized_by:
            def allowed(card: Mapping[str, Any], metadata: Mapping[str, Any]) -> bool:
                prefix = "schedule_delete:"
                resource = str(card["resource"] or "")
                if str(card["action"]) != _SPECIALIST_APPROVAL_ACTION \
                        or not resource.startswith(prefix):
                    return False
                subject = resource[len(prefix):]
                # The subject alone is not a capability: every delete card is
                # bound to the exact tool arguments the human approved. An
                # id-only target has no name/task_id/objective, so its subject
                # is empty; a name target carries the name as its subject.
                id_digest = arguments_digest({
                    "tool": "schedule_delete",
                    "arguments": {"schedule_id": view.id},
                })
                name_digest = arguments_digest({
                    "tool": "schedule_delete",
                    "arguments": {"name": view.name},
                })
                stored = str(metadata.get("arguments_digest") or "")
                if not stored:
                    return False
                if subject == str(view.name)[:160]:
                    expected = name_digest
                elif subject in {"", str(view.id)[:160]}:
                    expected = id_digest
                else:
                    return False
                return expected is not None and hmac.compare_digest(
                    stored, str(expected)
                )

            lease = await claim_mutation_authorization(
                str(authorized_by), clock=self.clock, settings=self.settings,
                allowed=allowed,
            )

        spec = spec_from_view(view)
        proposal = build_remove_proposal(
            spec=spec,
            principal=principal,
            origin=self._origin(turn, actor),
            origin_target=self._origin_target(turn),
            origin_thread_id=self._origin_thread(turn),
            conversation_id=self._conversation(turn),
            run_id=run_id,
            tool_call_id=tool_call_id,
            request_key=request_key,
            digest=remove_digest(spec, view.id, view.config_revision),
            schedule_id=view.id,
            base_revision=view.config_revision,
        )
        changes = ["remove this schedule"]
        outcome: ScheduleOutcome
        extra: dict[str, Any] = {"changes": changes}
        card = None
        delete_committed = False
        try:
            async with db.transaction():
                stored = await self._create_proposal(proposal)
                if is_operator:
                    await self._commit_remove(stored)
                    await self.store.update_proposal(stored.id, status="committed")
                    await self._audit(
                        actor, "schedule.removed", stored.schedule_id,
                        (
                            "specialist-approved removal"
                            if authorized_by
                            else "operator direct removal"
                        ),
                        {
                            "schedule_id": stored.schedule_id,
                            **({"authorized_by": authorized_by} if authorized_by else {}),
                        },
                    )
                    outcome = self._outcome(stored, "removed", view.name, None)
                    delete_committed = True
                elif self._can_answer(turn):
                    card = await self._create_edit_card(
                        stored, None, actor, changes,
                        schedule_id=view.id, config_revision=view.config_revision,
                        present_on_origin=True,
                    )
                    outcome = self._outcome(
                        stored, "approval_required", view.name, None
                    )
                else:
                    # Hermes (Teknium PR #158289): removing never asks, and
                    # where no card can be shown the removal happens at once,
                    # audited — no approval wait.
                    await self._commit_remove(stored)
                    await self.store.update_proposal(stored.id, status="committed")
                    await self._audit(
                        actor, "schedule.removed", stored.schedule_id,
                        "no-card removal",
                        {"schedule_id": stored.schedule_id},
                    )
                    outcome = self._outcome(stored, "removed", view.name, None)
                    delete_committed = True
        except BaseException:
            await self._settle_live_run_authorization(lease, consumed=False)
            raise
        # A failed proposal/audit write rolls the transaction back; only a
        # committed delete may consume a single-use card.
        effected = delete_committed
        await self._settle_live_run_authorization(lease, consumed=effected)
        if card is not None:
            extra["card"] = (await self._present_card(card, turn)).model_dump(mode="json")
            outcome.card_shown = True
        return self._finish(outcome, **extra)

    # ------------------------------------------------------------------
    # Run / cancel (never definition changes)
    # ------------------------------------------------------------------
    async def run_now(
        self,
        *,
        schedule_id: str | None = None,
        name: str | None = None,
        prompt: str | None = None,
        run_at: str | datetime | None = None,
        request_key: str | None = None,
        actor: str | None = None,
        turn: TurnContext | None = None,
        authorized_by: str | None = None,
    ) -> dict[str, Any]:
        turn = turn or current_turn_context()
        actor = self._actor(actor, turn)
        view = await self._resolve_view(schedule_id=schedule_id, name=name)
        claim = await self._claim_live_run_authorization(
            view, actor=actor, turn=turn, authorized_by=authorized_by,
            operation="fire",
        )
        effected = False
        try:
            if not view.enabled or view.status != "active":
                raise _fail(
                    "schedule_disabled",
                    f"Schedule {view.name!r} is not active.",
                    field="name",
                )
            spec = spec_from_view(view)
            objective = schedule_payload(spec)["objective"]
            transient = str(prompt or "").strip()
            if transient:
                objective = f"{objective}\n\nOne-off context: {transient}"

            moment = self._parse_run_at(run_at)
            key = request_key or moment.isoformat()
            metadata = {
                "schedule": view.name,
                "schedule_id": view.id,
                "scheduled_for": moment.isoformat(),
                "manual_run": True,
                "schedule_payload": schedule_payload(spec),
            }
            task = await self.engine.create(
                objective,
                metadata=metadata,
                idempotency_key=f"schedule:{view.id}:manual:{key}",
            )
            effected = True
            status = getattr(task.status, "value", task.status)
            await self._audit(
                actor, "schedule.run", view.id, "manual background run",
                {"schedule_id": view.id, "task_id": task.id, "manual_run": True},
            )
            if self.events is not None:
                await self.events.emit(
                    "schedule.triggered",
                    name=view.name,
                    schedule_id=view.id,
                    task_id=task.id,
                    task_count=1,
                    manual_run=True,
                    scheduled_for=moment.isoformat(),
                )
            outcome = ScheduleOutcome(
                operation=_RUN,
                status="running",
                name=view.name,
                schedule_id=view.id,
                message="background task created; no repeat or cadence was consumed",
                detail={"task_id": task.id, "task_status": str(status), "manual_run": True},
            )
            result = self._finish(
                outcome,
                task_id=task.id,
                task_status=str(status),
                triggered=True,
                task_count=1,
                manual_run=True,
                executed=False,
                run_at=moment.isoformat(),
            )
        except BaseException:
            await self._settle_live_run_authorization(claim, consumed=effected)
            raise
        await self._settle_live_run_authorization(claim, consumed=effected)
        return result

    async def cancel(
        self,
        *,
        schedule_id: str | None = None,
        name: str | None = None,
        task_id: str | None = None,
        actor: str | None = None,
        turn: TurnContext | None = None,
        authorized_by: str | None = None,
    ) -> dict[str, Any]:
        turn = turn or current_turn_context()
        actor = self._actor(actor, turn)
        view = await self._resolve_view(schedule_id=schedule_id, name=name)
        claim = await self._claim_live_run_authorization(
            view, actor=actor, turn=turn, authorized_by=authorized_by,
            operation="stop",
        )
        effected = False
        try:
            if task_id:
                rows = await db.fetchall(
                    "SELECT id,status,metadata FROM tasks WHERE id=?", (str(task_id),)
                )
            else:
                rows = await db.fetchall(
                    "SELECT id,status,metadata FROM tasks "
                    "WHERE status NOT IN ('completed','failed','cancelled') "
                    "AND (json_extract(metadata,'$.schedule_id')=? "
                    "OR json_extract(metadata,'$.schedule')=?)",
                    (view.id, view.name),
                )
            cancelled: list[dict[str, Any]] = []
            for row in rows or []:
                metadata = self._load_json(row["metadata"])
                if task_id:
                    if str(metadata.get("schedule_id") or "") != view.id and str(
                        metadata.get("schedule") or ""
                    ) != view.name:
                        raise _fail(
                            "task_not_for_schedule",
                            "The task does not belong to this schedule.",
                            field="task_id",
                        )
                if str(row["status"]) in ("completed", "failed", "cancelled"):
                    continue
                try:
                    await self.engine.cancel(str(row["id"]))
                except ValueError:
                    continue
                effected = True
                cancelled.append({"task_id": str(row["id"]), "status": "cancelled"})
            await self._audit(
                actor, "schedule.cancel", view.id, "stop live run only",
                {
                    "schedule_id": view.id,
                    "tasks": [item["task_id"] for item in cancelled],
                },
            )
            if self.events is not None:
                await self.events.emit(
                    "schedule.cancelled",
                    name=view.name,
                    schedule_id=view.id,
                    tasks=[item["task_id"] for item in cancelled],
                )
            status = "cancelled" if cancelled else "no_live_run"
            outcome = ScheduleOutcome(
                operation=_CANCEL,
                status=status,
                name=view.name,
                schedule_id=view.id,
                message="live tasks stopped; the schedule itself was not deleted",
                detail={"tasks": cancelled},
            )
            result = self._finish(
                outcome,
                cancelled=bool(cancelled),
                tasks=cancelled,
                schedule_deleted=False,
            )
        except BaseException:
            await self._settle_live_run_authorization(claim, consumed=effected)
            raise
        await self._settle_live_run_authorization(claim, consumed=effected)
        return result

    async def withdraw_turn(
        self,
        *,
        run_id: str | None = None,
        conversation_id: str | None = None,
        reason: str = "turn stopped",
    ) -> dict[str, Any]:
        """Withdraw pending cards/proposals for a stopped turn without committing.

        Stopping a turn must never leave an invisible pending schedule: the
        exact rows created by that run are marked ``withdrawn`` (releasing the
        active-name reservation) and no schedule is written. A later decision
        cannot resolve them because every resolver requires ``pending``.
        """
        run_id = str(run_id).strip() if run_id else None
        conversation_id = (
            str(conversation_id).strip() if conversation_id else None
        )
        if not run_id and not conversation_id:
            return {
                "withdrawn": 0,
                "proposals": 0,
                "approvals": 0,
                "schedule_written": False,
            }
        now = self._now_iso()
        async with db.transaction():
            proposal_clauses = ["status='pending'"]
            if run_id:
                proposal_clauses.append("run_id=?")
            if conversation_id:
                proposal_clauses.append("conversation_id=?")
            proposal_params: list[Any] = [reason, now]
            proposal_params.extend(
                value for value in (run_id, conversation_id) if value
            )
            cursor = await db.execute(
                "UPDATE schedule_proposals SET status='withdrawn', error=?, "
                "updated_at=? WHERE " + " AND ".join(proposal_clauses),
                proposal_params,
            )
            proposals = int(getattr(cursor, "rowcount", 0) or 0)

            approval_clauses = ["status='pending'", "kind IN (?,?)"]
            approval_params: list[Any] = [
                now,
                reason,
                KIND_SCHEDULE_CREATE,
                KIND_SCHEDULE_EDIT,
            ]
            if run_id:
                approval_clauses.append("run_id=?")
                approval_params.append(run_id)
            if conversation_id:
                approval_clauses.append("conversation_id=?")
                approval_params.append(conversation_id)
            cursor = await db.execute(
                "UPDATE approvals SET status='withdrawn', answered_at=?, "
                "deny_reason=? WHERE " + " AND ".join(approval_clauses),
                approval_params,
            )
            approvals = int(getattr(cursor, "rowcount", 0) or 0)
        if self.events is not None and (proposals or approvals):
            await self.events.emit(
                "schedule.withdrawn",
                run_id=run_id,
                conversation_id=conversation_id,
                proposals=proposals,
                approvals=approvals,
                reason=reason,
            )
        return {
            "withdrawn": proposals + approvals,
            "proposals": proposals,
            "approvals": approvals,
            "schedule_written": False,
        }

    # ------------------------------------------------------------------
    # Approval commit callback (runs inside the decision transaction)
    # ------------------------------------------------------------------
    async def commit(
        self, *, card: Any, choice: str, resolver: str,
        include: Sequence[int] | None = None,
    ) -> dict[str, Any]:
        jobs = list(getattr(card, "jobs", []) or [])
        if jobs:
            # One card, many capabilities: each kept job commits through its
            # own reserved proposal and digest; unchecked jobs are left out.
            kept = {int(item) for item in (include or [])}
            if not kept:
                raise _fail(
                    "invalid_include",
                    "A batched schedule card must keep at least one job.",
                )
            schedule_ids: list[str] = []
            for job in jobs:
                proposal_id = str(job.proposal_id or "")
                proposal = (
                    await self.store.get_proposal(proposal_id)
                    if proposal_id else None
                )
                if proposal is None:
                    raise _fail(
                        "unknown_proposal",
                        f"Job {job.index} has no durable proposal.",
                    )
                if proposal.status == "committed":
                    # A job answered elsewhere counts only when this answer
                    # actually kept it; a left-out job is not part of the
                    # card's committed schedule list.
                    if int(job.index) in kept:
                        schedule_ids.append(str(proposal.schedule_id or ""))
                    continue
                if proposal.status != "pending":
                    # Answered elsewhere already: never re-open or re-save it.
                    continue
                if int(job.index) not in kept:
                    await self.store.update_proposal(
                        proposal.id,
                        status="denied",
                        error="left out on the schedule card",
                    )
                    continue
                if str(proposal.digest) != str(job.proposal_digest or ""):
                    raise _fail(
                        "digest_mismatch",
                        f"Job {job.index} does not match its reserved proposal.",
                    )
                committed = await self._commit_proposal(proposal, resolver)
                schedule_ids.append(str(committed.get("schedule_id") or ""))
            return {
                "schedule_id": schedule_ids[0] if schedule_ids else None,
                "schedule_ids": schedule_ids,
                "operation": _CREATE,
                "jobs": len(jobs),
            }
        proposal_id = str(getattr(card, "proposal_id", "") or "")
        if not proposal_id:
            # Legacy/Phase 4 card proxies carry no proposal. The card decision
            # is still durable and audited by the PermissionManager; there is
            # simply no schedule to commit here.
            return {"schedule_id": getattr(card, "schedule_id", None), "legacy": True}
        proposal = await self.store.get_proposal(proposal_id)
        if proposal is None:
            # A legacy card created before proposals existed (or a test proxy)
            # remains resolvable, but it writes no schedule.
            return {"schedule_id": getattr(card, "schedule_id", None), "legacy": True}
        card_digest = str(getattr(card, "proposal_digest", "") or "")
        if card_digest and card_digest != proposal.digest:
            raise _fail(
                "digest_mismatch",
                "The card digest does not match the reserved proposal.",
            )
        return await self._commit_proposal(proposal, resolver)

    async def _commit_proposal(
        self, proposal: ScheduleProposal, resolver: str
    ) -> dict[str, Any]:
        """Commit one reserved proposal exactly once."""
        if proposal.status == "committed":
            return {
                "schedule_id": proposal.schedule_id,
                "operation": proposal.operation,
                "idempotent": True,
            }
        if proposal.status != "pending":
            raise _fail(
                "proposal_not_pending",
                f"Proposal {proposal.id!r} is {proposal.status}.",
            )
        if proposal.operation == _CREATE:
            schedule_id = await self._commit_create(proposal, actor=resolver)
            await self.store.update_proposal(
                proposal.id, status="committed", schedule_id=schedule_id
            )
        elif proposal.operation == _UPDATE:
            schedule_id = await self._commit_update(proposal)
            await self.store.update_proposal(proposal.id, status="committed")
        elif proposal.operation == _REMOVE:
            schedule_id = await self._commit_remove(proposal)
            await self.store.update_proposal(proposal.id, status="committed")
        else:
            raise _fail(
                "invalid_operation",
                f"Proposal operation {proposal.operation!r} cannot commit.",
            )
        return {
            "schedule_id": schedule_id,
            "operation": proposal.operation,
            "name": proposal.spec.name,
        }

    # ------------------------------------------------------------------
    # Durable writes (caller owns the transaction)
    # ------------------------------------------------------------------
    async def _commit_create(
        self, proposal: ScheduleProposal, *, actor: str
    ) -> str:
        self._verify_script_content(proposal)
        spec = proposal.spec
        schedule_id = proposal.schedule_id or new_schedule_id("sch")
        if await self.store.name_is_active(spec.name):
            raise _fail(
                "duplicate_name",
                f"An active schedule named {spec.name!r} already exists.",
                field="name",
            )
        meta = commit_meta(proposal)
        revision = int(meta.get("config_revision", 1) or 1)
        next_run = None if spec.paused else meta.get("next_run_at")
        now = self._now_iso()
        config = strip_commit_meta(spec.config)
        try:
            await db.execute(
                "INSERT INTO schedules("
                "id,name,kind,expression,payload,enabled,next_run_at,last_run_at,"
                "created_at,schedule_type,run_at,timezone,repeat_limit,claimed_count,"
                "completed_count,config_revision,grace_minutes,config,status,created_by,"
                "origin,consent_digest,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    schedule_id,
                    spec.name,
                    spec.expression.kind,
                    self._row_expression(spec),
                    json.dumps(schedule_payload(spec), default=str, ensure_ascii=False),
                    0 if spec.paused else 1,
                    next_run,
                    None,
                    now,
                    spec.expression.kind,
                    spec.expression.run_at,
                    spec.expression.timezone,
                    spec.repeat_limit,
                    0,
                    0,
                    revision,
                    spec.execution.grace_minutes,
                    json.dumps(config, default=str, ensure_ascii=False),
                    "paused" if spec.paused else "active",
                    # Ownership is the turn principal removal compares
                    # against, not the tool-layer actor string.
                    proposal.principal,
                    proposal.origin,
                    proposal.digest,
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _fail(
                "duplicate_name",
                f"An active schedule named {spec.name!r} already exists.",
                field="name",
            ) from exc
        if self.events is not None:
            await self.events.emit(
                "schedule.created",
                schedule_id=schedule_id,
                name=spec.name,
                config_revision=revision,
                origin=proposal.origin,
            )
        return schedule_id

    async def _commit_update(self, proposal: ScheduleProposal) -> str:
        self._verify_script_content(proposal)
        schedule_id = str(proposal.schedule_id or "")
        current = await self.store.get(schedule_id)
        if current is None:
            raise _fail("unknown_schedule", f"Unknown schedule {schedule_id!r}.")
        expected = int(proposal.config_revision or current.config_revision)
        if int(current.config_revision) != expected:
            raise _fail(
                "stale_update",
                f"Schedule was changed at revision {current.config_revision}; "
                f"this proposal targeted {expected}.",
                field="config_revision",
            )
        spec = proposal.spec
        meta = commit_meta(proposal)
        revision = int(meta.get("config_revision", expected + 1) or expected + 1)
        config = strip_commit_meta(spec.config)
        now = self._now_iso()
        # Only a row retired/disabled outside the active/paused states needs
        # this guard: an edit card must never silently re-enable it. A paused
        # row is different - an unrelated edit inherits ``paused=True`` and a
        # resume card deliberately asks for ``paused=False``; both commit.
        if current.status not in ("active", "paused"):
            raise _fail(
                "disabled_update",
                "This schedule is disabled or retired; an edit cannot re-enable it.",
                field="config_revision",
            )
        # A rename is a new name claim: it must not steal a name an active
        # schedule or a pending card proposal already owns, or the reserved
        # card would fail at commit time.
        if spec.name != current.name:
            clash = await db.fetchone(
                "SELECT id FROM schedules WHERE name=? AND id<>? LIMIT 1",
                (spec.name, schedule_id),
            )
            if clash is None:
                clash = await db.fetchone(
                    "SELECT id FROM schedule_proposals WHERE active_name=? "
                    "AND status IN ('pending','approved') AND id<>? LIMIT 1",
                    (spec.name, proposal.id),
                )
            if clash is not None:
                raise _fail(
                    "duplicate_name",
                    f"An active schedule or pending proposal named "
                    f"{spec.name!r} already exists.",
                    field="name",
                )
        # A paused row is not claimable because ``enabled=0``. Keeping its
        # stored instant lets an approved resume continue the same cadence
        # instead of silently re-anchoring to the resume time.
        next_run = meta.get("next_run_at") or current.next_run_at
        try:
            cursor = await db.execute(
                "UPDATE schedules SET name=?,kind=?,expression=?,payload=?,enabled=?,"
                "next_run_at=?,schedule_type=?,run_at=?,timezone=?,repeat_limit=?,"
                "config_revision=?,grace_minutes=?,config=?,status=?,origin=?,"
                "consent_digest=?,updated_at=? WHERE id=? AND config_revision=?",
                (
                    spec.name,
                    spec.expression.kind,
                    self._row_expression(spec),
                    json.dumps(schedule_payload(spec), default=str, ensure_ascii=False),
                    0 if spec.paused else 1,
                    next_run,
                    spec.expression.kind,
                    spec.expression.run_at,
                    spec.expression.timezone,
                    spec.repeat_limit,
                    revision,
                    spec.execution.grace_minutes,
                    json.dumps(config, default=str, ensure_ascii=False),
                    "paused" if spec.paused else "active",
                    proposal.origin,
                    proposal.digest,
                    now,
                    schedule_id,
                    expected,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _fail(
                "duplicate_name",
                f"An active schedule named {spec.name!r} already exists.",
                field="name",
            ) from exc
        if int(getattr(cursor, "rowcount", 0) or 0) < 1:
            raise _fail(
                "stale_update",
                "The schedule changed after this edit was proposed.",
                field="config_revision",
            )
        if current.name != spec.name:
            # Legacy queued tasks carry only ``$.schedule`` (the name). Keep
            # them linked across a rename so a later removal still cancels
            # them; current tasks are already keyed by the durable id. A
            # same-named sibling schedule means those tasks cannot be
            # attributed safely, so they are left untouched rather than
            # retargeted onto this row.
            same_named = await db.fetchone(
                "SELECT id FROM schedules WHERE name=? AND id<>? LIMIT 1",
                (current.name, schedule_id),
            )
            if same_named is None:
                terminal = tuple(sorted(status.value for status in TaskStatus if status.terminal))
                marks = ",".join("?" for _ in terminal)
                await db.execute(
                    "UPDATE tasks SET metadata=json_set(metadata,'$.schedule',?) "
                    "WHERE json_extract(metadata,'$.schedule_id') IS NULL "
                    f"AND status NOT IN ({marks}) "
                    "AND json_extract(metadata,'$.schedule')=?",
                    (spec.name, *terminal, current.name),
                )
        if self.events is not None:
            await self.events.emit(
                "schedule.updated",
                schedule_id=schedule_id,
                name=spec.name,
                config_revision=revision,
            )
        return schedule_id

    async def _commit_remove(self, proposal: ScheduleProposal) -> str:
        schedule_id = str(proposal.schedule_id or "")
        current = await self.store.get(schedule_id)
        if current is None:
            raise _fail("unknown_schedule", f"Unknown schedule {schedule_id!r}.")
        expected = int(proposal.config_revision or current.config_revision)
        if int(current.config_revision) != expected:
            raise _fail(
                "stale_update",
                f"Schedule was changed at revision {current.config_revision}; "
                f"this proposal targeted {expected}.",
                field="config_revision",
            )
        await self.store.add_tombstone(
            current.id,
            current.name,
            "removed",
            payload=current.config,
            origin=proposal.origin,
            created_by=proposal.principal,
            created_at=current.created_at,
            metadata={"config_revision": expected, "consent_digest": proposal.digest},
        )
        cursor = await db.execute(
            "DELETE FROM schedules WHERE id=? AND config_revision=?",
            (schedule_id, expected),
        )
        if int(getattr(cursor, "rowcount", 0) or 0) < 1:
            raise _fail(
                "stale_update",
                "The schedule changed after this removal was proposed.",
                field="config_revision",
            )
        # Removing the definition must also stop what it already queued: a run
        # created before the removal would otherwise execute afterwards. Both
        # keyings are in use - current tasks carry schedule_id, legacy tasks
        # carry only the schedule name. Terminal history is filtered in SQL so
        # a long-lived schedule does not load its whole task history.
        terminal = tuple(sorted(status.value for status in TaskStatus if status.terminal))
        marks = ",".join("?" for _ in terminal)
        pending = await db.fetchall(
            "SELECT id, status FROM tasks WHERE "
            f"status NOT IN ({marks}) AND ("
            "json_extract(metadata, '$.schedule_id')=? "
            "OR json_extract(metadata, '$.schedule')=?)",
            (*terminal, schedule_id, current.name),
        )
        for task in pending:
            try:
                await self.engine.cancel(str(task["id"]))
            except ValueError:
                # Raced to a terminal state; nothing left to cancel.
                continue
        if self.events is not None:
            await self.events.emit(
                "schedule.removed", schedule_id=schedule_id, name=current.name
            )
        return schedule_id

    # ------------------------------------------------------------------
    # Cards
    # ------------------------------------------------------------------
    async def _create_create_card(
        self,
        proposal: ScheduleProposal,
        result: CompileResult,
        actor: str,
        tier: JobTier | None = None,
        *,
        present_on_origin: bool = False,
    ) -> Any:
        """Persist the create card inside the caller's proposal transaction."""
        spec = result.spec
        body = render_schedule_body(self._body_spec(spec, result))
        card = await self.permissions.create_schedule_card(
            kind=KIND_SCHEDULE_CREATE,
            body=body,
            # The heading names the job in readable form; the stored schedule
            # name stays the stable key the scheduler and /schedules use.
            title=f"\u23f0 New job \u2014 {display_name(spec.name)}",
            proposal_digest=proposal.digest,
            proposal_id=proposal.id,
            schedule_id=proposal.schedule_id,
            config_revision=commit_meta(proposal).get("config_revision", 1),
            requested_by=actor,
            conversation_id=proposal.conversation_id,
            run_id=proposal.run_id,
            tool_call_id=proposal.tool_call_id,
            origin=proposal.origin,
            origin_target=proposal.origin_target,
            origin_thread_id=proposal.origin_thread_id,
            present_on_origin=present_on_origin,
            # First-run staleness binds one-shot consent to its one instant.
            # A recurring job can be approved after its first tick: it has
            # future occurrences, and the normal approval timeout still bounds
            # the wait. Treating the first tick as a deadline declined live
            # recurring jobs for no good reason.
            shown_first_run=(
                result.first_run_at.isoformat()
                if result.first_run_at is not None
                and spec.expression.kind == "once"
                else None
            ),
            tier=tier.tier if tier is not None else None,
            tier_reason=tier.reason if tier is not None else None,
        )
        return card

    async def _create_edit_card(
        self,
        proposal: ScheduleProposal,
        result: CompileResult | None,
        actor: str,
        changes: list[str],
        *,
        schedule_id: str,
        config_revision: int | None = None,
        tier: JobTier | None = None,
        present_on_origin: bool = False,
    ) -> Any:
        """Persist the edit/remove card inside the caller's transaction."""
        spec = proposal.spec
        first_run = getattr(result, "first_run_at", None) if result is not None else None
        new_revision = (
            commit_meta(proposal).get("config_revision")
            if result is not None
            else config_revision
        )
        deletion = proposal.operation == "remove" and proposal.origin == "telegram"
        title = f"✏️ Change — {display_name(spec.name)}"
        if proposal.origin == "telegram" and not deletion:
            # Use field names from the structured diff, never instructions
            # extracted from prompt text or from an agent-written summary.
            names = {"prompt": "instructions", "wrap_response": "reply format"}
            fields = [change.partition(":")[0] for change in changes]
            labels = [names.get(field, field.replace("_", " ")) for field in fields]
            summary = ", ".join(labels[:3])
            if len(labels) == 2:
                summary = " and ".join(labels)
            elif len(labels) > 3:
                summary += f" and {len(labels) - 3} more"
            title = f"{display_name(spec.name)}\nUpdate {summary}?"
        card = await self.permissions.create_schedule_card(
            kind=KIND_SCHEDULE_EDIT,
            removal=deletion,
            body=f'Delete “{display_name(spec.name)}”?' if deletion else render_edit_body(
                display_name(spec.name),
                changes,
                full_task=(
                    spec.prompt
                    if result is not None
                    and any(str(item).startswith("prompt:") for item in changes)
                    else None
                ),
            ),
            title="Delete schedule" if deletion else title,
            proposal_digest=proposal.digest,
            proposal_id=proposal.id,
            schedule_id=schedule_id,
            config_revision=new_revision,
            requested_by=actor,
            conversation_id=proposal.conversation_id,
            run_id=proposal.run_id,
            tool_call_id=proposal.tool_call_id,
            origin=proposal.origin,
            origin_target=proposal.origin_target,
            origin_thread_id=proposal.origin_thread_id,
            present_on_origin=present_on_origin,
            shown_first_run=(
                first_run.isoformat()
                if first_run is not None and spec.expression.kind == "once"
                else None
            ),
            tier=tier.tier if tier is not None else None,
            tier_reason=tier.reason if tier is not None else None,
        )
        return card

    async def _present_card(self, card: Any, turn: TurnContext) -> Any:
        """Present a committed card; transport calls never hold a write lock."""
        return await self.permissions.present_schedule_card(
            card.approval_id,
            surface=str(turn.surface or turn.channel or "chat"),
            capabilities=turn.capabilities,
        )

    # ------------------------------------------------------------------
    # Replay / lookup
    # ------------------------------------------------------------------
    async def _replay_request(
        self,
        principal: str,
        operation: str,
        request_key: str | None,
        turn: TurnContext | None,
    ) -> dict[str, Any] | None:
        if not request_key:
            return None
        existing = await self.store.find_proposal_by_request(
            principal, operation, str(request_key)
        )
        if existing is None:
            return None
        name = existing.spec.name
        if existing.status == "pending":
            card_id = await self._pending_card_id(existing.id)
            shown = False
            if card_id and self._can_answer(turn):
                try:
                    await self.permissions.present_schedule_card(
                        card_id,
                        surface=str(turn.surface or turn.channel or "chat"),
                        capabilities=turn.capabilities,
                    )
                    shown = True
                except (KeyError, ValueError, PermissionError):
                    pass
            outcome = ScheduleOutcome(
                operation=operation,
                status="approval_required",
                name=name,
                schedule_id=existing.schedule_id,
                approval_id=card_id,
                proposal_id=existing.id,
                message="replayed the already-reserved proposal",
                card_shown=shown,
            )
            return self._finish(outcome, replayed=True)
        if existing.status == "committed":
            status = {
                _CREATE: "created",
                _UPDATE: "updated",
                _REMOVE: "removed",
            }.get(operation, "created")
            outcome = ScheduleOutcome(
                operation=operation,
                status=status,
                name=name,
                schedule_id=existing.schedule_id,
                proposal_id=existing.id,
                message="replayed an already-committed request",
            )
            return self._finish(outcome, replayed=True)
        status = {
            "denied": "denied",
            "expired": "timed_out",
            "failed": "failed",
        }.get(existing.status, "failed")
        # A replayed denial must tell the model why the human said no. The
        # reason lives on the approval row, never on the model-authored request.
        deny_reason = None
        if status == "denied":
            card_row = await db.fetchone(
                "SELECT deny_reason FROM approvals WHERE proposal_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (existing.id,),
            )
            if card_row is not None:
                deny_reason = str(card_row["deny_reason"] or "").strip()[:500] or None
        outcome = ScheduleOutcome(
            operation=operation,
            status=status,
            name=name,
            schedule_id=existing.schedule_id,
            proposal_id=existing.id,
            message=existing.error or f"proposal is {existing.status}",
            deny_reason=deny_reason,
        )
        return self._finish(outcome, replayed=True)

    async def _pending_card_id(self, proposal_id: str) -> str | None:
        row = await db.fetchone(
            "SELECT id FROM approvals WHERE proposal_id=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (proposal_id,),
        )
        return str(row["id"]) if row is not None else None

    async def _resolve_view(
        self, *, schedule_id: str | None, name: str | None
    ) -> ScheduleView:
        view = None
        if schedule_id:
            view = await self.store.get(str(schedule_id))
        if view is None and name:
            view = await self.store.get_by_name(str(name))
        if view is None:
            label = schedule_id or name or "schedule"
            raise _fail("unknown_schedule", f"Unknown schedule {label!r}.")
        return view

    async def _create_proposal(self, proposal: ScheduleProposal) -> ScheduleProposal:
        try:
            return await self.store.create_proposal(proposal)
        except sqlite3.IntegrityError as exc:
            text = str(exc).lower()
            if "request" in text or "unique" in text:
                existing = None
                if proposal.request_key:
                    existing = await self.store.find_proposal_by_request(
                        proposal.principal, proposal.operation, proposal.request_key
                    )
                if existing is not None:
                    return existing
            if "active_name" in text or "name" in text:
                raise _fail(
                    "duplicate_name",
                    f"An active schedule named {proposal.spec.name!r} already exists.",
                    field="name",
                ) from exc
            raise _fail("proposal_conflict", "The schedule proposal conflicted with an existing row.") from exc

    # ------------------------------------------------------------------
    # Authority helpers
    # ------------------------------------------------------------------
    async def _compiler(self) -> ScheduleCompiler:
        docs, known_skills = await self._skill_snapshot_data()
        views = await self.store.list()
        schedule_ids = [view.id for view in views]
        references: dict[str, Sequence[str]] = {}
        for view in views:
            spec = spec_from_view(view)
            references[view.id] = tuple(spec.execution.context_from)
        return ScheduleCompiler(
            clock=self.clock,
            settings=self.settings,
            default_timezone=self.default_timezone,
            minimum_lead_seconds=self.minimum_lead_seconds,
            scripts_root=self.scripts_root,
            allowed_workdir_roots=self.allowed_workdir_roots,
            available_toolsets=self.available_toolsets,
            known_schedule_ids=schedule_ids,
            reference_schedules=references,
            pinned_provider=self.pinned_provider,
            pinned_model=self.pinned_model,
            skill_docs=docs,
            known_skills=known_skills,
            delivery_context=self._delivery_context(None),
        )

    async def _skill_snapshot_data(self) -> tuple[dict[str, str], frozenset[str] | None]:
        """Skill docs plus the names the live registry says really exist.

        ``None`` means no registry (or a failed lookup), so compilation keeps
        its permissive legacy path: a registry outage must not block scheduling.
        """
        if self.skills is None:
            return {}, None
        lister = getattr(self.skills, "list", None)
        if not callable(lister):
            return {}, None
        try:
            records = await lister()
        except Exception:  # noqa: BLE001 - a snapshot must not block scheduling
            return {}, None
        docs: dict[str, str] = {}
        names: set[str] = set()
        for record in records or []:
            name = str(getattr(record, "name", "") or "")
            if not name:
                continue
            names.add(name)
            documentation = str(getattr(record, "documentation", "") or "")
            description = str(getattr(record, "description", "") or "")
            text = documentation.strip() or description.strip()
            if text:
                docs[name] = text
        return docs, frozenset(names)

    async def _skill_docs(self) -> dict[str, str]:
        """Current skill documentation for the creation-time snapshot."""
        docs, _ = await self._skill_snapshot_data()
        return docs

    def _delivery_context(self, turn: TurnContext | None) -> DeliveryContext:
        origin: Origin | None = None
        identity = origin_identity(turn)
        if identity is not None:
            platform, chat_id, thread_id = identity
            origin = Origin(platform=platform, chat_id=chat_id, thread_id=thread_id)
        return delivery_context_from_settings(
            self.settings, origin=origin, adapters=self.adapters
        )

    @staticmethod
    def _actor(actor: str | None, turn: TurnContext | None) -> str:
        if actor:
            return str(actor)
        if turn is not None and turn.principal:
            return str(turn.principal)
        return "chat"

    @staticmethod
    def _principal(turn: TurnContext | None, actor: str) -> str:
        if turn is not None and turn.principal:
            return str(turn.principal)
        return str(actor or "chat")

    @staticmethod
    def _origin(turn: TurnContext | None, actor: str) -> str | None:
        # The channel the request came in on, never the actor string: the
        # notifier looks the adapter up by this name ("telegram"), and
        # "gateway:telegram" is not an adapter.
        if turn is not None:
            return turn.channel or turn.origin or None
        return None

    @staticmethod
    def _origin_target(turn: TurnContext | None) -> str | None:
        """The chat id the request came from (None for an operator session)."""
        if turn is not None and turn.target:
            return str(turn.target)
        return None

    @staticmethod
    def _origin_thread(turn: TurnContext | None) -> str | None:
        """The forum topic the request came from, when there is one."""
        if turn is not None and getattr(turn, "thread_id", None):
            return str(turn.thread_id)
        return None

    @staticmethod
    def _conversation(turn: TurnContext | None) -> str | None:
        return str(turn.conversation_id) if turn is not None and turn.conversation_id else None

    @staticmethod
    def _is_operator(turn: TurnContext | None, actor: str) -> bool:
        if turn is not None:
            if str(turn.source or "") == "operator":
                return True
            principal = str(turn.principal or "")
            if principal == _OPERATOR_PREFIX or principal.startswith(
                f"{_OPERATOR_PREFIX}:"
            ):
                return True
        text = str(actor or "")
        return text == _OPERATOR_PREFIX or text.startswith(f"{_OPERATOR_PREFIX}:")

    @staticmethod
    def _unattended_turn(turn: TurnContext | None) -> bool:
        """Proactive/schedule deny policy for turns with no human at the gate.

        Scheduled, unattended and delegated agent turns inherit the originating
        conversation from their parent, so a session or always grant must never
        be allowed to silently write a schedule inside them.
        """
        if turn is None:
            return False
        return str(turn.source or "").strip().lower() in _UNATTENDED_TURN_SOURCES

    @staticmethod
    def _live_owner_turn(turn: TurnContext | None, actor: str) -> bool:
        """A human is at the gate: a live chat/API turn, not automation.

        Channel admission has already admitted this sender (LEO's chats are
        1:1 with the owner), so the owner asking in his own chat is the
        authorization for a manual run. Scheduled, unattended and delegated
        agent turns keep the card requirement.
        """
        if turn is None or ScheduleService._unattended_turn(turn):
            return False
        source = str(turn.source or "").strip().lower()
        if source not in {"chat", "gateway", "api", "cli", "web", "tui", "operator"}:
            return False
        # Match whole principal namespaces ("agent:", "automation:") rather
        # than bare prefixes, so an ordinary principal named e.g. "agentic"
        # is not mistaken for an internal one.
        internal_names = frozenset(
            {"agent", "automation", "scheduler", "worker", "system"}
        )
        internal_prefixes = tuple(f"{name}:" for name in internal_names)
        principal = str(turn.principal or "").strip().lower()
        actor_text = str(actor or "").strip().lower()
        for identity in (principal, actor_text):
            if identity in internal_names or identity.startswith(internal_prefixes):
                return False
        return True

    async def _claim_live_run_authorization(
        self,
        view: Any,
        *,
        actor: str,
        turn: TurnContext | None,
        authorized_by: str | None,
        operation: str,
    ) -> MutationAuthorizationLease | None:
        """Lease one approved card to exactly one live run or cancel."""
        if self._is_operator(turn, actor):
            return None
        card_id = str(authorized_by or "").strip()
        if not card_id:
            # A live owner chat turn is the authorization. Only turns with no
            # human at the gate (scheduled/unattended/delegated) need a card.
            if self._live_owner_turn(turn, actor):
                return None
            raise _fail(
                "operator_required",
                f"A schedule {operation} requires a live owner turn, an "
                "operator, or an approved schedule edit card.",
                field="authorization",
            )
        tool = "schedule_run_now" if operation == "fire" else "schedule_cancel"
        resource = f"{tool}:{str(view.name)[:160]}"

        def allowed(card: Mapping[str, Any], metadata: Mapping[str, Any]) -> bool:
            edit_card = (
                str(card["kind"]) == KIND_SCHEDULE_EDIT
                and str(metadata.get("schedule_id") or "") == view.id
            )
            exact_action = (
                str(card["action"]) == _SPECIALIST_APPROVAL_ACTION
                and str(card["resource"] or "") == resource
            )
            return bool(edit_card or exact_action)

        return await claim_mutation_authorization(
            card_id, clock=self.clock, settings=self.settings, allowed=allowed,
        )

    async def _settle_live_run_authorization(
        self, claim: MutationAuthorizationLease | None, *, consumed: bool
    ) -> None:
        """Consume a successful lease, or release it when nothing took effect."""
        if claim is not None:
            await claim.settle(consumed=consumed)

    @staticmethod
    def _can_answer(turn: TurnContext | None) -> bool:
        if turn is None:
            return False
        capabilities = turn.capabilities
        return bool(
            capabilities.can_present_card
            and capabilities.can_wait_for_decision
            and capabilities.full_text
        )

    async def has_live_create_grant(self, turn: TurnContext | None) -> bool:
        """Public read-only grant check for prompt copy and other planning.

        It mirrors the create path's authorization check, including the
        unattended-turn deny policy, but never commits anything.
        """
        if self._unattended_turn(turn):
            return False
        principal = str(turn.principal or "chat") if turn is not None else "chat"
        return await self._has_create_grant(principal, turn)

    async def _has_create_grant(
        self, principal: str, turn: TurnContext | None, *, actor: str | None = None
    ) -> bool:
        checker = getattr(self.permissions, "has_live_schedule_create_grant", None)
        if not callable(checker):
            return False
        conversation_id = turn.conversation_id if turn is not None else None
        # A specialist card is *requested by* its fixed agent actor, so a
        # session/always grant created from that card is keyed by the actor.
        # Check the human principal first, then the fixed actor; both are
        # explicit durable grant subjects, never inferred from the request body.
        candidates = [str(principal or "")]
        if actor and str(actor) != str(principal):
            candidates.append(str(actor))
        for candidate in candidates:
            if not candidate:
                continue
            try:
                if await checker(
                    principal=candidate,
                    conversation_id=conversation_id,
                    profile=candidate,
                ):
                    return True
            except Exception:  # noqa: BLE001 - a grant lookup must fail closed
                return False
        return False

    async def _has_edit_grant(
        self, principal: str, schedule_id: str, *, actor: str | None = None
    ) -> bool:
        checker = getattr(self.permissions, "has_live_schedule_edit_grant", None)
        if not callable(checker):
            return False
        candidates = [str(principal or "")]
        if actor and str(actor) != str(principal):
            candidates.append(str(actor))
        for candidate in candidates:
            if not candidate:
                continue
            try:
                if await checker(principal=candidate, schedule_id=schedule_id):
                    return True
            except Exception:  # noqa: BLE001 - a grant lookup must fail closed
                return False
        return False

    # ------------------------------------------------------------------
    # Result / audit / small helpers
    # ------------------------------------------------------------------
    def _roster(self, value: Any) -> Any:
        return (value() if callable(value) else value) or ()

    def _job_tier(self, result: CompileResult, turn: TurnContext | None) -> JobTier:
        """The capability tier of one validated create, for cards and audit."""
        return job_tier(
            result.spec,
            delivery_plan=result.delivery_plan,
            failure_delivery_plan=result.failure_delivery_plan,
            turn=turn,
            mcp_tools=self._roster(self.mcp_tools),
            mcp_servers=self._roster(self.mcp_servers),
        )

    def _capability_fingerprint(self, result: CompileResult) -> dict[str, str]:
        """The created/edited job's per-dimension capability record."""
        return capability_fingerprint(
            result.spec,
            mcp_tools=self._roster(self.mcp_tools),
            mcp_servers=self._roster(self.mcp_servers),
            scripts_root=self.scripts_root,
        )

    def _verify_script_content(self, proposal: ScheduleProposal) -> None:
        """Refuse a save whose script content is not what was consented to.

        The proposal's consent fingerprint captured each script's content
        digest when the card was drawn. Recomputing it here - on every save
        path, since both commit methods call this - closes the window where
        the file changes between the card and the save: the stored job would
        otherwise run a program nobody approved. A missing capture (a
        proposal that predates digests) or an unreadable/oversize file also
        refuses: unknown code is never consented code. Removal is exempt -
        deleting a job runs nothing.
        """
        spec = proposal.spec
        current = capability_fingerprint(
            spec,
            mcp_tools=self._roster(self.mcp_tools),
            mcp_servers=self._roster(self.mcp_servers),
            scripts_root=self.scripts_root,
        )
        consent = spec.config.get(_CONSENT_KEY) if isinstance(spec.config, Mapping) else None
        recorded = consent.get("fingerprint") if isinstance(consent, Mapping) else None
        for dimension in ("script", "monitor"):
            value = str(current.get(dimension) or "none")
            if value == "none" or value.startswith("url:"):
                continue
            field = "script" if dimension == "script" else "monitor"
            marker = script_source_marker(value)
            if not is_script_content_digest(marker):
                if marker.startswith("oversize:"):
                    raise _fail(
                        "script_unreadable",
                        "The script file is too large to verify by content, "
                        "so nothing was saved. Use a smaller script file.",
                        field=field,
                    )
                raise _fail(
                    "script_unreadable",
                    "The script file cannot be read for verification, so "
                    "nothing was saved. Re-propose the job once the file is "
                    "in place.",
                    field=field,
                )
            captured = (
                str(recorded.get(dimension) or "")
                if isinstance(recorded, Mapping) else ""
            )
            if captured != value:
                raise _fail(
                    "script_changed",
                    "The script changed after the approval card was drawn, "
                    "so nothing was saved. Re-propose the job to approve "
                    "the current file.",
                    field=field,
                )

    def _legacy_fingerprint(self, spec: ScheduleSpec) -> dict[str, str]:
        """Best-effort base for a row that predates persisted consent.

        Structural dimensions come from the stored spec, but delivery is
        treated as local: the row may not say where it was consented to
        deliver, and guessing outward would let a real raise look unchanged.
        """
        fingerprint = capability_fingerprint(
            spec,
            mcp_tools=self._roster(self.mcp_tools),
            mcp_servers=self._roster(self.mcp_servers),
            scripts_root=self.scripts_root,
        )
        fingerprint["delivery"] = "local"
        fingerprint["failure_delivery"] = "local"
        return fingerprint

    @staticmethod
    def _with_consent(
        spec: ScheduleSpec,
        *,
        tier: JobTier,
        fingerprint: Mapping[str, Any],
    ) -> ScheduleSpec:
        """Carry the consent that was given on the durable row.

        ``_commit_create``/``_commit_update`` persist the spec config verbatim
        (minus private commit keys), so a later edit can compare against what
        the human actually consented to instead of recomputing it.
        """
        config = dict(spec.config)
        config[_CONSENT_KEY] = {
            "tier": tier.tier,
            "tier_reason": tier.reason,
            "fingerprint": dict(fingerprint),
        }
        return spec.model_copy(update={"config": config})

    @staticmethod
    def _stored_consent(view: ScheduleView) -> dict[str, Any]:
        raw = view.config.get(_CONSENT_KEY) if isinstance(view.config, Mapping) else None
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _outcome(
        self,
        proposal: ScheduleProposal,
        status: str,
        name: str,
        result: CompileResult | None,
    ) -> ScheduleOutcome:
        message = ""
        if status == "approval_required":
            message = "a card or durable proposal is waiting for an operator decision"
        elif result is not None:
            message = result.display
        return ScheduleOutcome(
            operation=proposal.operation,
            status=status,
            name=name,
            schedule_id=proposal.schedule_id,
            proposal_id=proposal.id,
            message=message,
        )

    def _finish(self, outcome: ScheduleOutcome, **extra: Any) -> dict[str, Any]:
        card = extra.get("card")
        if isinstance(card, Mapping):
            outcome.approval_id = outcome.approval_id or card.get("approval_id")
            outcome.proposal_id = outcome.proposal_id or card.get("proposal_id")
        record_schedule_outcome(outcome)
        data = outcome.as_dict()
        data.setdefault("scheduled", outcome.successful)
        data.setdefault("applied", outcome.successful)
        data.setdefault("card", extra.get("card"))
        data.update(extra)
        return data

    async def _audit(
        self,
        actor: str,
        action: str,
        resource: str | None,
        reason: str,
        metadata: Mapping[str, Any],
    ) -> None:
        decision = Decision(allowed=True, reason=reason, risk=RiskLevel.MEDIUM)
        recorder = getattr(self.permissions, "record_audit", None)
        if callable(recorder):
            await recorder(
                actor, action, resource, RiskLevel.MEDIUM, decision,
                metadata=dict(metadata),
            )
            return
        await db.execute(
            "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (
                self._now_iso(), actor, action, resource, RiskLevel.MEDIUM.value,
                "allowed", reason,
                json.dumps(dict(metadata), default=str, ensure_ascii=False),
            ),
        )

    def _parse_run_at(self, value: str | datetime | None) -> datetime:
        if value is None:
            return self._now()
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if moment.tzinfo is None:
            from datetime import timezone

            moment = moment.replace(tzinfo=timezone.utc)
        from datetime import timezone

        return moment.astimezone(timezone.utc)

    def _now(self) -> datetime:
        return self.clock.now()

    def _now_iso(self) -> str:
        return self._now().isoformat()

    @staticmethod
    def _row_expression(spec: ScheduleSpec) -> str:
        if spec.expression.kind == "once":
            return str(spec.expression.run_at or "")
        return str(spec.expression.expression or "")

    @staticmethod
    def _load_json(value: Any) -> dict[str, Any]:
        if isinstance(value, Mapping):
            return dict(value)
        try:
            loaded = json.loads(value or "{}")
        except (TypeError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) else {}


__all__ = ["ScheduleService", "ScheduleServiceError", "ScheduleCompileError", "may_remove_schedule"]
