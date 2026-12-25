"""Configuration loading. Secrets are referenced by environment-variable name, never stored."""

from __future__ import annotations

import os
import re
from datetime import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import AliasChoices, BaseModel, Field, field_validator

# Environment-variable names are identifiers, never secret values. Keeping the
# strict grammar here prevents a credential accidentally being pasted into a
# "*_env" field (which would then be committed inside the config file).
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_TRUE_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off"})

# Bounded fan-out for channel turns. Different conversations may overlap; turns
# inside one conversation stay serial. Four is a conservative default: enough
# parallelism for separate chats without opening an unbounded number of models,
# shells and provider connections at once.
DEFAULT_TURN_CONCURRENCY = 4
MAX_TURN_CONCURRENCY = 32


def bounded_turn_concurrency(value: int | None) -> int:
    """Clamp a caller-supplied fan-out to the safe, documented range."""
    if value is None:
        return DEFAULT_TURN_CONCURRENCY
    return max(1, min(MAX_TURN_CONCURRENCY, int(value)))


def _parse_env_bool(env_name: str, raw: str) -> bool:
    """Parse a boolean env override strictly (never fail open on a typo)."""
    token = raw.strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    allowed = ", ".join(sorted(_TRUE_TOKENS | _FALSE_TOKENS))
    raise ValueError(f"{env_name} must be one of {allowed}; got {raw!r}")


_MOCK_FALLBACK_ENV = "LEO_ALLOW_MOCK_FALLBACK"
_MOCK_FALLBACK_MODELS_ENV = "LEO_MODELS_ALLOW_MOCK_FALLBACK"


def _mock_fallback_env_override() -> bool | None:
    """Return the strict env opt-in for automatic mock injection, if set.

    Both the short form and the generic ``LEO_MODELS_<FIELD>`` form are
    accepted. An invalid token or a conflict between the two fails closed.
    """
    values: list[bool] = []
    for env_name in (_MOCK_FALLBACK_ENV, _MOCK_FALLBACK_MODELS_ENV):
        if env_name in os.environ:
            values.append(_parse_env_bool(env_name, os.environ[env_name]))
    if not values:
        return None
    if any(value != values[0] for value in values[1:]):
        raise ValueError(f"{_MOCK_FALLBACK_ENV} conflicts with {_MOCK_FALLBACK_MODELS_ENV}")
    return values[0]


def _is_opencode_inference_gateway(url: str | None) -> bool:
    """True only for the OpenCode Go inference endpoint LEO is built against.

    OpenCode exposes several surfaces. The IDE's ``/zen/go`` endpoint is a
    different product path, and a shared shell often exports it (or another
    Anthropic-compatible gateway) as ``ANTHROPIC_BASE_URL``. LEO must not adopt
    that value as its own opencode-go provider: this project's gateway is the
    ``/inference/go/anthropic`` endpoint, and only that one gets the session
    header this provider needs.
    """
    if not url:
        return False
    try:
        parsed = urlparse(str(url))
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")
    return host == "opencode.ai" and path == "/inference/go/anthropic"


