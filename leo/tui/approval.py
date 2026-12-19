"""Interactive approval panel: a pure state machine plus a Rich renderer.

The panel is a projection of one approval card event. It never decides
anything by itself and never talks to the database, the permission manager or
a transport: it turns keys into a :class:`Decision` and turns its own state
into ``rich.text.Text`` rows. The caller remains the authority and forwards
the decision to ``PermissionManager``.

Rendering follows the card contract:

* the literal card body is the action text and is paged, never shortened
  (R23);
* every deny flow offers the freetext "tell LEO what to do instead" row, and
  submitting it steers the held turn before denying (R22);
* long lines wrap to the panel width, so no emitted row is wider than the
  caller's terminal (R21);
* a deadline ticks by the wall clock supplied as ``now``/epoch and turns into
  "expired" at the boundary (R24).

Everything else is plain data, which keeps the panel unit-testable without a
tty, a model or an event loop.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from rich.text import Text

from .cards import Card
from .safety import clean
from .strings import t
from .theme import Theme


#: One page of the literal body. The page marker is extra and does not count.
PAGE_LINES = 10

#: Tolerant aliases for callers that use the ordinary allow/deny vocabulary.
#: The canonical stored choice is always the card's own token; this module
#: does not import the security package, so the map lives here too.
_CHOICE_ALIASES: dict[str, str] = {
    "allow": "once",
    "approve": "once",
    "approved": "once",
    "reject": "deny",
    "rejected": "deny",
    "decline": "deny",
}

_TELL_KEYS = frozenset({"i"})


def _canonical(value: Any) -> str:
    """Canonical choice token, tolerating the ordinary allow/deny wording."""
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return _CHOICE_ALIASES.get(text, text)


def _deadline_epoch(value: Any) -> float | None:
    """Parse an ISO-8601 string, a datetime or an epoch value into epoch secs."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _job_dict(job: Any) -> dict[str, Any] | None:
    """Normalise a job row (dict or model) into the plain mapping we render."""
    if isinstance(job, Mapping):
        data = dict(job)
        if "name" in data:
            data["name"] = clean(data["name"])
        return data
    dump = getattr(job, "model_dump", None)
    if callable(dump):
        try:
            data = dump(mode="json")
        except TypeError:
            data = dump()
        if isinstance(data, Mapping):
            data = dict(data)
            if "name" in data:
                data["name"] = clean(data["name"])
            return data
    return None


@dataclass(frozen=True)
class Choice:
    """One offered decision. ``label`` is presentation-only."""

    value: str
    label: str = ""


@dataclass(frozen=True)
class Decision:
    """What the operator chose.

    ``tell`` is an instruction to steer into the held turn before the deny is
    applied; it is not a second approval. ``include`` names the 1-based jobs
    to keep on a batched card. ``cancelled`` marks an Esc with nothing chosen.
    """

    approved: bool
    choice: str
    deny_reason: str | None = None
    tell: str | None = None
    include: list[int] | None = None
    cancelled: bool = False


