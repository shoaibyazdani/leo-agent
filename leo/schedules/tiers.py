"""Capability tiers for one schedule job (T1 / T2 / T3).

A job is a bundle - schedule, delivery, toolsets, script, model pin - so its
tier is computed from the validated record, never from model text. The tier
answers one question: how much consent does this job need?

``T1`` the user asked for it, and it can only read and talk back to this chat.
``T2`` the model suggested it: notify-only, but unasked, unapproved or pinned.
``T3`` it acts outward: another destination, a script, MCP or write-capable tools.

The tier is advisory metadata for cards and audit rows. It never widens
authority: the schedule service's own operator/grant/card decision is the
authority, and a tier can only explain it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..contracts import TurnContext, is_internal_principal
from .delivery import DeliveryPlan
from .domain import DeliveryTarget, ScheduleSpec

T1 = "T1"
T2 = "T2"
T3 = "T3"

# Toolset entries (tool names or categories) that only read. Deliberately a
# conservative explicit list: ``enabled_toolsets`` accepts both names and
# categories, so a name is trusted only when it is on this list. It mirrors
# the read-only surface named by the design (web, search, vision, transcript
# search) in LEO's own vocabulary. MCP entries are never read-only here, even
# when a server is named like one of these.
#
# ``http_get``/``http_json``/``http_json_paths`` are deliberately absent: a
# fetch is network egress, and in an unattended scheduled run nobody reviews
# each URL. A monitor URL is equally T3 for the same reason.
READ_ONLY_TOOLSETS = frozenset(
    {
        "research",
        "search",
        "vision",
        "web_search",
        "conversation_search",
        "search_all",
        "search_recent_events",
        "find_related",
        "vision_analyze",
    }
)

# A tier is only meaningful for a live human turn. Scheduled, goal,
# unattended and delegated-agent turns carry generated text, not the
# operator's own request.
_LIVE_USER_SOURCES = frozenset({"chat", "gateway", "api", "cli", "web", "tui", "operator"})

_WORD = re.compile(r"[a-z0-9]+")
# Words that describe the act of scheduling rather than the job content.
_STOP_WORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "this", "that", "you", "your",
        "please", "remind", "reminder", "schedule", "scheduled", "job", "task",
        "every", "day", "week", "hour", "minute", "tomorrow", "today", "tonight",
        "will", "can", "could", "would", "should", "let", "know", "about",
    }
)

# A message can schedule something only if it reads like a request to do so.
# "The plants need water" is a statement, not an instruction to act later.
# A bare "at"/"in" is not a cue ("look at the plants", "interested in plants"):
# a time word only counts as part of a real time expression ("at 5", "in 10
# minutes", "tomorrow", "5pm").
_REQUEST_CUE = re.compile(
    r"\b(?:please|remind|schedule|set up|create|check|watch|monitor|notify|"
    r"alert|keep an eye)\b",
    re.IGNORECASE,
)
_RECURRENCE_CUE = re.compile(
    r"\b(?:every|each|daily|weekly|hourly|monthly|yearly|annually|recurring|"
    r"repeat|cron)\b",
    re.IGNORECASE,
)
_TIME_EXPRESSION = re.compile(
    r"\b(?:at|after|before|in|on)\s+\d|"  # at 5, in 10 minutes
    r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b|"  # 5pm, 10:30 am
    r"\b(?:tomorrow|today|tonight|later|once|noon|midnight)\b|"
    r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.IGNORECASE,
)
# A negated message is not a request for the job it names: "Don't water the
# plants" must never ground "Water the plants". Fail closed to T2 (ask).
_NEGATION = re.compile(
    r"\b(?:not|never|without|stop|cancel|skip|avoid|"
    r"don'?t|doesn'?t|won'?t|shouldn'?t|isn'?t|aren'?t)\b",
    re.IGNORECASE,
)
# A bare question ("Should I water the plants?") is not an imperative request.
# These markers turn a question into one ("can you water ...?").
_REQUESTIVE = re.compile(
    r"\b(?:please|can|could|would|will|remind|schedule)\b", re.IGNORECASE
)


@dataclass(frozen=True)
class JobTier:
    """One computed tier plus the reason a human can read later."""

    tier: str
    reason: str

    def as_metadata(self) -> dict[str, str]:
        return {"tier": self.tier, "tier_reason": self.reason}


def _ordered_tokens(text: Any) -> list[str]:
    """Content words in the order they were written (for contiguous matching)."""
    return [
        word
        for word in _WORD.findall(str(text or "").lower())
        if len(word) >= 3 and word not in _STOP_WORDS
    ]


def _contains_contiguous(haystack: list[str], needle: list[str]) -> bool:
    """True when ``needle`` appears as one unbroken phrase inside ``haystack``."""
    if not needle:
        return False
    width = len(needle)
    return any(
        haystack[index : index + width] == needle
        for index in range(len(haystack) - width + 1)
    )


def _job_phrase(spec: ScheduleSpec) -> list[str]:
    """The job's own content as one ordered phrase.

    Only the prompt counts. The name is the model's label, so falling back to
    it would let a model-chosen name ground a job the user never described.
    """
    return _ordered_tokens(spec.prompt)


def user_asked_for_job(turn: TurnContext | None, spec: ScheduleSpec) -> bool:
    """Whether this turn's own user message grounds the job.

    Provenance first: only a live user turn has a user message at all, and
    generated prompts from goals, schedules or subagents never qualify. Then
    grounding, which fails closed to T2 (ask) unless all of these hold:

    - the message carries a scheduling-intent cue ("remind me ...", "every
      day ...", "please ..."), not just the job's words;
    - it is not negated ("Don't water the plants") and not a bare question
      ("Should I water the plants?");
    - the job's content words appear in it as one contiguous phrase, so a
      bag of words picked from different sentences cannot ground the job.
    """
    if turn is None:
        return False
    request = str(getattr(turn, "user_request", "") or "").strip()
    if not request:
        return False
    source = str(turn.source or "").strip().lower()
    if source not in _LIVE_USER_SOURCES:
        return False
    principal = str(turn.principal or "").strip().lower()
    if is_internal_principal(principal):
        return False
    if _NEGATION.search(request):
        return False
    if "?" in request and not _REQUESTIVE.search(request):
        return False
    if not (
        _REQUEST_CUE.search(request)
        or _RECURRENCE_CUE.search(request)
        or _TIME_EXPRESSION.search(request)
    ):
        return False
    wanted = _job_phrase(spec)
    if not wanted:
        # Nothing in the job to ground: never claim the user asked for it.
        return False
    return _contains_contiguous(_ordered_tokens(request), wanted)


def origin_identity(turn: TurnContext | None) -> tuple[str, str | None, str | None] | None:
    """The turn's own destination identity, matching DeliveryTarget.identity()."""
    if turn is None:
        return None
    platform = str(turn.channel or turn.surface or "chat").strip().lower()
    chat_id = str(
        turn.conversation_id or turn.target or turn.principal or "chat"
    )
    thread_id = str(turn.thread_id) if turn.thread_id is not None else None
    return (platform, chat_id, thread_id)


def _plan_stays_here(
    plan: DeliveryPlan | None,
    origin: tuple[str, str | None, str | None] | None,
) -> bool:
    """True when every route is local history, this chat, or the owner's home.

    Thread-aware: the same Telegram chat in another thread is another place.
    """
    if plan is None:
        return False
    if plan.nowhere:
        # No destination at all is not "this chat"; fail closed.
        return bool(plan.local_only)
    for route in plan.routes:
        target = route.target
        if target.kind == "local":
            continue
        if origin is not None and target.identity() == origin:
            continue
        if route.resolved_from == "home":
            # The owner's configured home channel is still the owner.
            continue
        return False
    return True


def _mcp_entry(
    entry: str, mcp_tools: frozenset[str], mcp_servers: frozenset[str]
) -> bool:
    text = str(entry or "").strip().lower()
    if not text:
        return False
    # MCP tool registry names are always ``mcp_<server>_<tool>`` and their
    # category is ``mcp``. A server named ``web`` therefore still reads as MCP.
    if text == "mcp" or text.startswith("mcp_"):
        return True
    return text in mcp_tools or text in mcp_servers


def _tools_tier(
    spec: ScheduleSpec,
    *,
    mcp_tools: frozenset[str],
    mcp_servers: frozenset[str],
    read_only_toolsets: frozenset[str],
) -> str | None:
    """A T3 reason when the job's tool scope is not bounded to read-only."""
    entries = spec.execution.enabled_toolsets
    if entries is None:
        # None inherits the agent's whole scope, which is not bounded to
        # read-only and may include MCP tools. Fail closed.
        if mcp_tools or mcp_servers:
            return "inherits the agent's tool scope, which includes MCP tools"
        return "inherits the agent's full tool scope"
    for entry in entries:
        text = str(entry or "").strip()
        if not text:
            continue
        if _mcp_entry(text, mcp_tools, mcp_servers):
            return "uses MCP tools"
        if text.lower() not in read_only_toolsets:
            return "uses tools beyond the read-only allowlist"
    return None


def job_tier(
    spec: ScheduleSpec,
    *,
    delivery_plan: DeliveryPlan | None = None,
    failure_delivery_plan: DeliveryPlan | None = None,
    turn: TurnContext | None = None,
    review_approved: bool | None = None,
    mcp_tools: Iterable[str] = (),
    mcp_servers: Iterable[str] = (),
    read_only_toolsets: Iterable[str] = READ_ONLY_TOOLSETS,
) -> JobTier:
    """Compute one job's capability tier from its validated record.

    ``review_approved`` is the optional guardian review's verdict: ``False``
    keeps a job at T2 even when the user asked; ``None`` means no review ran.
    """
    mcp_tool_names = frozenset(str(item).lower() for item in mcp_tools)
    mcp_server_names = frozenset(str(item).lower() for item in mcp_servers)
    read_only = frozenset(str(item).lower() for item in read_only_toolsets)
    execution = spec.execution

    if execution.script or execution.no_agent:
        return JobTier(T3, "runs a script")
    if execution.monitor:
        # A monitor is either a script the model controls (run through the
        # ScriptRunner before every occurrence) or a URL the job fetches
        # (network egress). Neither is a read-only, in-chat capability.
        monitor = str(execution.monitor).strip().lower()
        if monitor.startswith(("http://", "https://")):
            return JobTier(T3, "monitors a URL (network egress)")
        return JobTier(T3, "runs a monitor script")
    origin = origin_identity(turn)
    if not _plan_stays_here(delivery_plan, origin):
        return JobTier(T3, "delivers outside this chat")
    if not _plan_stays_here(failure_delivery_plan, origin):
        return JobTier(T3, "reports failures outside this chat")
    tools_reason = _tools_tier(
        spec,
        mcp_tools=mcp_tool_names,
        mcp_servers=mcp_server_names,
        read_only_toolsets=read_only,
    )
    if tools_reason is not None:
        return JobTier(T3, tools_reason)
    if execution.pinned or execution.model or execution.provider:
        return JobTier(T2, "pinned to a model")
    if review_approved is False:
        return JobTier(T2, "a review did not approve it")
    if user_asked_for_job(turn, spec):
        return JobTier(T1, "the user asked for it in this turn")
    return JobTier(T2, "nobody asked for it in this turn")


def _delivery_key(targets: Iterable[DeliveryTarget]) -> str:
    """Stable identity set of a delivery lane, independent of today's origin."""
    identities = sorted(
        ":".join(part or "" for part in target.identity()) for target in targets
    )
    return "local" if not identities else "external:" + "|".join(identities)


# A script's content is part of what was consented to, not just its path:
# Hermes's final #158289 round captured script/monitor code by content at
# card draw and re-checked it at save, because a file swapped between the
# card and the save is a different program than the one the human saw.
# The digest is streamed (bounded memory); a file past the cap is recorded
# as oversize and refused at save rather than partially hashed, so a change
# beyond the hashed prefix can never slip through.
_SCRIPT_DIGEST_MAX_BYTES = 64 * 1024 * 1024
_SCRIPT_DIGEST_CHUNK = 65_536


def script_content_digest(
    script: str, *, scripts_root: str | Path | None = None
) -> str:
    """``sha256:<hex>`` of a script file's content, or a refusal marker.

    Resolution mirrors the compiler/runner: a relative name resolves under
    the operator's scripts root. Anything that cannot be read exactly as
    the runner would read it - missing, a symlink (the runner refuses
    those), a directory, oversize, no root for a relative name - returns
    ``unreadable``/``oversize:<size>`` instead of a digest, so the save-time
    check fails closed instead of consenting to unknown code.
    """
    raw = str(script or "").strip()
    if not raw:
        return "unreadable"
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        if scripts_root is None:
            return "unreadable"
        candidate = Path(scripts_root).expanduser() / candidate
    try:
        if candidate.is_symlink() or not candidate.is_file():
            return "unreadable"
        size = candidate.stat().st_size
        if size > _SCRIPT_DIGEST_MAX_BYTES:
            return f"oversize:{size}"
        digest = hashlib.sha256()
        read = 0
        with candidate.open("rb") as handle:
            while True:
                chunk = handle.read(_SCRIPT_DIGEST_CHUNK)
                if not chunk:
                    break
                read += len(chunk)
                if read > _SCRIPT_DIGEST_MAX_BYTES:
                    return f"oversize:{read}"
                digest.update(chunk)
    except OSError:
        return "unreadable"
    return f"sha256:{digest.hexdigest()}"


_SCRIPT_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def script_source_marker(value: str) -> str:
    """The trailing content marker of a script fingerprint value.

    Parsed structurally from the end, never by substring: a script may
    legitimately be named ``evil@sha256:x.sh``, and a substring test for
    ``@sha256:`` would read that filename as a verified digest and wave an
    oversize/unreadable refusal marker through the save-time check.
    """
    return str(value or "").rsplit("@", 1)[-1]


def is_script_content_digest(marker: str) -> bool:
    """True only for a real ``sha256:<64 hex>`` content digest marker."""
    return _SCRIPT_DIGEST_RE.fullmatch(str(marker or "")) is not None


def _script_source_value(
    script: str, *, scripts_root: str | Path | None = None
) -> str:
    """Fingerprint value for one script source: path plus content digest."""
    return f"script:{script}@{script_content_digest(script, scripts_root=scripts_root)}"


def capability_fingerprint(
    spec: ScheduleSpec,
    *,
    mcp_tools: Iterable[str] = (),
    mcp_servers: Iterable[str] = (),
    read_only_toolsets: Iterable[str] = READ_ONLY_TOOLSETS,
    scripts_root: str | Path | None = None,
) -> dict[str, str]:
    """One comparable value per capability dimension of a job.

    ``job_tier`` answers "how much consent"; a single tier is a maximum, so a
    T3 job that gains a *different* T3 capability (a URL monitor on an
    already-outward job) would otherwise look unchanged. The fingerprint keeps
    the dimensions so an edit can be compared against the consent that was
    actually recorded, not against a tier recomputed under today's turn.

    Delivery is the stored target identity set, not a plan resolved against
    the current turn: an unchanged lane must compare equal even when the edit
    comes from another chat.
    """
    mcp_tool_names = frozenset(str(item).lower() for item in mcp_tools)
    mcp_server_names = frozenset(str(item).lower() for item in mcp_servers)
    read_only = frozenset(str(item).lower() for item in read_only_toolsets)
    execution = spec.execution
    # Case is preserved: a script path is case-sensitive on many filesystems,
    # and a URL's path can be too. Only the scheme test is case-insensitive.
    monitor = str(execution.monitor or "").strip()
    if not monitor:
        monitor_kind = "none"
    elif monitor.lower().startswith(("http://", "https://")):
        monitor_kind = f"url:{monitor}"
    else:
        # A monitor script is a subprocess with LEO's OS privileges - a
        # different capability class than an HTTP fetch, and its path and
        # content are part of what was consented to.
        monitor_kind = _script_source_value(monitor, scripts_root=scripts_root)
    tools_reason = _tools_tier(
        spec,
        mcp_tools=mcp_tool_names,
        mcp_servers=mcp_server_names,
        read_only_toolsets=read_only,
    )
    if tools_reason == "uses MCP tools":
        tools = "mcp"
    elif tools_reason is None:
        tools = "read_only"
    elif "inherits" in tools_reason:
        tools = "inherited"
    else:
        tools = "write"
    script = str(execution.script or "").strip()
    return {
        "script": (
            _script_source_value(script, scripts_root=scripts_root)
            if script else "none"
        ),
        "no_agent": "yes" if execution.no_agent else "no",
        "monitor": monitor_kind,
        "delivery": _delivery_key(spec.delivery),
        "failure_delivery": _delivery_key(spec.failure_delivery),
        "tools": tools,
        "pin": "yes" if (execution.pinned or execution.model or execution.provider) else "no",
    }


# Ordered least to most capable per dimension. An unknown new value is ranked
# as the most capable (fail closed); an unknown base value is the least
# capable (err low, never high).
_CAPABILITY_RANK: dict[str, dict[str, int]] = {
    "no_agent": {"no": 0, "yes": 1},
    "pin": {"no": 0, "yes": 1},
}
# Source dimensions compare by value: any change to a different non-none
# source (url -> script, script:a -> script:b) raises; dropping to none does
# not.
_SOURCE_DIMENSIONS = frozenset({"script", "monitor"})
# Tool scope is a substituted identity, not an ordered quantity: write and MCP
# lists can each do things the other cannot, and an inherited scope can do
# everything. Any change of scope (even read_only -> mcp or mcp -> read_only)
# asks again, so no swap is silent.
_SCOPE_DIMENSIONS = frozenset({"tools"})
# Delivery lanes compare as identity sets: adding a destination raises, an
# unchanged or narrower lane does not.
_DELIVERY_DIMENSIONS = frozenset({"delivery", "failure_delivery"})


def _delivery_identities(value: Any) -> set[str]:
    text = str(value or "")
    if not text.startswith("external:"):
        return set()
    return {item for item in text[len("external:"):].split("|") if item}


def fingerprint_raises(
    base: Mapping[str, Any] | None, new: Mapping[str, Any] | None
) -> bool:
    """True when any capability dimension grew from ``base`` to ``new``."""
    before_all = base or {}
    after_all = new or {}
    for key in _DELIVERY_DIMENSIONS:
        after = _delivery_identities(after_all.get(key))
        before = _delivery_identities(before_all.get(key))
        if not after.issubset(before):
            return True
    for key in _SOURCE_DIMENSIONS:
        before = str(before_all.get(key) or "none")
        after = str(after_all.get(key) or "none")
        if after != before and after != "none":
            return True
    for key in _SCOPE_DIMENSIONS:
        if str(before_all.get(key) or "") != str(after_all.get(key) or ""):
            return True
    for key, ranks in _CAPABILITY_RANK.items():
        before = ranks.get(str(before_all.get(key) or ""), 0)
        after = ranks.get(
            str(after_all.get(key) or ""), max(ranks.values(), default=0)
        )
        if after > before:
            return True
    return False


__all__ = [
    "JobTier",
    "READ_ONLY_TOOLSETS",
    "T1",
    "T2",
    "T3",
    "capability_fingerprint",
    "fingerprint_raises",
    "is_script_content_digest",
    "job_tier",
    "origin_identity",
    "script_content_digest",
    "script_source_marker",
    "user_asked_for_job",
]