def upstream_provider(config: Any) -> str | None:
    """Name the service that actually serves a model slot's requests.

    Explicit ``provider:`` wins. Otherwise the base_url host is the evidence we
    have: a slot keyed ``deepseek-v4.1-flash`` pointed at
    ``https://opencode.ai/zen/go`` is a model ON opencode.ai, not a provider
    called "deepseek-v4.1-flash". Returns ``None`` when neither exists rather
    than inventing a name.
    """
    if config is None:
        return None
    explicit = getattr(config, "provider", None)
    if not explicit and isinstance(config, dict):
        explicit = config.get("provider")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    kind = getattr(config, "kind", None)
    if not kind and isinstance(config, dict):
        kind = config.get("kind")
    if str(kind or "").strip().lower() == "mock":
        return "mock"
    base_url = getattr(config, "base_url", None)
    if not base_url and isinstance(config, dict):
        base_url = config.get("base_url")
    if not base_url:
        return None
    try:
        host = (urlparse(str(base_url)).hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    for prefix in ("api.", "www."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host or None


def _validate_env_name(field: str, value: str | None) -> str | None:
    if value is None:
        return None
    if not _ENV_NAME_RE.match(value):
        raise ValueError(
            f"{field} must be an environment-variable NAME, not a value; got {value!r}"
        )
    return value


class PathConfig(BaseModel):
    data: Path = Path(".leo/data")
    logs: Path = Path(".leo/logs")
    workspaces: Path = Path(".leo/workspaces")
    exports: Path = Path(".leo/exports")
    # Whitelist root for outbound attachments. Configured here, resolved by the
    # composition root and handed to the Gateway once: no per-call argument can
    # widen it, so a tool call cannot turn the whitelist into "anywhere".
    outbound_media: Path = Path(".leo/media/outbound")


class ApprovalNotifyConfig(BaseModel):
    """Where a pending HIGH-risk approval is announced to the operator.

    Without this, a request only lands in SQLite and ``GET /approvals``, so a
    gated action stalls silently until it expires. ``enabled`` is False by
    default: the operator opts in by naming a channel and a target they own.
    Notification never grants authority — it only tells a human that a decision
    is waiting.
    """

    enabled: bool = False
    channel: str = ""
    # The operator's own address on that channel. Never a value taken from a
    # model or a chat message.
    target: str = ""


class PreActionReviewConfig(BaseModel):
    """Mandatory independent review between a proposed tool call and execution.

    Static checks always run (policy layer, hardline floor, path roots,
    argument digest). The model stage below is off by default: ``enabled``
    turns it on for the risk tiers in ``tiers``, and any model error, timeout
    or unparseable answer fails closed. Operator-owned only - no tool argument
    or model output feeds these switches, so an agent cannot disable its own
    review.
    """

    enabled: bool = False
    tiers: list[str] = Field(default_factory=lambda: ["high"])
    # Empty means the configured default chat model; a provider key or model id
    # pins a cheaper reviewer.
    model: str = ""
    timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    max_argument_chars: int = Field(default=4_000, ge=200, le=20_000)

    @field_validator("tiers")
    @classmethod
    def _check_tiers(cls, values: list[str]) -> list[str]:
        allowed = {"low", "medium", "high"}
        cleaned: list[str] = []
        for item in values:
            text = str(item).strip().lower()
            if text not in allowed:
                raise ValueError(f"tiers must be among {sorted(allowed)}; got {item!r}")
            if text not in cleaned:
                cleaned.append(text)
        return cleaned


class SecurityConfig(BaseModel):
    workspace_only: bool = True
    allow_medium_risk: bool = True
    high_risk_requires_approval: bool = True
    # Smart shell policy. The hardline blocklist is always enforced.
    # smart: read-only/test commands run, risky/unknown commands ask, hardline
    # denies. manual: every shell command asks. off: risky commands run (yolo),
    # hardline still denies. deny_commands are glob patterns that always deny.
    shell_enabled: bool = True
    shell_mode: Literal["smart", "manual", "off"] = "smart"
    # One command, one deadline. 180s is the default an operator expects for a
    # real command; a hardcoded 30s ceiling elsewhere silently overrode this.
    shell_timeout_seconds: int = Field(default=180, ge=1, le=3600)
    shell_max_output_bytes: int = Field(default=200_000, ge=1_000, le=2_000_000)
    deny_commands: list[str] = Field(default_factory=list)
    approval_timeout_seconds: int = 900
    # Hold a chat turn while a HIGH-risk approval is pending, bounded by
    # approval_timeout_seconds. Approved -> the same tool call resumes;
    # denied/expired/timed out -> a denial the model can answer, instead of
    # ending the turn and forgetting that the human already approved. Off by
    # default so CLI/API callers keep the immediate ApprovalRequired contract;
    # the shipped leo.yaml enables it for chat surfaces.
    wait_for_approval: bool = False
    approval_poll_seconds: float = Field(default=2.0, ge=0.05, le=60.0)
    # How HIGH-risk calls are handled:
    #   smart  - allow normal workspace shell under a workspace trust; prompt for
    #            the rest with once / this-command / trust-workspace options
    #   manual - always prompt (approval grants are ignored)
    #   off    - run HIGH-risk calls without ordinary prompts (hardline/deny and
    #            path rules still apply)
    approval_mode: Literal["smart", "manual", "off"] = "smart"
    # How long the "Trust workspace" button authorizes normal shell in one
    # workspace. The reference tools default to "until revoked"; 30 days is the
    # shipped middle ground and is configurable.
    workspace_trust_days: float = Field(default=30.0, ge=0.0, le=3650.0)
    # How long an approval remembered for one task/conversation keeps covering
    # the same kind of work (program prefix for shell, directory for path tools).
    conversation_grant_seconds: int = Field(default=8 * 60 * 60, ge=60, le=30 * 86400)
    # In smart mode, ask a cheap model to review a HIGH shell call that no
    # grant covers before bothering a human: allow once, deny with a reason, or
    # ask. Ordinary interpreters (python/node) and unclassified dev commands
    # reach it; hardline destructive/credential/privilege reasons still require
    # a human.
    reviewer_enabled: bool = True
    # Empty means the configured default chat model; set a provider key or model
    # id to pin a cheaper reviewer.
    reviewer_model: str = ""
    reviewer_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    max_tool_calls_per_task: int = 200
    # Server-side ceiling: no caller hint (or configured per-task cap) may
    # exceed this value. 200 matches the legacy default cap.
    max_tool_calls_ceiling: int = 200
    max_agent_depth: int = 3
    redact_patterns: list[str] = Field(
        default_factory=lambda: [
            # Assignment-shaped secrets (keep first: legacy behaviour).
            r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+",
            r"sk-[A-Za-z0-9_-]{12,}",
            r"gh[pousr]_[A-Za-z0-9]{20,}",
            # Cloud/provider key families.
            r"\b(?:AKIA|ASIA|AIDA|AROA|AGPA|AIPA|ANPA|ANVA)[A-Z0-9]{16}\b",
            r"(?i)\baws[_-]?(?:secret[_-]?)?(?:access[_-]?)?key\s*[:=]\s*\S+",
            r"\bAIza[0-9A-Za-z_-]{35}\b",
            r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b",
            r"github_pat_[A-Za-z0-9_]{20,}",
            r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b",
            # Slack workspace/bot/user tokens.
            r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",
            # JSON Web Tokens (base64url header.payload.signature).
            r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
            # Credentials embedded in URLs (basic auth).
            r"(?i)\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s/@]+@",
            # PEM private-key blocks, including the enclosing markers.
            r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----[\s\S]*?"
            r"-----END (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----",
        ]
    )
    # OpenClaw-like default: the whole filesystem is inside the workspace,
    # so a read or write outside the repo never asks by itself. Destructive,
    # credential, outbound and restart work still asks via its own rules.
    # An operator who wants a confined workspace sets allowed_roots
    # explicitly in leo.yaml, which replaces this default.
    allowed_roots: list[Path] = Field(default_factory=lambda: [Path("/")])
    # Operator opt-in for additional terminal executables (basenames). The
    # builtin allowlist stays in force; this only extends it.
    allowed_executables: list[str] = Field(default_factory=list)
    # Capability grants available to tool callers. ``None`` means "no explicit
    # grant policy was configured" (legacy risk-only enforcement); an explicit
    # list — including an empty one — makes ToolSpec.permissions mandatory and
    # fails closed on any missing/partial grant.
    grants: list[str] | None = None
    notify: ApprovalNotifyConfig = Field(default_factory=ApprovalNotifyConfig)
    # Independent pre-action review (P7). Appended at the end so the block
    # stays a clean, mergeable addition; default off keeps existing behaviour.
    pre_action_review: PreActionReviewConfig = Field(
        default_factory=PreActionReviewConfig
    )


class ModelProviderConfig(BaseModel):
    """One model slot on one upstream service.

    The dict key in ``models.providers`` names the SLOT, which in a
    single-gateway install is the model id itself (``deepseek-v4.1-flash``).
    It is not a provider: one gateway (``base_url``) can serve every slot.
    ``provider`` names that upstream service explicitly; when it is omitted,
    :func:`upstream_provider` falls back to the base_url host so status output
    can still name the real provider instead of echoing a model id.
    """

    kind: str = "anthropic-compatible"  # anthropic-compatible | openai-compatible | openai-responses | mock
    base_url: str | None = None
    api_key_env: str | None = None
    model: str = ""
    # Upstream provider name, e.g. "opencode-go". Optional: derived from
    # base_url when absent, so no config has to be rewritten to be truthful.
    provider: str | None = None
    capabilities: list[str] = Field(
        default_factory=lambda: ["text", "streaming", "tools", "structured", "usage"]
    )
    context_window: int = 128_000
    enabled: bool = True
    cost_per_million_input: float = 0.0
    cost_per_million_output: float = 0.0
    timeout_seconds: float = 120.0
    # Same-provider retries for transient failures. None inherits the global
    # models.retry.max_retries default (3); set explicitly to override per slot.
    max_retries: int | None = Field(default=None, ge=0, le=10)
    # A provider's Retry-After above this cap fails over immediately instead of
    # blocking an interactive turn.
    max_retry_after_seconds: float = Field(default=60.0, ge=0.0, le=600.0)
    retry_jitter: bool = True
    # Output-token ceiling per turn. A reasoning model spends this budget on
    # thinking first; too small a ceiling produces a turn with no text and no tool
    # call, which is refused as an empty response.
    max_tokens: int = 32_000
    # Non-secret headers required by some gateways, e.g. x-opencode-session.
    # Secret header VALUES are never stored: use extra_header_env instead.
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_header_env: dict[str, str] = Field(default_factory=dict)
    # Optional per-model reasoning effort (none|minimal|low|medium|high|xhigh|
    # max|ultra). Unset means the global models.reasoning_effort applies. This
    # is a config default; /reasoning overrides it live for the session.
    reasoning_effort: str | None = None
    # Optional narrowing of the wire vocabulary this model accepts. When unset,
    # the widest wire for the adapter is assumed and the level is clamped onto
    # it. Declare the real set when a gateway rejects a level with HTTP 400.
    reasoning_efforts: list[str] = Field(default_factory=list)
    # Optional vendor mapping applied before nearest-level clamping, for wires
    # where a level's positional meaning differs (e.g. {"medium": "high"}).
    reasoning_overrides: dict[str, str] = Field(default_factory=dict)
    # How effort is expressed on the wire:
    #   auto   - adaptive effort for modern Claude models, thinking budget for
    #            other Anthropic-compatible models, reasoning_effort for OpenAI
    #   effort - adaptive effort / output_config.effort
    #   budget - thinking.budget_tokens (legacy Anthropic models)
    #   off    - never send a reasoning parameter for this provider
    reasoning_style: Literal["auto", "effort", "budget", "off"] = "auto"
    # Whether the provider may return a readable reasoning SUMMARY. Raw
    # chain-of-thought is never forwarded to a reply.
    reasoning_summaries: bool = True

    @field_validator("api_key_env")
    @classmethod
    def _check_api_key_env(cls, value: str | None) -> str | None:
        return _validate_env_name("api_key_env", value)

    @field_validator("extra_header_env")
    @classmethod
    def _check_extra_header_env(cls, values: dict[str, str]) -> dict[str, str]:
        for key, env_name in values.items():
            _validate_env_name(f"extra_header_env[{key!r}]", env_name)
        return values


DEFAULT_VISION_PROMPT = (
    "Read this image for an agent that cannot see it. Say what it is in one line, "
    "then every detail that matters: visible text verbatim, numbers, names, UI state, "
    "errors, and anything unusual. Be concrete and complete; no preamble, no offers to help."
)


class VisionConfig(BaseModel):
    """A separate vision slot, mirroring Hermes' auxiliary vision router.

    The chat model is chosen for reasoning and is often text-only (this box runs a
    deepseek default). Reading an image is therefore its own call on its own
    provider: the turn receives the DESCRIPTION as text, so a photo never depends
    on the chat model being multimodal and never reaches it as pixels.

    ``mode``: ``describe`` always routes images through the vision slot, ``native``
    attaches them to the chat model (only for a declared-vision main model),
    ``auto`` describes when the chat model did not declare ``vision``, ``off``
    disables the feature and leaves today's behaviour.
    """

    enabled: bool = True
    mode: str = "describe"
    # Slot name from ``models.providers``; when absent the first enabled provider
    # that declares ``vision`` is used.
    provider: str | None = None
    prompt: str = DEFAULT_VISION_PROMPT
    # A description longer than this is cut: the main model needs the facts, not
    # an essay that eats its context.
    max_description_chars: int = 6_000
    max_tokens: int = 2_000

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, value: str) -> str:
        allowed = {"auto", "describe", "native", "off"}
        if value not in allowed:
            raise ValueError(f"mode must be one of {sorted(allowed)}")
        return value


class ModelRetryConfig(BaseModel):
    """Model-call retry / failover / turn-recovery policy (issue #408).

    One dropped connection must not kill a turn: transient failures retry on
    the same provider, then fail over, then the turn loop recovers the failed
    model call — all inside one wall-clock/attempt budget so a dead provider
    cannot hang an interactive turn. Per-provider ``max_retries``,
    ``max_retry_after_seconds`` and ``retry_jitter`` remain overrides.
    """

    # Same-provider retries (so 4 attempts) for transport/timeout/server drops.
    max_retries: int = Field(default=3, ge=0, le=10)
    # Backoff 1s, 2s, 4s with jitter, capped here.
    backoff_base_seconds: float = Field(default=1.0, ge=0.0, le=60.0)
    backoff_cap_seconds: float = Field(default=8.0, ge=0.0, le=300.0)
    # Whole-turn recovery ceiling across providers and model-call rounds.
    turn_recovery_budget_seconds: float = Field(default=90.0, ge=0.0, le=3_600.0)
    turn_recovery_max_attempts: int = Field(default=8, ge=1, le=100)
    # Reasoning/tool fragments only (no final-answer text): discard the partial
    # and retry/fail over. "never" restores the old any-output-stops-retry rule.
    retry_after_partial: Literal["discard", "never"] = "discard"
    # One status line only when recovery runs longer than this (failover is
    # always announced once).
    status_after_seconds: float = Field(default=5.0, ge=0.0, le=600.0)


class ModelConfig(BaseModel):
    default: str = "opencode-go"
    # No implicit mock fallback: an unset fallback means exactly that. Mock is
    # only usable when explicitly configured or when the opt-in below is set.
    fallback: str | None = None
    providers: dict[str, ModelProviderConfig] = Field(default_factory=dict)
    escalation_limit: int = 2
    # A rate-limited or transiently failing provider is skipped for this long,
    # so the next call fails over instead of hammering it.
    failover_on_transient: bool = True
    rate_limit_cooldown_seconds: float = Field(default=30.0, ge=0.0, le=3_600.0)
    rate_limit_cooldown_max_seconds: float = Field(default=3_600.0, ge=0.0, le=86_400.0)
    transient_cooldown_seconds: float = Field(default=10.0, ge=0.0, le=3_600.0)
    # Retry/failover/turn-recovery policy; see ModelRetryConfig.
    retry: ModelRetryConfig = Field(default_factory=ModelRetryConfig)
    # Images are read by their own provider/model, never by the chat model unless
    # it declares vision AND the operator asks for native routing.
    vision: VisionConfig = Field(default_factory=VisionConfig)
    temperature: float = 0.2
    # Global default reasoning effort. Unset means no reasoning parameter is
    # sent; a per-provider reasoning_effort or a live /reasoning overrides it.
    reasoning_effort: str | None = None
    # Global default for concise reasoning summaries in replies. Never exposes
    # raw chain-of-thought: only provider summaries and execution notes.
    reasoning_show: bool = False
    # Opt-in for *automatic* mock injection when nothing live is routable.
    # An explicit ``kind: mock`` provider in config is itself an opt-in and
    # remains legal without this flag.
    allow_mock_fallback: bool = False


class CompactionConfig(BaseModel):
    """Durable conversation compaction policy.

    Only names and numbers live here; the summarizer is whichever model the
    router already routes to unless ``model`` pins one.
    """

    enabled: bool = True
    # Fraction of the context budget that triggers automatic compaction.
    threshold: float = 0.9
    # Estimated tokens kept verbatim after the compacted boundary.
    keep_recent_tokens: int = 20_000
    # Character cap for the summarizer input, so one huge session cannot
    # build an unbounded prompt.
    summary_input_chars: int = 160_000
    # Corrective attempts after a failed quality audit.
    corrective_attempts: int = 2
    # ``strict`` requires opaque identifiers to survive the summary.
    identifier_policy: str = "strict"
    # Persist durable facts from the span leaving model context.
    memory_flush: bool = True
    # Automatic behaviour when summarization times out or returns nothing.
    on_timeout: str = "deterministic"
    # Wall-clock ceiling on one summarizer/audit model call, so a hung provider
    # degrades to the deterministic boundary instead of hanging the turn.
    summarizer_timeout_seconds: float = Field(default=120.0, ge=5, le=3600)
    # A provider that refuses the prompt for size gets one compaction and one
    # retry of the same turn, instead of an error for work that now fits.
    # "off" surfaces the provider error unchanged.
    overflow_retry: str = "on"
    # Optional summarizer override; empty means the active session model.
    model: str = ""
    # Tell the operator on the asking chat when auto-compaction commits.
    notice: bool = True
    # Carry the first real user ask through the durable summary verbatim, so an
    # interrupted/resumed turn never loses its objective.
    protect_objective: bool = True
    objective_chars: int = Field(default=4_000, ge=200, le=20_000)


class ContextConfig(BaseModel):
    """Per-turn context shaping, separate from durable compaction."""

    max_message_chars: int = Field(default=12_000, ge=0)
    tool_output_chars: int = Field(default=2_000, ge=0)
    max_memories: int = Field(default=5, ge=0)
    # Global default for automatic memory recall. A per-request flag or a
    # per-conversation setting overrides it; ``false`` skips recall everywhere
    # without deleting anything.
    recall_enabled: bool = True
    compact: bool = True
    min_memory_score: float = Field(default=0.0, ge=0.0)
    protect_head_messages: int = Field(default=2, ge=0, le=50)
    protect_head_tokens: int = Field(default=4_000, ge=0)
    protect_tail_messages: int = Field(default=2, ge=0, le=50)
    protect_tail_tokens: int = Field(default=6_000, ge=0)


class AutoNoteConfig(BaseModel):
    """Autonomous memory-note learning.

    LEO derives notes from its own durable history (the operator's statements,
    bounded tool/run trajectories) and, by default, writes the safe ones
    without asking. The sanitizer still drops secrets and instruction-shaped
    text, every note carries evidence hashes, dedupe runs before the write, and
    a supersede of an existing memory stays approval-bound.

    Set ``enabled: false`` to restore the approval gate for every note.
    """

    enabled: bool = True
    # Source kinds the engine may write unattended. ``external`` is refused by
    # the policy validator, so web/tool-injected text cannot become a note.
    trusted_sources: list[str] = Field(
        default_factory=lambda: ["user", "tool", "run"]
    )
    # Categories eligible for an unattended write. Personal/project facts are
    # included because they are exactly what the operator expects LEO to
    # remember; remove them to keep those approval-bound.
    allowed_categories: list[str] = Field(
        default_factory=lambda: [
            "working", "episodic", "semantic", "procedural",
            "personal", "project", "organizational",
        ]
    )
    max_confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    promote_facts: bool = False
    # Required for the personal/organizational/project categories above.
    allow_high_risk_categories: bool = True
    allow_unattended_writes: bool = True


class ReviewConfig(BaseModel):
    """Post-turn skill review (bounded, evidence-backed, proposal-only writes)."""

    enabled: bool = True
    # Completed non-harness turns between automatic reviews for one
    # conversation. 0 disables automatic runs but keeps the explicit path.
    interval_turns: int = Field(default=5, ge=0, le=100)
    # One review is a bounded model loop, never an open-ended agent session.
    # The final model call is reserved for the summary, and a review applies at
    # most one skill change and one memory proposal before it must stop.
    max_tool_rounds: int = Field(default=12, ge=1, le=50)
    max_input_tokens: int = Field(default=48_000, ge=1_000, le=2_000_000)
    timeout_seconds: float = Field(default=120.0, ge=5.0, le=3600.0)
    # A transcript shorter than this is not evidence of a reusable class of
    # work; the review skips without spending a model call.
    min_transcript_chars: int = Field(default=200, ge=0, le=100_000)
    # Empty = the configured default chat model.
    model: str = ""
    # Whether the review may propose memory notes in addition to skills.
    capture_memory: bool = True
    # Background skill writes apply directly by default. Set true to stage
    # them for /skills approve instead. Interactive writes are unaffected.
    write_approval: bool = False
    # Explicit /learn may gather a source with read-only local and web tools.
    # Writes are direct because the user asked for this skill.
    learn_enabled: bool = True
    learn_max_tool_rounds: int = Field(default=24, ge=1, le=80)
    learn_max_input_tokens: int = Field(default=96_000, ge=1_000, le=2_000_000)
    learn_allow_network: bool = True
    # Bounded transcript replay.
    max_messages: int = Field(default=80, ge=4, le=400)
    max_transcript_chars: int = Field(default=60_000, ge=1_000, le=1_000_000)
    # Tool output is data; only a short preview is replayed to the reviewer.
    tool_preview_chars: int = Field(default=500, ge=0, le=5_000)


class SelfImprovementConfig(BaseModel):
    """Approval-free skill learning from the agent's own recurring work.

    This only governs inert skills and review notes. Standing instructions are
    not authored by this engine. Safety rules, secrets, hardline permissions
    and model/provider settings are never eligible, and every write is still
    validated before it is durable.
    """

    enabled: bool = True
    # Nightly review runs on the durable scheduler (UTC cron); one pass per day.
    nightly_cron: str = "0 3 * * *"
    # Distinct turns/tasks with the same tool pattern before a skill is saved.
    min_recurrences: int = Field(default=3, ge=2, le=20)
    # Corrections of a learned skill before it is retired (kept, never deleted).
    max_corrections: int = Field(default=3, ge=2, le=20)
    # Nightly pass flags a learned skill as stale after this many days unused.
    unused_after_days: int = Field(default=30, ge=1, le=3650)


class StorageConfig(BaseModel):
    """Durable-state retention.

    Events and deliveries are append-only by design, so without a pass the
    audit/outbox tables outgrow the actual conversation data. Retention only
    removes already-delivered records; pending work and recent rows stay.
    """

    snapshot_keep: int = Field(default=2, ge=1, le=100)
    snapshot_compress: bool = False
    disk_alerts: bool = False
    # Watch, compact, reclaim and critical thresholds in MiB.
    budget_mib: tuple[int, int, int, int] = (500, 1024, 2048, 5120)
    budget_actions: bool = False

    @field_validator("budget_mib")
    @classmethod
    def ordered_budget(cls, values):
        if values[0] <= 0 or any(a >= b for a, b in zip(values, values[1:])):
            raise ValueError("storage thresholds must be positive and strictly increasing")
        return values

    retention_batch_size: int = Field(default=50, ge=1, le=500)
    retention_enabled: bool = True
    # Daily at 03:30 local (Asia/Karachi by default), after the nightly review.
    # The cron is wall-clock text; ``retention_timezone`` decides which clock.
    retention_cron: str = "30 3 * * *"
    retention_timezone: str = "Asia/Karachi"
    # These defaults are the pre-#279 behavior: an upgrade never tightens a
    # window on its own. Operators can shorten them (7d events / 3d deliveries
    # is the recommended profile for a busy gateway).
    event_days: int = Field(default=30, ge=1, le=3650)
    delivery_days: int = Field(default=14, ge=1, le=3650)
    # Failed/dead-letter rows are replay evidence: keep them longer than
    # successful terminal rows (delivered/processed/cancelled).
    failed_delivery_days: int = Field(default=30, ge=1, le=3650)
    # Terminal task payloads keep their identity and audit row, but the bulky
    # plan/history/evidence/result JSON is capped after this window.
    # Optional earlier cap for oversized finished outputs, independent of disk pressure.
    large_output_hours: int = Field(default=0, ge=0, le=87600)
    task_days: int = Field(default=180, ge=7, le=3650)
    # 0 disables deleting terminal task rows (the payload cap above still
    # applies). A task referenced by an agent run is kept until that run goes.
    task_retention_days: int = Field(default=0, ge=0, le=3650)
    # 0 disables deleting finished agent runs. They are execution evidence.
    agent_run_days: int = Field(default=0, ge=0, le=3650)
    # 0 disables deleting whole message rows; tool-output capping still runs.
    # When enabled, ``message_keep_recent`` always protects the newest rows of
    # every conversation from the age cutoff.
    message_days: int = Field(default=0, ge=0, le=3650)
    message_keep_recent: int = Field(default=200, ge=0, le=100_000)
    task_payload_chars: int = Field(default=4_000, ge=500, le=100_000)
    # Old tool output is data, not conversation: cap it after this window.
    inline_tool_bytes: int = Field(default=16384, ge=1024, le=1048576)
    tool_content_days: int = Field(default=30, ge=1, le=3650)
    tool_content_chars: int = Field(default=4_000, ge=500, le=100_000)
    # The newest turns stay verbatim regardless of age: a session being read
    # right now must never lose the tool results it is about to reuse.
    tool_keep_recent_turns: int = Field(default=40, ge=0, le=10_000)
    # model_usage is a counter, not evidence; 0 keeps it forever.
    usage_days: int = Field(default=365, ge=0, le=36_500)
    # Off by default: an upgrade must not start taking an exclusive lock on the
    # database. When enabled, the first guarded VACUUM also converts the
    # database to auto_vacuum=INCREMENTAL so later passes are cheap.
    vacuum_enabled: bool = False

    # Per-turn token breakdowns are one small row per turn; keep the newest
    # rows and drop the rest so the table stays bounded.
    context_breakdown_rows: int = Field(default=20_000, ge=100, le=1_000_000)


class ArtifactsConfig(BaseModel):
    """Artifact Library bounds and retention.

    Artifact bytes stay on disk; one ``artifacts`` row indexes each file. A
    per-class retention window (measured from ``created_at``) decides when a
    row may be pruned; ``0`` means keep until deleted. The library is also
    capped by bytes and rows, oldest first, so a busy agent cannot fill the
    disk. The existing ``storage.retention_enabled`` switch turns off the
    time-based expiry (the byte/row caps still apply).
    """

    enabled: bool = True
    # One artifact's size cap, checked before anything is hashed or stored.
    max_bytes: int = Field(default=25 * 1024 * 1024, ge=1, le=1024 * 1024 * 1024)
    # Whole-library caps, enforced oldest-first on every register.
    max_total_bytes: int = Field(default=256 * 1024 * 1024, ge=1)
    max_rows: int = Field(default=5_000, ge=1)
    # Retention class used when a caller does not name one.
    default_retention: str = "default"
    # Class -> days. A missing class falls back to ``default``; 0 never expires.
    retention_days: dict[str, int] = Field(
        default_factory=lambda: {"default": 30, "temporary": 1, "pinned": 0}
    )


class MemoryNoticeConfig(BaseModel):
    """One-line chat log when a durable memory is saved, updated or removed.

    A write is otherwise invisible until it changes a future answer, so the
    operator sees ``\U0001f9e0 Memory saved — "…"`` on the chat that caused it.
    A repeat of the identical line is held back for ``min_interval_seconds`` so
    a supersede (created + updated in one accept) cannot double-post. Off by
    default: a headless deployment has no chat to write into.
    """

    enabled: bool = False
    prefix: str = "\U0001f9e0 Memory"
    silent: bool = True
    min_interval_seconds: float = Field(default=5.0, ge=0.0, le=3600.0)


class ReplayPruningConfig(BaseModel):
    """Replay-time clearing of old tool output (issue 193, Phase 1).

    Tool results are ~97% of stored conversation. ``ContextOptimizer`` already
    truncates every tool result over ``context.tool_output_chars`` on the same
    request, so this layer only *clears*: an old result becomes a short
    placeholder, which saves ~1,910 more characters than a 2,000-char truncated
    body and keeps the message shape intact where the optimizer would evict a
    whole group.

    Pruning changes what is replayed, never what is stored: the transcript stays
    byte-identical and every prompt row is still traceable to its stored row.
    """

    enabled: bool = True
    #: Clearing starts once replayed text passes this share of the budget.
    #: Set 1.0 to disable clearing while keeping the layer wired.
    clear_at_ratio: float = Field(default=0.5, ge=0.0, le=1.0)
    #: The newest N tool results are never cleared: the model is still using them.
    keep_recent_tools: int = Field(default=6, ge=0, le=200)


class MemoryConfig(BaseModel):
    """Durable-memory upkeep (#81). Recall itself always runs; this only
    controls the background dedupe/merge/expiry pass on LEO's scheduler."""

    upkeep_enabled: bool = True
    # Hourly by default. The pass is local and cheap; it never calls a model.
    upkeep_cron: str = "17 * * * *"
    notice: MemoryNoticeConfig = Field(default_factory=MemoryNoticeConfig)


class AgentRuntimeConfig(BaseModel):
    """Specialist delegation policy.

    Scheduled/background jobs are delivery-oriented: the owner wants the digest
    or reminder, not a strict evidence audit that rejects a good answer. An
    explicit operator can still turn verification on for scheduled work.
    """

    verify_scheduled: bool = False
    # A specialist needs more room than the old global 12 for research work
    # (read, search, cross-check, answer). Bounded so a loop still cannot run
    # forever.
    max_tool_rounds: int = Field(default=40, ge=1, le=80)
    # Freshness window for the live agent-activity panel: a transcript with no
    # final report counts as "recent" while its mtime is inside this window,
    # and a still-running agent run is treated as live only if it started
    # inside it. The old fixed 90 seconds made the panel read all zeros during
    # real work; a few minutes matches how often transcripts are rewritten.
    activity_recent_seconds: int = Field(default=300, ge=30, le=86400)


class LearningConfig(BaseModel):
    auto_notes: AutoNoteConfig = Field(default_factory=AutoNoteConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    self_improvement: SelfImprovementConfig = Field(default_factory=SelfImprovementConfig)


class CuratorConfig(BaseModel):
    """Deterministic authored-skill lifecycle (never deletes content)."""

    enabled: bool = True
    interval_hours: int = Field(default=168, ge=1, le=8760)
    min_idle_hours: float = Field(default=2.0, ge=0.0, le=720.0)
    stale_after_days: int = Field(default=14, ge=1, le=3650)
    archive_after_days: int = Field(default=30, ge=1, le=3650)
    # LLM consolidation is opt-in and only ever stages a plan.
    consolidate: bool = False
    max_groups: int = Field(default=3, ge=1, le=20)
    # Empty = the configured default chat model.
    model: str = ""


class SkillReadNoticeConfig(BaseModel):
    """One-line chat notice when a skill is read ("\U0001f4da Reading skill X").

    A skill read is otherwise invisible: the procedure lands in the prompt and
    the operator never learns which one was used. The notice goes to the chat
    that asked for the work, and a repeated read of the same skill is held back
    for ``min_interval_seconds`` so a retry loop cannot flood the chat. On by
    default, like Hermes: a notice with nowhere to go (headless, no asking
    chat, no notify channel) already sends nothing, so the switch only needs
    to exist as an opt-out, not as the reason the feature is invisible.
    """

    enabled: bool = True
    prefix: str = "\U0001f4da Reading skill"
    # Silently (no notification sound) keeps a working turn readable.
    silent: bool = True
    min_interval_seconds: float = Field(default=30.0, ge=0.0, le=3600.0)


class SkillsConfig(BaseModel):
    curator: CuratorConfig = Field(default_factory=CuratorConfig)
    read_notice: SkillReadNoticeConfig = Field(default_factory=SkillReadNoticeConfig)


class WatcherConfig(BaseModel):
    """Judgment-driven proactivity, layered on the existing scheduler.

    Delivery targets use the same tokens as schedules (``home`` or
    ``platform:chat[:thread]``). With no configured home channel the watcher
    stays silent rather than guessing a destination.
    """

    enabled: bool = True
    cadence_seconds: int = Field(default=1800, ge=60)
    waking_start: str = "09:00"
    waking_end: str = "23:00"
    timezone: str = "Asia/Karachi"
    preferences_path: Path = Path("~/.config/leo/watcher-preferences.txt")
    delivery: list[str] = Field(default_factory=lambda: ["home"])
    github_repos: list[str] = Field(default_factory=lambda: ["shoaibyazdani/leo-agent"])
    github_token_env: str = "GITHUB_TOKEN"
    model: str = ""
    max_signals: int = Field(default=50, ge=1, le=200)

    @field_validator("waking_start", "waking_end")
    @classmethod
    def _validate_clock(cls, value: str) -> str:
        try:
            parsed = time.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("waking hours must be HH:MM") from exc
        return parsed.strftime("%H:%M")


class ResourceGuardConfig(BaseModel):
    """Read-only self-monitoring of LEO's own process (CPU, thread growth).

    It warns and emits an event with thread stacks; it never kills a task.
    Thresholds are per-process, so they are deliberately conservative.
    """

    enabled: bool = True
    interval_seconds: float = Field(default=60.0, ge=5.0, le=3600.0)
    cpu_percent: float = Field(default=85.0, ge=10.0, le=100.0)
    consecutive_samples: int = Field(default=3, ge=1, le=60)
    threads: int = Field(default=200, ge=20, le=10000)
    cooldown_seconds: float = Field(default=1800.0, ge=0.0)


class QuietHoursConfig(BaseModel):
    """Operator quiet window, local wall clock; wraps midnight when start>end."""

    start: str = "22:00"
    end: str = "07:00"

    @field_validator("start", "end")
    @classmethod
    def _validate_clock(cls, value: str) -> str:
        try:
            parsed = time.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("quiet hours must be HH:MM") from exc
        return parsed.strftime("%H:%M")


class ProactivityConfig(BaseModel):
    """Opt-in delivery dial for proactive schedule results.

    Absent (or an empty block) keeps today's behavior: every scheduled result
    is delivered and ``proactive_mode`` above remains the only proactivity
    switch, governing model guidance. Setting any field opts in; see
    docs/SCHEDULES.md for the mode ladder and the "worth interrupting" gate.
    """

    mode: Literal["off", "important", "normal", "eager"] | None = None
    quiet_hours: QuietHoursConfig | None = None
    timezone: str | None = None


class ProactiveLookConfig(BaseModel):
    """Judgment-driven proactive look (issue #417). Default off.

    When enabled, LEO periodically reviews its own durable state (pending
    approvals, goal deadlines, stale goals, failed tasks) and messages the
    operator at most once per look, only inside the allowed window and only
    when something clears the worth-it bar. It never performs an outward
    action; replies go through the ordinary approval path.
    """

    enabled: bool = False
    times: list[str] = Field(default_factory=lambda: ["09:30", "13:30", "19:30"])
    timezone: str = "Asia/Karachi"
    window_start: str = "09:00"
    window_end: str = "21:30"
    disabled_topics: list[str] = Field(default_factory=list)
    max_messages_per_day: int = Field(default=2, ge=0, le=10)
    min_gap_hours: float = Field(default=3.0, ge=0.0, le=24.0)
    deadline_within_hours: float = Field(default=48.0, ge=1.0, le=24 * 30)
    stale_goal_days: float = Field(default=7.0, ge=1.0, le=365.0)
    # Operator-owned destination; falls back to home_channels, then the
    # approval-notify target. Never taken from a model or a chat message.
    channel: str = ""
    target: str = ""

    @field_validator("times", "window_start", "window_end")
    @classmethod
    def _validate_clocks(cls, value):
        values = value if isinstance(value, list) else [value]
        out = []
        for item in values:
            try:
                out.append(time.fromisoformat(str(item)).strftime("%H:%M"))
            except ValueError as exc:
                raise ValueError("proactive look times must be HH:MM") from exc
        return out if isinstance(value, list) else out[0]


class LookbackConfig(BaseModel):
    """Conversation look-back (issue #424). Default off.

    When enabled, a conversation quiet for ``idle_minutes`` gets one
    review pass over its recent turns. Silence is the default outcome; a
    concrete carry-forward is prepared silently or, rarely, sent as one
    short message to the same chat inside the allowed window. Dedup and
    the daily message cap are shared with the proactive look.
    """

    enabled: bool = False
    idle_minutes: float = Field(default=45.0, ge=1.0, le=24 * 60)
    timezone: str = "Asia/Karachi"
    window_start: str = "09:00"
    window_end: str = "21:30"
    min_messages: int = Field(default=4, ge=1, le=100)
    max_lookbacks_per_day: int = Field(default=4, ge=0, le=50)

    @field_validator("window_start", "window_end")
    @classmethod
    def _validate_clocks(cls, value):
        try:
            return time.fromisoformat(str(value)).strftime("%H:%M")
        except ValueError as exc:
            raise ValueError("lookback window times must be HH:MM") from exc

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(str(value))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                "lookback timezone must be an IANA timezone name") from exc
        return str(value)


class AutomationConfig(BaseModel):
    tick_seconds: float = 1.0
    recovery_on_startup: bool = True
    max_concurrent_tasks: int = 4
    default_task_timeout_seconds: int = 3600
    # One scheduler per database by default. When another process holds the
    # scheduler lease, ``False`` keeps the brain (gateway, outbox, dashboard)
    # running without scheduling; ``True`` refuses to start at all.
    require_lease: bool = False
    # Conditional scheduling guidance only. ``off`` removes the hint without
    # changing any tool, card or grant; ``create`` is an opt-in for a later
    # evaluation campaign and never bypasses consent.
    proactive_mode: Literal["off", "offer", "create"] = "offer"
    # Scheduled script execution is operator-provisioned and opt-in. When
    # disabled, a script-backed schedule fails closed at execution instead of
    # running arbitrary local code behind the operator's back.
    allow_scripts: bool = False
    # Allowlisted directory. A relative ``script`` resolves here; an absolute
    # path must resolve inside it. ``None`` means no script execution at all.
    scripts_root: Path | None = None
    script_timeout_seconds: int = Field(default=60, ge=1, le=600)
    script_max_output_bytes: int = Field(
        default=200_000, ge=1_000, le=2_000_000
    )
    # URL/script monitors use the same egress-checked HTTP client and share the
    # restricted script runner, both bounded by these caps.
    monitor_timeout_seconds: float = Field(default=20.0, ge=1.0, le=120.0)
    monitor_max_bytes: int = Field(default=200_000, ge=1_000, le=2_000_000)
    # Delivery context. ``home_channels`` entries are ``platform:chat[:thread]``
    # and back the ``home``/``all`` tokens; ``default_room_channel`` names the
    # one room a room-capable adapter may deliver to. Both are operator-owned.
    home_channels: list[str] = Field(default_factory=list)
    default_room_channel: str | None = None
    # Named durable local conversations: ``bot-chat:<profile>`` and
    # ``local:<id>`` resolve only to ids listed here.
    bot_profiles: list[str] = Field(default_factory=list)
    local_conversations: list[str] = Field(default_factory=list)
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    # Opt-in proactivity dial for scheduled delivery. It never changes what a
    # schedule runs, only whether a routine result is worth interrupting for.
    proactivity: ProactivityConfig = Field(default_factory=ProactivityConfig)
    proactive_look: ProactiveLookConfig = Field(default_factory=ProactiveLookConfig)
    # Opt-in conversation look-back (default off): one review pass after
    # a chat goes quiet; silence unless a carry-forward is worth it.
    lookback: LookbackConfig = Field(default_factory=LookbackConfig)


class ComputerConfig(BaseModel):
    """Whether desktop actions may touch the host.

    On by default (the operator is what the tools are for), but an action is
    still live only when the caller also asks for it: a tool call with
    ``dry_run`` records instead of posting, and the operator's safety gate
    still denies or asks approval for risky lines. ``live_actions: false`` in
    the config forces recording only.
    """

    model_config = {"extra": "allow"}

    live_actions: bool = True


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    # How many distinct conversations the outbox may work on at once. One
    # conversation never has more than one turn in flight, whatever this is.
    concurrency: int = Field(
        default=DEFAULT_TURN_CONCURRENCY, ge=1, le=MAX_TURN_CONCURRENCY
    )


class DashboardCompatConfig(BaseModel):
    """Hermes dashboard protocol compatibility (issue #406).

    Experimental and off by default. This is not support for one app: LEO
    speaks the Hermes dashboard protocol (password login -> signed session
    cookie -> single-use WebSocket ticket -> JSON-RPC) so clients built
    against a Hermes dashboard can talk to LEO. Conduit is the first client
    the shapes were tested against. A compat sign-in carries full operator
    authority (chat = tool execution = approvals), so enabling it is an
    explicit operator decision and the password itself is only ever read
    from the environment variable NAMED here, never stored in config.

    Enable in leo.yaml::

        dashboard_compat:
          enabled: true
          username: shoaib

    with ``LEO_DASHBOARD_COMPAT_PASSWORD`` set in the service environment,
    or purely from the environment: ``LEO_DASHBOARD_COMPAT_ENABLED=1``,
    ``LEO_DASHBOARD_COMPAT_USERNAME``, ``LEO_DASHBOARD_COMPAT_PASSWORD``.
    The first draft's ``conduit_bridge`` config key and ``LEO_CONDUIT_*``
    environment names remain accepted as aliases. Expose it only over
    Tailscale (or another private network); never on the public internet.
    """

    enabled: bool = False
    username: str = ""
    # Environment-variable NAMES, validated as identifiers so a credential
    # can never be pasted into the config file by mistake.
    password_env: str = "LEO_DASHBOARD_COMPAT_PASSWORD"
    session_secret_env: str = "LEO_DASHBOARD_COMPAT_SESSION_SECRET"
    session_token_env: str = "LEO_DASHBOARD_COMPAT_SESSION_TOKEN"
    # Device sessions are revocable rows; this bounds how long one sign-in
    # lasts before the app must sign in again.
    session_ttl_seconds: int = Field(default=30 * 86400, ge=3600, le=365 * 86400)

    @field_validator("password_env", "session_secret_env", "session_token_env")
    @classmethod
    def _check_env_names(cls, value: str) -> str:
        return _validate_env_name("dashboard_compat env name", value) or value


class ChannelPolicyConfig(BaseModel):
    """Per-channel inbound admission policy. Fail closed: an external channel
    with an empty allowlist denies everyone rather than falling open."""

    mode: Literal["open", "allowlist", "deny"] = "allowlist"
    allow: list[str] = Field(default_factory=list)  # sender ids; "*" allows anyone


class ChannelsConfig(BaseModel):
    """Single source of truth for who may reach LEO through which surface.

    ``internal`` surfaces are the local user's own interfaces (CLI, API,
    dashboard) and are always allowed. Every external channel resolves through
    exactly one policy — no layered fallbacks.
    """

    internal: list[str] = Field(default_factory=lambda: ["cli", "api", "dashboard", "local"])
    default_mode: Literal["open", "allowlist", "deny"] = "allowlist"
    policies: dict[str, ChannelPolicyConfig] = Field(default_factory=dict)


class StallGuardConfig(BaseModel):
    """Bounded re-prompt when a turn announces work and then stops."""

    enabled: bool = True
    max_nudges: int = Field(default=1, ge=0, le=2)
    max_reply_chars: int = Field(default=400, ge=100, le=2_000)
    tail_chars: int = Field(default=160, ge=40, le=1_000)


class ProgressConfig(BaseModel):
    """Live "what am I doing right now" report for a working turn.

    One message per turn, edited in place. Off by default: it is a chat surface,
    and a deployment that never talks to a human should not open one.
    """

    enabled: bool = False
    min_interval_seconds: float = Field(default=4.0, ge=0.5, le=60.0)
    max_steps: int = Field(default=6, ge=1, le=20)
    # A channel that cannot edit in place (WhatsApp) sends a fresh status
    # message. Keep it infrequent enough to stay useful for a 30-minute task.
    heartbeat_interval_seconds: float = Field(default=60.0, ge=10.0, le=300.0)
    # Retained for config compatibility. The reporter no longer closes a live
    # turn at this interval; see stalled_seconds.
    idle_seconds: float = Field(default=45.0, ge=5.0, le=600.0)
    # The only automatic close: a report with no step and no in-flight call for
    # this long is abandoned, and is labelled "no update", never "done".
    stalled_seconds: float = Field(default=600.0, ge=60.0, le=3_600.0)
    # A report is only worth opening for real work. A turn that answers from
    # memory in one call must stay silent: a "done" footer under every reply
    # reads as noise, not as progress.
    min_steps: int = Field(default=6, ge=1, le=20)
    significant_tools: list[str] = Field(
        default_factory=lambda: [
            "shell", "terminal", "patch", "write_file", "file_move", "file_copy",
            "git_*", "browser_navigate",
        ]
    )
    # A background task is silent by nature: the operator walked away. This is
    # the ceiling on that silence, measured from the last real step. It is a
    # heartbeat, not fake progress: the message refreshes elapsed time and the
    # steps already done, and never invents a percentage.
    task_heartbeat_seconds: float = Field(default=45.0, ge=30.0, le=60.0)
    # How many finished steps a task report keeps on screen. A task can run for
    # hours; the tail is what the reader wants, not the whole history.
    task_max_steps: int = Field(default=6, ge=1, le=20)


class SpeechConfig(BaseModel):
    """Text-to-speech for spoken replies and the ``text_to_speech`` tool.

    The outbound half of the voice pipeline, off by default so no deployment
    starts audio processes or writes audio files unasked. ``provider`` selects
    the stock macOS ``say`` command, an operator-supplied CLI, or the
    deterministic fake used by tests. ``command`` is argv, never a shell
    string: ``{output}`` is replaced with a temporary output path and the text
    arrives on stdin, so spoken text never appears in the process list.
    """

    enabled: bool = False
    provider: Literal["macos_say", "command", "fake"] = "macos_say"
    # A voice name understood by the selected provider (e.g. a macOS say voice).
    voice: str = ""
    max_chars: int = Field(default=2_000, ge=1, le=20_000)
    # Argv for the ``command`` provider, e.g.
    # ["piper", "--model", "/path/voice.onnx", "--output_file", "{output}"].
    command: list[str] = Field(default_factory=list)
    output_suffix: str = ".wav"
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)

    @field_validator("output_suffix")
    @classmethod
    def _check_output_suffix(cls, value: str) -> str:
        value = str(value or "").strip()
        if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", value):
            raise ValueError("output_suffix must look like '.wav'")
        return value