@dataclass
class ApprovalPanel:
    """Mutable panel state for one pending approval card.

    Time is never read implicitly except in :meth:`render` when the caller
    omits ``now``: the state machine itself only compares supplied epochs.
    """

    approval_id: str
    title: str
    body: str
    choices: list[Choice]
    jobs: list[dict[str, Any]]
    deadline: float | None
    selected: int = 0
    page: int = 0
    mode: str = "choice"          # "choice" | "tell" | "deny_reason"
    tell_text: str = ""
    deny_reason: str = ""
    include: list[int] | None = None
    # Private: whether the operator has explicitly moved/selected or typed.
    _touched: bool = False

    # ------------------------------------------------------------------ #
    # Construction
    # ------------------------------------------------------------------ #
    @classmethod
    def from_payload(
        cls, payload: dict[str, Any], *, now: float | None = None
    ) -> "ApprovalPanel":
        """Build a panel from an approval-card event payload.

        ``payload`` is the dict shape emitted with ``approval.presented`` /
        ``approval.required``: ``approval_id``, ``title``, ``body``,
        ``choices`` (``[{value,label}]`` or ``[str]``), ``choice_labels``,
        ``jobs`` and ``deadline`` (ISO-8601 string or epoch). ``now`` is
        accepted for symmetry with the renderer; the stored deadline stays an
        absolute epoch so every tick is deterministic.
        """
        del now  # the deadline is absolute; callers supply the clock to render
        if isinstance(payload, Mapping):
            source: Mapping[str, Any] = payload
        else:
            dump = getattr(payload, "model_dump", None)
            source = dump(mode="json") if callable(dump) else {}

        jobs: list[dict[str, Any]] = []
        raw_jobs = source.get("jobs") or []
        if isinstance(raw_jobs, (list, tuple)):
            for item in raw_jobs:
                normalised = _job_dict(item)
                if normalised is not None:
                    jobs.append(normalised)

        raw_choices = source.get("choices") or []
        labels = source.get("choice_labels") or []
        if not isinstance(raw_choices, (list, tuple)):
            raw_choices = []
        if not isinstance(labels, (list, tuple)):
            labels = []

        choices: list[Choice] = []
        for index, item in enumerate(raw_choices):
            fallback_label = str(labels[index]) if index < len(labels) else ""
            if isinstance(item, Mapping):
                raw_value = item.get("value", "")
                label = str(item.get("label") or fallback_label or "")
                value = _canonical(raw_value)
            elif hasattr(item, "value"):
                raw_value = getattr(item, "value", "")
                label = str(getattr(item, "label", "") or fallback_label or "")
                value = _canonical(raw_value)
            else:
                value = _canonical(item)
                label = fallback_label
            choices.append(Choice(value=value, label=clean(label)))

        deadline = _deadline_epoch(source.get("deadline"))
        if deadline is None:
            # Older/card projections use expires_at for the same instant.
            deadline = _deadline_epoch(source.get("expires_at"))

        include: list[int] | None = None
        raw_include = source.get("include")
        if isinstance(raw_include, (list, tuple)):
            include = [
                int(value)
                for value in raw_include
                if isinstance(value, int) and not isinstance(value, bool)
            ]

        selected = source.get("selected")
        # A panel that opens with "approve" highlighted turns a stray Enter
        # (for example one meant for the composer) into a decision. The safe
        # default is the deny choice; the operator still moves to approve.
        deny_index = next(
            (index for index, choice in enumerate(choices) if choice.value == "deny"),
            0,
        )
        try:
            selected_index = int(selected) if selected is not None else deny_index
        except (TypeError, ValueError):
            selected_index = deny_index
        if choices:
            selected_index = min(max(selected_index, 0), len(choices) - 1)
        else:
            selected_index = 0

        return cls(
            approval_id=str(source.get("approval_id") or ""),
            title=clean(source.get("title") or t("approval.title")),
            body=clean(source.get("body") or ""),
            choices=choices,
            jobs=jobs,
            deadline=deadline,
            selected=selected_index,
            include=include,
        )

    # ------------------------------------------------------------------ #
    # State machine
    # ------------------------------------------------------------------ #
    def move(self, delta: int) -> None:
        """Move the highlighted choice, wrapping at either end. Choice mode only."""
        if self.mode != "choice" or not self.choices:
            return
        try:
            step = int(delta)
        except (TypeError, ValueError):
            return
        if step == 0:
            return
        self.selected = (self.selected + step) % len(self.choices)
        self._touched = True

    def select_number(self, digit: int | str) -> Decision | None:
        """Choose a numbered row (1-based) and return its decision.

        In choice mode a valid number selects that row and submits immediately.
        ``"i"`` opens the freetext tell flow offered by every deny path.
        Numbers outside the choice rows return None and change nothing.
        """
        if self.mode != "choice":
            return None
        key = str(digit).strip().lower()
        if key in _TELL_KEYS:
            self.start_tell()
            return None
        try:
            number = int(key)
        except (TypeError, ValueError):
            return None
        if 1 <= number <= len(self.choices):
            self.selected = number - 1
            self._touched = True
            return self.submit()
        return None

    def start_tell(self) -> None:
        """Enter the deny-with-instruction flow."""
        self.mode = "tell"

    def start_deny_reason(self) -> None:
        """Enter the optional-reason deny flow."""
        self.mode = "deny_reason"

    def append(self, text: str) -> None:
        """Append typed text to the active freetext buffer."""
        if not text:
            return
        if self.mode == "tell":
            self.tell_text += clean(text)
            self._touched = True
        elif self.mode == "deny_reason":
            self.deny_reason += clean(text)
            self._touched = True

    def backspace(self) -> None:
        """Delete the last character of the active freetext buffer."""
        if self.mode == "tell" and self.tell_text:
            self.tell_text = self.tell_text[:-1]
        elif self.mode == "deny_reason" and self.deny_reason:
            self.deny_reason = self.deny_reason[:-1]

    def cancel(self) -> Decision:
        """Esc: deny. ``cancelled`` is true when nothing was chosen or typed."""
        cancelled = not (
            self._touched
            or self.tell_text.strip()
            or self.deny_reason.strip()
        )
        return Decision(approved=False, choice="deny", cancelled=cancelled)

    def submit(self) -> Decision:
        """Resolve the current mode into a decision (never approves silently)."""
        if self.mode == "tell":
            instruction = self.tell_text.strip()
            return Decision(
                approved=False,
                choice="deny",
                tell=instruction or None,
            )
        if self.mode == "deny_reason":
            reason = self.deny_reason.strip()
            return Decision(
                approved=False,
                choice="deny",
                deny_reason=reason or None,
            )

        choice = self.current_choice()
        canonical = _canonical(choice.value)
        approved = bool(canonical) and canonical != "deny"
        # A batched approve must name its jobs. An absent include stays None so
        # the caller asks for numbers instead of treating it as "all" jobs.
        include = list(self.include) if approved and self.include is not None else None
        return Decision(
            approved=approved,
            choice=canonical or "deny",
            include=include,
        )

    # ------------------------------------------------------------------ #
    # Paging / clock
    # ------------------------------------------------------------------ #
    def next_page(self) -> None:
        self.page = min(self.page_count - 1, max(0, self.page) + 1)

    def previous_page(self) -> None:
        self.page = max(0, min(self.page, self.page_count - 1) - 1)

    @property
    def page_count(self) -> int:
        lines = self._body_lines()
        return max(1, (len(lines) + PAGE_LINES - 1) // PAGE_LINES)

    def countdown(self, now: float) -> str | None:
        """Human countdown for the deadline, or None when there is none."""
        if self.deadline is None:
            return None
        remaining = float(self.deadline) - float(now)
        if remaining <= 0:
            return t("approval.expired")
        seconds = max(1, int(math.ceil(remaining)))
        return t("approval.expires", seconds=seconds)

    def expired(self, now: float) -> bool:
        return self.deadline is not None and float(now) >= float(self.deadline)

    def current_choice(self) -> Choice:
        if not self.choices:
            return Choice(value="deny", label="")
        index = min(max(self.selected, 0), len(self.choices) - 1)
        return self.choices[index]

    # ------------------------------------------------------------------ #
    # Rendering
    # ------------------------------------------------------------------ #
    def render(
        self,
        width: int,
        theme: Theme,
        *,
        now: float | None = None,
        height: int | None = None,
    ) -> list[Text]:
        """Render the panel as rows that are never wider than ``width`` cells."""
        try:
            width = int(width)
        except (TypeError, ValueError):
            width = 0
        if width <= 0:
            return []
        if now is None and self.deadline is not None:
            now = time.time()

        card = Card(width, theme).top()
        card.title(self.title or t("approval.title"), glyph="⚠", token="approvalTitle")
        card.blank()

        lines = self._body_lines()
        total = self.page_count
        page = min(max(self.page, 0), total - 1)
        if total > 1:
            card.line(t("approval.page", page=page + 1, total=total), "muted")
        start = page * PAGE_LINES
        for line in lines[start:start + PAGE_LINES]:
            card.line(line, "approvalBody")

        if self.jobs:
            for position, job in enumerate(self.jobs, start=1):
                index = job.get("index", position)
                name = job.get("name") or ""
                status = job.get("status") or "pending"
                card.line(
                    t("approval.jobs", index=index, name=name, status=status),
                    "muted",
                )
            card.line(t("approval.jobs_hint"), "muted")

        card.blank()
        if self.mode == "tell":
            card.line(t("approval.tell_prompt"), "prompt")
            card.cursor(self.tell_text)
            card.hint(f"{t('steer.sent')} · {t('approval.tell_sent')}")
            card.hint(t("approval.tell_empty"))
        elif self.mode == "deny_reason":
            card.line(t("approval.deny_reason_prompt"), "prompt")
            card.cursor(self.deny_reason)
            card.hint(t("approval.deny_reason_hint"))
        else:
            for position, choice in enumerate(self.choices):
                label = choice.label or choice.value
                card.choice(
                    position + 1, label, selected=position == self.selected
                )
            # Every deny path can add a freetext instruction instead.
            card.extra_choice("i", t("approval.tell_label"))
            card.blank()
            card.hint(t("approval.hint"))

        if self.deadline is not None and now is not None:
            countdown = self.countdown(now)
            if countdown:
                card.countdown(countdown, expired=self.expired(now))

        card.bottom()
        rows = card.rows
        # The caller paints this inside a bounded bottom region. Without a
        # height the panel is unbounded (a batch card can list many jobs),
        # which would push the composer off-screen and break row accounting.
        if height is not None:
            limit = max(3, int(height))
            if len(rows) > limit:
                rows = rows[: limit - 1] + [rows[-1]]
        return rows

    # ------------------------------------------------------------------ #
    # Render helpers
    # ------------------------------------------------------------------ #
    def _body_lines(self) -> list[str]:
        return str(self.body or "").split("\n")


__all__ = ["ApprovalPanel", "Choice", "Decision", "PAGE_LINES"]
