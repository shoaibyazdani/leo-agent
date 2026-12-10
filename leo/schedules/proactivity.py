"""The proactivity dial and the "worth interrupting" gate for scheduled results.

The dial is operator configuration (``automation.proactivity``). It is opt-in:
when the block is absent or empty the gate is inert and scheduled delivery
behaves exactly as it did before the dial existed. ``automation.proactive_mode``
still governs the model's *scheduling guidance*; it is not consulted here.

Modes, from quietest to loudest:

* ``off``       - only a result that needs the operator's decision is delivered.
* ``important`` - a decision, or a job the operator marked important.
* ``normal``    - meaningful changes; unchanged results, silent no-ops and
                  quiet hours are suppressed.
* ``eager``     - every completed result outside quiet hours.

Quiet hours never suppress a result that needs a decision or that is marked
important. A configured quiet window is applied to ``normal`` and ``eager``;
the narrower modes already deliver only what may interrupt.

The gate is deliberately outcome-shaped, not model-shaped: a bounded SHA-256
fingerprint of (status, normalized text) is the durable comparison value, and
the decision is written to the task's delivery metadata so the existing
delivery resolver can stay quiet without a second delivery authority.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Any, Mapping

# kv key under ``schedule.runtime:<schedule_id>:`` holding the last *delivered*
# outcome fingerprint. A suppressed result never overwrites it, so a digest
# held back by quiet hours is still delivered once the window ends.
FINGERPRINT_KEY = "proactivity_last_delivered"

# Key inside ``task.metadata["schedule_payload"]`` carrying the decision to the
# delivery resolver. It is metadata, never part of the schedule spec/digest.
MARKER_KEY = "__proactivity"

# The fingerprint is over bounded input; the stored value is a digest plus a
# timestamp and length, never the text itself.
_FINGERPRINT_INPUT_CHARS = 8_000

_MODES = ("off", "important", "normal", "eager")

_NOOP_PHRASES = frozenset(
    {
        "",
        "ok",
        "done",
        "no-op",
        "noop",
        "no change",
        "no changes",
        "nothing changed",
        "nothing to report",
        "nothing new",
        "no new items",
        "no updates",
        "unchanged",
        "all clear",
    }
)

# Phrases that mean a human answer is required. They are matched
# case-insensitively against the result text; a bare "?" is deliberately not a
# marker because a digest can quote one without asking the operator anything.
_DECISION_MARKERS = (
    "approval required",
    "approval_required",
    "awaiting approval",
    "waiting for approval",
    "requires approval",
    "needs approval",
    "needs your",
    "needs you",
    "awaiting your",
    "waiting for your",
    "requires your",
    "your decision",
    "decision required",
    "decision needed",
    "please approve",
    "please confirm",
    "please choose",
    "confirm before",
    "action required",
    "choose one",
    "which one should",
)

_DECISION_STATUSES = frozenset(
    {
        "approval_required",
        "blocked",
        "failed",
        "needs_input",
        "pending",
        "waiting",
    }
)


def _parse_clock(value: Any) -> time | None:
    """Accept a ``datetime.time`` or ``HH:MM`` text; anything else is unset."""
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if not value:
        return None
    try:
        return time.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ProactivityPolicy:
    """Resolved dial state for one process."""

    configured: bool = False
    mode: str = "eager"
    quiet_start: time | None = None
    quiet_end: time | None = None
    timezone: str | None = None

    @classmethod
    def from_settings(cls, settings: Any) -> "ProactivityPolicy":
        automation = getattr(settings, "automation", None)
        raw = getattr(automation, "proactivity", None)
        if raw is None:
            return cls()
        mode = str(getattr(raw, "mode", None) or "").strip().lower() or None
        quiet = getattr(raw, "quiet_hours", None)
        start = _parse_clock(getattr(quiet, "start", None))
        end = _parse_clock(getattr(quiet, "end", None))
        zone = str(getattr(raw, "timezone", None) or "").strip() or None
        if mode is None and start is None and end is None and zone is None:
            # An empty block is not an opt-in; keep legacy delivery exactly.
            return cls()
        if mode is not None and mode not in _MODES:
            mode = "normal"
        return cls(
            configured=True,
            mode=mode or "normal",
            quiet_start=start,
            quiet_end=end,
            timezone=zone,
        )

    def zone(self) -> Any:
        """The configured IANA zone, or None when unset/unavailable."""
        if not self.timezone:
            return None
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(self.timezone)
        except Exception:  # noqa: BLE001 - an unknown zone never blocks delivery
            return None

    def in_quiet_hours(self, now: datetime) -> bool:
        """True when ``now`` falls inside the quiet window (midnight-wrapping)."""
        if self.quiet_start is None or self.quiet_end is None:
            return False
        if self.quiet_start == self.quiet_end:
            # Equal bounds mean an empty window, not all-day silence.
            return False
        moment = now
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        zone = self.zone()
        if zone is not None:
            moment = moment.astimezone(zone)
        current = moment.time().replace(tzinfo=None)
        if self.quiet_start < self.quiet_end:
            return self.quiet_start <= current < self.quiet_end
        return current >= self.quiet_start or current < self.quiet_end


@dataclass(frozen=True)
class InterruptDecision:
    """Whether one scheduled outcome is worth delivering, and why."""

    deliver: bool
    reason: str
    fingerprint: str


def outcome_fingerprint(status: str, text: str) -> str:
    """A bounded, stable digest of one outcome (never the text itself)."""
    normalized = " ".join(str(text or "").split())
    body = f"{str(status or '').strip().lower()}\n{normalized[:_FINGERPRINT_INPUT_CHARS]}"
    return hashlib.sha256(body.encode("utf-8", "replace")).hexdigest()


def stored_fingerprint(raw: Any) -> str | None:
    """Read the digest out of the bounded kv record written by the gate."""
    if isinstance(raw, Mapping):
        value = raw.get("digest")
        return str(value) if value else None
    if not raw:
        return None
    try:
        import json

        loaded = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if isinstance(loaded, Mapping) and loaded.get("digest"):
        return str(loaded["digest"])
    return None


def is_silent_noop(text: Any) -> bool:
    """True for an empty or purely conversational "nothing happened" result."""
    normalized = " ".join(str(text or "").split()).strip().lower().rstrip(".!")
    return normalized in _NOOP_PHRASES


def needs_decision(status: Any, text: Any) -> bool:
    """True when the outcome asks the operator something or is not settled."""
    if str(status or "").strip().lower() in _DECISION_STATUSES:
        return True
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _DECISION_MARKERS)


def worth_interrupting(
    *,
    policy: ProactivityPolicy,
    status: str,
    text: str,
    previous_fingerprint: str | None = None,
    important: bool = False,
    now: datetime | None = None,
) -> InterruptDecision:
    """The one delivery decision for a terminal scheduled outcome."""
    fingerprint = outcome_fingerprint(status, text)
    if needs_decision(status, text):
        return InterruptDecision(True, "needs a decision", fingerprint)
    if important:
        return InterruptDecision(True, "marked important", fingerprint)
    if not policy.configured:
        return InterruptDecision(True, "proactivity not configured", fingerprint)
    if policy.mode == "off":
        return InterruptDecision(False, "proactivity is off", fingerprint)
    if str(status or "").strip().lower() != "completed":
        # A non-routine terminal state is news even when it names no question.
        return InterruptDecision(True, "not a routine outcome", fingerprint)
    if policy.mode == "important":
        return InterruptDecision(False, "not important", fingerprint)
    if policy.mode == "normal" and is_silent_noop(text):
        return InterruptDecision(False, "silent no-op", fingerprint)
    if (
        policy.mode == "normal"
        and previous_fingerprint
        and previous_fingerprint == fingerprint
    ):
        return InterruptDecision(False, "unchanged outcome", fingerprint)
    if policy.in_quiet_hours(now or datetime.now(timezone.utc)):
        return InterruptDecision(False, "quiet hours", fingerprint)
    return InterruptDecision(True, "meaningful change", fingerprint)


def marker_for(decision: InterruptDecision) -> dict[str, Any]:
    """The bounded delivery-metadata record for one decision."""
    return {
        "action": "suppress" if not decision.deliver else "deliver",
        "reason": decision.reason,
        "digest": decision.fingerprint[:16],
    }


def suppression_from_payload(payload: Any) -> dict[str, str] | None:
    """Read a suppression marker from a stored schedule payload."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(MARKER_KEY)
    if not isinstance(raw, Mapping):
        return None
    if str(raw.get("action") or "") != "suppress":
        return None
    return {
        "reason": str(raw.get("reason") or "suppressed"),
        "digest": str(raw.get("digest") or ""),
    }


def fingerprint_record(decision: InterruptDecision, *, at: datetime, chars: int) -> str:
    """The bounded kv value for the last delivered outcome."""
    import json

    return json.dumps(
        {
            "digest": decision.fingerprint,
            "at": at.isoformat(),
            "chars": max(0, int(chars)),
        },
        ensure_ascii=False,
    )


__all__ = [
    "FINGERPRINT_KEY",
    "MARKER_KEY",
    "InterruptDecision",
    "ProactivityPolicy",
    "fingerprint_record",
    "is_silent_noop",
    "marker_for",
    "needs_decision",
    "outcome_fingerprint",
    "stored_fingerprint",
    "suppression_from_payload",
    "worth_interrupting",
]