class StreamingConfig(BaseModel):
    """Live assistant text on a chat channel that can edit one message.

    The working card and the answer share one message: the operator sees the
    model write, the tool rows accumulate, and the finished answer replaces the
    streamed tail. Off by default until a deployment has smoke-tested it; a
    channel without ``edit_message_text`` never streams, because every flush
    would open a new message.
    """

    enabled: bool = False
    # Telegram is the only adapter that can edit a message in place today.
    channels: list[str] = Field(default_factory=lambda: ["telegram"])
    # A one-line answer must stay a normal message: opening a working card for
    # "Yes, done" is noise, not visibility.
    min_chars: int = Field(default=80, ge=20, le=2_000)
    # Telegram accepts roughly one edit per second per chat. A faster cadence
    # turns into 429s and dropped updates.
    interval_seconds: float = Field(default=1.2, ge=0.5, le=10.0)
    # The live card must stay under Telegram's 4096-char message cap. The full
    # answer above this size is delivered as normal split messages instead.
    max_live_chars: int = Field(default=3_800, ge=500, le=4_000)


class WebSearchConfig(BaseModel):
    """Privacy controls for the public web-search tool.

    Searches must not carry operator data. Emails and phone numbers are always
    refused by the tool; this list adds the operator's own names, employers,
    addresses and other distinctive private terms. Matching results are dropped
    before the model can repeat them.
    """

    private_terms: list[str] = Field(default_factory=list)


class PluginsConfig(BaseModel):
    """Declarative plugin manifests: configuration only, never executed code.

    A manifest may reference existing tools, registrar modules and channel
    adapters, and declare MCP servers for the future. Nothing in a plugin is
    imported or run; see ``leo/plugins/manifest.py`` for the boundary.
    """

    enabled: bool = True
    # Directories scanned for ``plugin.yaml`` files, in order. A path under the
    # operator's home keeps third-party plugins out of the checkout.
    paths: list[Path] = Field(default_factory=list)


class MCPServerConfig(BaseModel):
    """One configured MCP server.

    ``env`` holds variable NAMES and ``headers`` maps a header name to the env
    var that carries its value (``{Authorization: MCP_TOKEN}``): secrets stay in
    the private env file and are read at request time. A mapping — not a list of
    names — because an env var cannot be called ``X-API-Key`` and a header needs
    a name distinct from the variable that holds it.

    Two transports: ``stdio`` (a child process; ``command``/``args``) and
    ``http`` (streamable HTTP; ``url``). A plain-http URL is only allowed for
    loopback hosts, and redirects are never followed — a redirect is the
    classic SSRF escape from a URL allowlist.
    """

    transport: Literal["stdio", "http"] = "stdio"
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: list[str] = Field(default_factory=list)
    enabled: bool = True
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=3600.0)
    allowed_tools: list[str] = Field(default_factory=list)
    denied_tools: list[str] = Field(default_factory=list)
    risk: Literal["low", "medium", "high"] = "medium"


class MCPServeConfig(BaseModel):
    """The `leo tools serve` MCP endpoint. Off by default: anything that can
    spawn the binary with this flag on gets tool access, so the operator must
    turn it on deliberately."""

    enabled: bool = False
    max_risk: Literal["low", "medium", "high"] = "medium"


class MCPConfig(BaseModel):
    servers: dict[str, MCPServerConfig] = Field(default_factory=dict)
    serve: MCPServeConfig = Field(default_factory=MCPServeConfig)


class UpdatesConfig(BaseModel):
    """Release channel and update-check cadence.

    ``channel`` is resolved by ``leo.update.channels``: ``stable`` tracks
    ``origin/main``, ``dev`` the checked-out branch, ``extended`` the newest
    stable release tag, and anything else an explicit git ref that must
    resolve. No value here can invent a ref; an unknown one fails closed at
    resolution time.

    The WebUI and desktop check while open. Set auto_check to false to
    disable background fetches. Manual checks remain available.
    """

    # Env overrides assign after construction, so assignment has to re-run the
    # same validation or a bad LEO_UPDATES_* value would bypass these bounds.
    model_config = {"validate_assignment": True}

    channel: str = "stable"
    auto_check: bool = True
    check_interval_hours: int = Field(default=24, ge=1, le=168)

    @field_validator("channel")
    @classmethod
    def _check_channel(cls, value: str) -> str:
        value = str(value).strip()
        if not value:
            raise ValueError("channel must name a release channel or git ref")
        # Mirror git's own ref rules early: these characters can never appear
        # in a ref, so a value containing one is a typo, not a future channel.
        if value.startswith("-") or any(
            ch.isspace() or ch in "~^:?*[\\" for ch in value
        ):
            raise ValueError(f"channel is not a valid channel or git ref: {value!r}")
        return value


class GoalsConfig(BaseModel):
    """Bounds for the standing-goal judge loop.

    Enabled by default with tight caps: a goal is only useful if the loop
    actually continues, but an unbounded judge would burn model budget. Every
    value is a ceiling, never a target; exhausting one pauses the goal and
    emits ``goal.exhausted`` instead of silently stopping.
    """

    enabled: bool = True
    # Extra model turns one goal may trigger after its creating turn.
    max_continuations: int = Field(default=3, ge=1, le=20)
    # Total tokens (turn + judge usage) one goal may spend across its life.
    token_budget: int = Field(default=40_000, ge=1_000, le=1_000_000)
    # Optional provider/model pin for the judge; empty routes like a chat turn.
    judge_model: str | None = None
    judge_timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    # A "done" verdict below this confidence is treated as not done.
    min_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    # How much transcript the judge may read; bounded so a long chat cannot
    # blow the judge's context or cost.
    transcript_chars: int = Field(default=6_000, ge=500, le=50_000)


class IdeasConfig(BaseModel):
    """Bounds for the proactive Ideas inbox.

    Generation is opt-in only in the sense that nothing runs on its own: a
    pass needs an operator or scheduled trigger. ``max_open`` is the hard
    ceiling on actionable ideas, so the inbox can never become an infinite
    feed; accepting, dismissing or snoozing frees capacity.
    """

    enabled: bool = True
    max_open: int = Field(default=20, ge=1, le=200)


class DisplayConfig(BaseModel):
    """Terminal presentation settings (``display`` in ``leo.yaml``).

    Only the terminal surface reads this. Defaults are chosen so ``leo chat``
    looks complete with no configuration at all; every field is a preference,
    never an authority — none of it can widen permissions or unset a gate.
    """

    #: Palette name from ``leo/tui/theme.py`` (leo, mono, contrast).
    skin: str = "leo"
    #: Seed-derived palette (Tier 2, T4). Setting either hex derives every
    #: token from the seed instead of using ``skin``; empty keeps the named
    #: skin. ``seed_mode`` pins light/dark, ``auto`` reads the background.
    seed_primary: str = Field(default="", pattern=r"^$|^#[0-9a-fA-F]{6}$")
    seed_background: str = Field(default="", pattern=r"^$|^#[0-9a-fA-F]{6}$")
    seed_mode: Literal["auto", "dark", "light"] = "auto"
    #: UI language for both terminal surfaces. Unknown codes fall back to en.
    language: str = "en"
    #: Show ``HH:MM`` in the answer-box header and timed thinking summaries.
    timestamps: bool = True
    #: off | top | bottom — where the persistent status bar is painted.
    tui_statusbar: Literal["off", "top", "bottom"] = "top"
    #: Input history file; empty means ``$XDG_CONFIG_HOME/leo/history``.
    history_file: str = ""
    history_limit: int = Field(default=500, ge=10, le=10_000)
    #: Pastes longer than this many lines collapse to a chip.
    paste_collapse_lines: int = Field(default=10, ge=2, le=500)
    #: Rotating composer hints when the input is empty.
    placeholders: bool = True
    #: Render assistant answers as Markdown (code, lists, tables).
    markdown: bool = True
    #: Live rows kept above the composer before the oldest are committed to
    #: scrollback (thinking, tool rows, the streaming answer).
    live_rows: int = Field(default=8, ge=1, le=40)
    #: Push-to-talk recorder (R35). Empty disables it: LEO never invents an
    #: audio device. The command must write a wav/flac/ogg file to the path
    #: appended as its last argument. Example: ``rec -q -t wav``.
    voice_record_command: str = ""
    voice_record_seconds: int = Field(default=30, ge=1, le=300)


class Settings(BaseModel):
    app_name: str = "LEO"
    environment: str = "local"
    paths: PathConfig = Field(default_factory=PathConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    models: ModelConfig = Field(default_factory=ModelConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    compaction: CompactionConfig = Field(default_factory=CompactionConfig)
    context: ContextConfig = Field(default_factory=ContextConfig)
    stall_guard: StallGuardConfig = Field(default_factory=StallGuardConfig)
    progress: ProgressConfig = Field(default_factory=ProgressConfig)
    speech: SpeechConfig = Field(default_factory=SpeechConfig)
    streaming: StreamingConfig = Field(default_factory=StreamingConfig)
    web_search: WebSearchConfig = Field(default_factory=WebSearchConfig)
    goals: GoalsConfig = Field(default_factory=GoalsConfig)
    ideas: IdeasConfig = Field(default_factory=IdeasConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    replay_pruning: ReplayPruningConfig = Field(default_factory=ReplayPruningConfig)
    agents: AgentRuntimeConfig = Field(default_factory=AgentRuntimeConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    artifacts: ArtifactsConfig = Field(default_factory=ArtifactsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    automation: AutomationConfig = Field(default_factory=AutomationConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    dashboard_compat: DashboardCompatConfig = Field(
        default_factory=DashboardCompatConfig,
        # First-draft name, kept as a config alias.
        validation_alias=AliasChoices("dashboard_compat", "conduit_bridge"),
    )
    computer: ComputerConfig = Field(default_factory=ComputerConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    # MCP integration: outbound client servers (mcp.servers, tools join the
    # normal registry with an mcp_ prefix) and the opt-in stdio endpoint
    # exposing LEO's own tools (mcp.serve).
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    updates: UpdatesConfig = Field(default_factory=UpdatesConfig)
    resource_guard: ResourceGuardConfig = Field(default_factory=ResourceGuardConfig)
    # Tool-executing rounds one chat turn may use before it must answer. Bounded
    # so a runaway loop cannot burn a budget, but large enough for the normal
    # read -> edit -> test -> retry cycle to finish inside one turn.
    max_chat_tool_rounds: int = Field(default=250, ge=1, le=2000)

    @property
    def root(self) -> Path:
        return Path.cwd()

    def resolve(self, p: Path) -> Path:
        p = Path(p).expanduser()
        return p if p.is_absolute() else self.root / p

    @property
    def db_path(self) -> Path:
        return self.resolve(self.paths.data) / "leo.db"

    def model_status(self) -> dict[str, Any]:
        """Explicit, deterministic live / simulated / blocked config status."""
        enabled = {
            name: cfg for name, cfg in self.models.providers.items() if cfg.enabled
        }
        live = sorted(name for name, cfg in enabled.items() if cfg.kind != "mock")
        mocks = sorted(name for name, cfg in enabled.items() if cfg.kind == "mock")
        # "blocked" is distinct from "simulated": with no provider at all there
        # is no mock output to serve, and callers must not claim either live or
        # simulated operation.
        simulated = bool(mocks) and not live
        blocked = not live and not mocks
        if blocked:
            status = "blocked"
            reason = (
                "no enabled model provider is configured; configure a live provider "
                "or set models.allow_mock_fallback=true (LEO_ALLOW_MOCK_FALLBACK=true) "
                "for deterministic offline mock output"
            )
        elif simulated:
            status = "simulated"
            reason = "only explicitly configured mock providers are enabled; output is simulated"
        else:
            status = "live"
            reason = None
        return {
            "simulated": simulated,
            "status": status,
            "reason": reason,
            "default": self.models.default,
            "fallback": self.models.fallback,
            "live_providers": live,
            "mock_providers": mocks,
            "allow_mock_fallback": self.models.allow_mock_fallback,
        }

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Settings":
        """Load YAML config with environment overrides.

        Provider endpoint/model are sourced from the user's actual environment when
        present. LEO never invents endpoints, credentials or model identifiers.
        """
        raw: dict[str, Any] = {}
        cfg_path = Path(path) if path else Path(os.getenv("LEO_CONFIG", "leo.yaml"))
        if cfg_path.exists():
            try:
                loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            except yaml.YAMLError as exc:
                raise ValueError(f"Invalid YAML in config {cfg_path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise ValueError(f"Config root must be a mapping: {cfg_path}")
            raw = loaded
        settings = cls.model_validate(raw)
        requested_default = settings.models.default

        # Explicit opt-in for automatic mock injection. Strict parsing: a typo
        # must never silently enable (or disable) mock fallback.
        mock_override = _mock_fallback_env_override()
        if mock_override is not None:
            settings.models.allow_mock_fallback = mock_override

        # Environment-sourced provider configuration (values, not secret values).
        # The shim exists for env-only deployments of LEO's own OpenCode Go
        # gateway. It activates only when ANTHROPIC_BASE_URL names that exact
        # inference endpoint: the IDE's Anthropic surface and any other shared
        # shell value are ignored, and a token alone never invents an endpoint.
        base_url = os.getenv("ANTHROPIC_BASE_URL")
        model = os.getenv("ANTHROPIC_MODEL")
        token_env = "ANTHROPIC_AUTH_TOKEN" if os.getenv("ANTHROPIC_AUTH_TOKEN") else None
        if (
            "opencode-go" not in settings.models.providers
            and _is_opencode_inference_gateway(base_url)
        ):
            settings.models.providers["opencode-go"] = ModelProviderConfig(
                base_url=base_url,
                api_key_env=token_env,
                model=model or "deepseek-v4.1-flash",
                # Anthropic-compatible gateways accept image content blocks;
                # `vision` lets image-bearing turns route here instead of
                # failing with "no provider satisfies the request".
                capabilities=["text", "streaming", "tools", "structured", "usage", "vision"],
                # Mirrors the shipped leo.yaml: this gateway requires a stable
                # session id and rejects generic library user agents.
                extra_header_env={"x-opencode-session": "LEO_OPENCODE_SESSION"},
                extra_headers={"User-Agent": "leo-agent-os/0.1.0"},
            )
        # Automatic mock injection is opt-in only. An explicit ``kind: mock``
        # provider needs no flag; without either, a missing or broken live
        # provider stays blocked instead of silently answering with mock.
        if settings.models.allow_mock_fallback:
            settings.models.providers.setdefault(
                "mock",
                ModelProviderConfig(
                    kind="mock",
                    model="mock-1",
                    capabilities=["text", "streaming", "tools", "structured", "usage", "vision"],
                ),
            )

        def _usable(name: str | None) -> bool:
            provider = settings.models.providers.get(name or "")
            return provider is not None and provider.enabled

        enabled = [name for name, p in settings.models.providers.items() if p.enabled]
        # Repair dead default/fallback only to providers that exist in the
        # configuration; never synthesize a mock and never point at a dead name.
        # When no provider is usable, leave the values as declared: the router
        # reports a blocked model state and fails closed when called.
        if not _usable(settings.models.default):
            live = [name for name in enabled if settings.models.providers[name].kind != "mock"]
            if "opencode-go" in live:
                settings.models.default = "opencode-go"
            elif live:
                settings.models.default = live[0]
            elif enabled:
                settings.models.default = enabled[0]
        if not _usable(settings.models.fallback):
            alternatives = [name for name in enabled if name != settings.models.default]
            # Prefer a live provider; a mock is only usable here when the
            # operator explicitly configured (or opted into) one.
            alternatives.sort(key=lambda name: settings.models.providers[name].kind == "mock")
            settings.models.fallback = alternatives[0] if alternatives else None
        if os.getenv("LEO_ENVIRONMENT"):
            settings.environment = os.environ["LEO_ENVIRONMENT"]
        for group, fields in {
            "paths": ["data", "logs", "workspaces", "exports", "outbound_media"],
            "security": [
                "workspace_only", "allow_medium_risk", "high_risk_requires_approval",
                "wait_for_approval", "approval_poll_seconds",
                "approval_mode", "workspace_trust_days", "conversation_grant_seconds",
                "reviewer_enabled", "reviewer_timeout_seconds",
                "max_tool_calls_per_task", "max_tool_calls_ceiling",
            ],
            "automation": [
                "max_concurrent_tasks", "default_task_timeout_seconds",
                "allow_scripts", "scripts_root", "script_timeout_seconds",
                "script_max_output_bytes", "monitor_timeout_seconds",
                "monitor_max_bytes", "default_room_channel",
            ],
            "compaction": [
                "enabled", "threshold", "keep_recent_tokens",
                "summary_input_chars", "corrective_attempts",
                "identifier_policy", "memory_flush", "on_timeout",
                "protect_objective", "objective_chars",
            ],
            "context": [
                "max_message_chars", "tool_output_chars", "max_memories", "compact",
                "recall_enabled", "min_memory_score", "protect_head_messages",
                "protect_head_tokens", "protect_tail_messages", "protect_tail_tokens",
            ],
            "stall_guard": ["enabled", "max_nudges", "max_reply_chars", "tail_chars"],
            "updates": ["channel", "auto_check", "check_interval_hours"],
            "speech": [
                "enabled", "provider", "voice", "max_chars", "timeout_seconds",
            ],
            "models": [
                "escalation_limit", "failover_on_transient",
                "rate_limit_cooldown_seconds", "rate_limit_cooldown_max_seconds",
                "transient_cooldown_seconds",
            ],
            # LEO_DASHBOARD_COMPAT_ENABLED / _USERNAME / _SESSION_TTL_SECONDS.
            # The password itself is read by the adapter from the variable
            # named by password_env (default LEO_DASHBOARD_COMPAT_PASSWORD).
            "dashboard_compat": [
                "enabled", "username", "session_ttl_seconds",
            ],
        }.items():
            target = getattr(settings, group)
            for field in fields:
                env_name = f"LEO_{group.upper()}_{field.upper()}"
                if env_name in os.environ:
                    value: Any = os.environ[env_name]
                    current = getattr(target, field)
                    if isinstance(current, bool):
                        value = _parse_env_bool(env_name, value)
                    elif isinstance(current, int):
                        try:
                            value = int(value)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(f"{env_name} must be an integer; got {value!r}") from exc
                    elif isinstance(current, float):
                        try:
                            value = float(value)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(f"{env_name} must be a number; got {value!r}") from exc
                    elif isinstance(current, Path):
                        value = Path(value)
                    elif field == "scripts_root":
                        # Default is None, so the runtime type cannot be used to
                        # decide; an env-provided root is always a path.
                        value = Path(value)
                    if field == "approval_mode":
                        value = str(value).strip().lower()
                        if value not in {"smart", "manual", "off"}:
                            raise ValueError(
                                f"{env_name} must be smart, manual or off; got {value!r}"
                            )
                    if group == "speech" and field == "provider":
                        value = str(value).strip().lower()
                        if value not in {"macos_say", "command", "fake"}:
                            raise ValueError(
                                f"{env_name} must be macos_say, command or fake; "
                                f"got {value!r}"
                            )
                    setattr(target, field, value)
        # Watcher overrides are nested, so they need their own strict parsing.
        for field, current in {
            "enabled": settings.automation.watcher.enabled,
            "cadence_seconds": settings.automation.watcher.cadence_seconds,
            "waking_start": settings.automation.watcher.waking_start,
            "waking_end": settings.automation.watcher.waking_end,
            "timezone": settings.automation.watcher.timezone,
            "preferences_path": settings.automation.watcher.preferences_path,
            "model": settings.automation.watcher.model,
        }.items():
            env_name = f"LEO_WATCHER_{field.upper()}"
            if env_name not in os.environ:
                continue
            value: Any = os.environ[env_name]
            if isinstance(current, bool):
                value = _parse_env_bool(env_name, value)
            elif isinstance(current, int):
                try:
                    value = int(value)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{env_name} must be an integer; got {value!r}") from exc
            elif isinstance(current, Path):
                value = Path(value)
            if field in ("waking_start", "waking_end"):
                try:
                    value = time.fromisoformat(str(value)).strftime("%H:%M")
                except ValueError as exc:
                    raise ValueError(f"{env_name} must be HH:MM; got {value!r}") from exc
            setattr(settings.automation.watcher, field, value)
        from leo.chatgpt import slots

        for name, slot in slots(settings.paths.data, requested_default).items():
            settings.models.providers.setdefault(name, slot)
        if requested_default in settings.models.providers:
            if settings.models.providers[requested_default].kind in {"chatgpt", "chatgpt-device"}:
                settings.models.default = requested_default
        return settings

    def ensure_dirs(self) -> None:
        for p in (
            self.paths.data, self.paths.logs, self.paths.workspaces,
            self.paths.exports, self.paths.outbound_media,
        ):
            self.resolve(p).mkdir(parents=True, exist_ok=True)
