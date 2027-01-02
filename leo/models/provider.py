"""Provider-independent model adapters for Anthropic-compatible and OpenAI-compatible APIs.

Endpoints, model identifiers, credentials (by environment-variable *name*) and
pricing come exclusively from :class:`leo.config.ModelProviderConfig`. No model
ID or endpoint is invented here, and credential values are never logged,
returned in responses, or stored in error messages.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Callable, Iterable, Mapping

import httpx

from ..config import ModelProviderConfig
from ..contracts import ModelRequest, ModelResponse, StreamChunk, Usage, new_id
from ..logging import get_logger
from .endpoints import provider_endpoint
from .reasoning import (
    ANTHROPIC_EFFORT_WIRE,
    ANTHROPIC_WIRE_EFFORTS,
    OPENAI_WIRE_EFFORTS,
    applied_note,
    clamp_effort,
    is_reasoning_rejection,
    parse_effort,
    thinking_budget,
    uses_adaptive_effort,
)

log = get_logger("models.provider")

#: Character-based token approximation. This is an ESTIMATE, not a tokenizer:
#: it is used only when a provider does not report token counts.
CHARS_PER_TOKEN = 4
ANTHROPIC_VERSION = "2023-06-01"
RETRYABLE_STATUSES = frozenset({408, 409, 425, 429})
MAX_RETRY_AFTER_SECONDS = 600.0

# Provider fields that carry chain-of-thought / thinking text. Naming varies
# across OpenAI-compatible gateways; all of them are untrusted *data*.
REASONING_KEYS = ("reasoning_content", "reasoning", "thinking")
THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking", "reasoning"})


def reasoning_text(value: Any) -> list[str]:
    """Collect provider-supplied thinking strings from a field or content parts.

    Accepts plain strings, structured ``[{"type": "thinking", ...}]`` parts and
    nested mappings. Opaque payloads (Anthropic ``signature_delta`` signatures
    and ``redacted_thinking.data``) are deliberately ignored: they are not
    human-readable reasoning and must never be rendered as such.
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, Mapping):
        keys = (
            ("thinking", "reasoning", "reasoning_content", "text", "content")
            if value.get("type") in THINKING_BLOCK_TYPES
            else REASONING_KEYS
        )
        pieces: list[str] = []
        for key in keys:
            if key in value:
                pieces.extend(reasoning_text(value[key]))
        return pieces
    if isinstance(value, (list, tuple)):
        pieces = []
        for item in value:
            pieces.extend(reasoning_text(item))
        return pieces
    return []


def _openai_reasoning_parts(source: Mapping[str, Any]) -> list[str]:
    """Extract reasoning from one OpenAI-compatible delta/message mapping."""
    pieces: list[str] = []
    for key in REASONING_KEYS:
        if key in source:
            pieces.extend(reasoning_text(source[key]))
    if pieces:
        return pieces
    # Some gateways put structured thinking parts inside `content` instead of
    # a dedicated field. A plain-string `content` is answer text, never
    # reasoning, so only list-shaped content is inspected here.
    content = source.get("content")
    if isinstance(content, (list, tuple)):
        return reasoning_text(content)
    return []


SUMMARY_MARKERS: tuple[str, ...] = ("summary", "summary_text", "reasoning.summary")


def _is_summary_marker(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return any(marker in text for marker in SUMMARY_MARKERS)


def _openai_summary_parts(source: Mapping[str, Any]) -> list[str]:
    """Extract only text a gateway explicitly marks as a reasoning SUMMARY.

    ``reasoning``/``reasoning_content``/``thinking`` carry raw chain-of-thought
    on many gateways, so they are deliberately not read here. A summary is
    exposed only through an explicit summary field or a summary-typed part.
    """
    pieces: list[str] = []

    explicit = source.get("reasoning_summary")
    if explicit is not None:
        pieces.extend(reasoning_text(explicit))

    reasoning = source.get("reasoning")
    if isinstance(reasoning, Mapping):
        if "summary" in reasoning:
            pieces.extend(reasoning_text(reasoning["summary"]))
        for key in ("reasoning_summary", "summary_text"):
            if key in reasoning:
                pieces.extend(reasoning_text(reasoning[key]))
    elif isinstance(reasoning, (list, tuple)):
        for item in reasoning:
            if not isinstance(item, Mapping):
                continue
            if _is_summary_marker(item.get("type")) or _is_summary_marker(item.get("kind")):
                pieces.extend(reasoning_text(item.get("text") or item.get("summary")))

    details = source.get("reasoning_details")
    if isinstance(details, (list, tuple)):
        for item in details:
            if not isinstance(item, Mapping):
                continue
            if _is_summary_marker(item.get("type")) or _is_summary_marker(item.get("kind")):
                pieces.extend(reasoning_text(item.get("text") or item.get("summary")))

    content = source.get("content")
    if isinstance(content, (list, tuple)):
        for item in content:
            if isinstance(item, Mapping) and _is_summary_marker(item.get("type")):
                pieces.extend(reasoning_text(item.get("text")))
    return pieces


def _separate_glued_summary(previous: str, delta: str) -> str:
    """Insert a paragraph break when two summary parts would glue together.

    Summary models stream one delta per completed summary part, each opening with
    a bold heading. Plain concatenation produces ``**One****Two**`` on the chat
    wire, which renders as one malformed paragraph.
    """
    if (
        previous
        and delta
        and not previous[-1].isspace()
        and delta.startswith("**")
        and "**" in delta[2:]
    ):
        return "\n\n" + delta
    return delta


def _openai_text(value: Any) -> str:
    """Normalize OpenAI-compatible content to answer text only.

    Plain strings (the common case) are returned unchanged. Structured content
    parts contribute only their ``text`` parts; thinking parts are handled by
    :func:`_openai_reasoning_parts` and never become answer text.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "".join(
            str(part.get("text") or "")
            for part in value
            if isinstance(part, Mapping) and part.get("type") == "text"
        )
    return str(value) if value else ""


def _anthropic_reasoning_parts(event: Mapping[str, Any]) -> list[str]:
    """Extract thinking text from one Anthropic-compatible stream event."""
    kind = event.get("type")
    if kind == "content_block_start":
        block = event.get("content_block")
        if isinstance(block, Mapping) and block.get("type") == "thinking":
            return reasoning_text(block)
        return []
    if kind == "content_block_delta":
        delta = event.get("delta")
        if isinstance(delta, Mapping) and delta.get("type") == "thinking_delta":
            return reasoning_text(delta.get("thinking"))
    return []


class ModelError(RuntimeError):
    """Base class for all model-provider failures.

    ``code`` is a stable, provider-independent machine-readable reason. It is
    safe to surface to API clients; the human-readable text is redacted by the
    provider and again by the composition root.

    ``kind`` is the retry taxonomy shared by provider, router and turn loop
    (see :func:`classify_model_error`): it decides same-provider retry,
    failover and provider benching. ``partial_state`` records how much of a
    streamed model call had been emitted when it failed — ``none``,
    ``reasoning_tool`` (discardable) or ``final_text`` (never replayed) —
    with ``partial_text`` carrying the delivered final text for continuation.
    """

    code = "model_error"
    kind = "unknown"
    retryable = False

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        kind: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        if code:
            self.code = code
        if kind:
            self.kind = kind
        if retryable is not None:
            self.retryable = retryable
        self.partial_state: str = "none"
        self.partial_text: str = ""
        # Recovery bookkeeping, filled in by the router/turn loop so the
        # terminal message can name attempts and providers truthfully.
        self.attempts: int = 0
        self.providers_tried: list[str] = []
        self.recovery_exhausted: bool = False


class ModelEmptyOutputError(ModelError):
    """A provider ended on the token limit without emitting any usable output."""

    code = "model_empty_output"
    kind = "empty_output"

    def __init__(self, provider: str = "model", finish_reason: str | None = None) -> None:
        reason = f" (finish_reason={finish_reason})" if finish_reason else ""
        super().__init__(
            f"{provider}: reached the output token limit with no answer or tool call{reason}"
        )


class ModelValidationError(ModelError):
    """A provider response failed local validation."""

    kind = "validation"


class ModelUnsupportedError(ModelValidationError):
    """The request needs a capability the configured provider does not advertise."""

    kind = "unsupported"


class ModelHTTPError(ModelError):
    """An HTTP error from a configured provider endpoint."""

    def __init__(
        self,
        status_code: int,
        message: str,
        retryable: bool = False,
        *,
        retry_after: float | None = None,
        throttle_scope: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        # Seconds the provider asked us to wait, when it said so. Never a secret.
        self.retry_after = retry_after
        # "key" (this credential/window is throttled) or "upstream" (the
        # provider behind a healthy key is throttled). Internal only.
        self.throttle_scope = throttle_scope
        # The provider's own words, kept so the caller can show them instead of
        # a canned sentence. It is the response body text.
        self.detail = message
        if status_code == 429:
            self.code = "model_rate_limited"
        elif status_code in {408, 409, 425}:
            self.code = "model_transient"
        elif status_code >= 500:
            self.code = "model_upstream_error"
        elif status_code in {401, 403}:
            self.code = "model_unauthorized"
        elif status_code == 402:
            self.code = "model_payment_required"
        elif status_code == 404:
            self.code = "model_not_found"
        elif status_code == 413:
            self.code = "model_context_too_large"
        elif status_code == 400:
            self.code = "model_bad_request"
        self.kind = _http_error_kind(status_code, message, retry_after)


def _http_error_kind(
    status_code: int, message: str = "", retry_after: float | None = None
) -> str:
    """Retry-taxonomy kind for an HTTP status (see classify_model_error)."""
    if status_code == 429:
        # A quota/billing 429 with no wait hint will not clear by retrying the
        # same key; a different key/model may still work, so it fails over.
        text = str(message or "").lower()
        if retry_after is None and any(
            marker in text
            for marker in ("quota", "billing", "insufficient", "credit", "balance")
        ):
            return "auth_quota"
        return "rate_limit"
    if status_code in {408, 409, 425}:
        return "request_timeout_conflict"
    if status_code >= 500:
        return "server"
    if status_code in {401, 402, 403}:
        return "auth_quota"
    if status_code in {400, 404, 413, 422}:
        return "bad_request"
    return "unknown"


class ModelTimeoutError(ModelError):
    """A request timed out."""

    kind = "timeout"
    retryable = True


class ModelTransportError(ModelError):
    """The connection dropped or never landed (httpx transport failure).

    This type exists because wrapping httpx errors into a plain
    :class:`ModelError` discarded retryability: ``ReadError`` /
    ``RemoteProtocolError`` / ``ConnectError`` were never retried, even
    before any output (issue #408, Gap 1). ``kind`` is ``transport_drop``
    for connection failures and ``stream_parse`` for malformed stream data.
    """

    code = "model_transport_error"
    kind = "transport_drop"
    retryable = True

    def __init__(self, message: str = "", *, kind: str = "transport_drop") -> None:
        super().__init__(message, kind=kind, retryable=True)


#: Kinds that may retry on the same provider (bounded by max_retries/budget).
RETRYABLE_KINDS: frozenset[str] = frozenset(
    {"transport_drop", "timeout", "rate_limit", "server",
     "request_timeout_conflict", "stream_parse"}
)
#: Kinds where trying a different provider/model can plausibly succeed.
#: bad_request fails everywhere with the same request; cancelled is the
#: user's own stop and must never be retried or failed over.
FAILOVER_KINDS: frozenset[str] = RETRYABLE_KINDS | {
    "auth_quota", "empty_output", "validation", "unsupported", "unknown",
}


def classify_model_error(exc: BaseException) -> str:
    """One classifier for provider, router and turn loop (issue #408).

    Returns one of: transport_drop, timeout, rate_limit, server,
    request_timeout_conflict, auth_quota, bad_request, empty_output,
    stream_parse, validation, unsupported, cancelled, unknown.
    """
    import asyncio as _asyncio

    if isinstance(exc, (_asyncio.CancelledError, KeyboardInterrupt)):
        return "cancelled"
    kind = getattr(exc, "kind", None)
    if isinstance(exc, ModelError) and kind and kind != "unknown":
        return str(kind)
    if isinstance(exc, ModelHTTPError):
        return _http_error_kind(
            exc.status_code, str(exc), getattr(exc, "retry_after", None)
        )
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.DecodingError):
        return "stream_parse"
    if isinstance(exc, httpx.TransportError):
        return "transport_drop"
    if isinstance(exc, ModelError):
        code = str(getattr(exc, "code", "") or "")
        if code in {"model_rate_limited"}:
            return "rate_limit"
        if "plan limit" in str(exc).lower() or "usage unavailable" in str(exc).lower():
            return "auth_quota"
        return str(kind or "unknown")
    return "unknown"


def is_retryable_model_error(exc: BaseException) -> bool:
    """True when re-issuing the same model call may succeed.

    An explicit ``retryable=False`` on an HTTP error (e.g. x-should-retry:
    false) wins over the kind table.
    """
    if isinstance(exc, ModelHTTPError):
        return bool(exc.retryable)
    if classify_model_error(exc) not in RETRYABLE_KINDS:
        return False
    return bool(getattr(exc, "retryable", True))


def is_failoverable_model_error(exc: BaseException) -> bool:
    """True when a different provider/model may succeed where this one failed."""
    return classify_model_error(exc) in FAILOVER_KINDS


def stream_error_kind(detail: Any, message: str = "") -> str:
    """Taxonomy kind for an in-stream (SSE) error event.

    Providers deliver real failures as stream events — Anthropic
    ``overloaded_error`` / ``authentication_error``, OpenAI
    ``rate_limit_exceeded`` / ``insufficient_quota``, Responses
    ``response.failed`` codes. Classifying every one as ``stream_parse``
    retried and failed over bad-request/auth errors against the #408
    invariants. Only an error with no recognisable type/code is treated
    as malformed stream data.
    """
    fields: list[str] = []
    if isinstance(detail, Mapping):
        for key in ("type", "code", "status", "error_type"):
            value = detail.get(key)
            if value is not None:
                fields.append(str(value))
    elif detail is not None:
        fields.append(str(detail))
    # Type/code fields are authoritative when present; free-text message
    # is only a fallback (a garbled-frame message mentioning "upstream"
    # must not become a server error).
    text = " ".join(fields).lower() if fields else (message or "").lower()
    if any(m in text for m in (
        "insufficient_quota", "billing", "quota", "credit", "balance",
        "authentication", "permission", "invalid_api_key", "unauthorized",
        "auth_error",
    )):
        return "auth_quota"
    if any(m in text for m in (
        "rate_limit", "too_many_requests", "throttl", "429",
    )):
        return "rate_limit"
    if any(m in text for m in (
        "invalid_request", "invalid_prompt", "not_found", "context_length",
        "content_filter", "bad_request", "400", "404", "413", "422",
    )):
        return "bad_request"
    if any(m in text for m in ("timeout", "timed_out", "408", "409", "425")):
        return "request_timeout_conflict"
    if any(m in text for m in (
        "overloaded", "api_error", "server_error", "internal",
        "service_unavailable", "upstream", "500", "502", "503", "529",
    )):
        return "server"
    return "stream_parse"


_RETRY_REASON_LABELS: dict[str, str] = {
    "rate_limit": "Rate limited",
    "timeout": "Model timed out",
    "request_timeout_conflict": "Model timed out",
    "server": "Upstream error",
    "stream_parse": "Malformed stream data",
}


def format_retry_status(
    exc: BaseException,
    *,
    next_attempt: int,
    max_attempts: int | None = None,
    wait_seconds: float | None = None,
) -> str:
    """Format a live retry status line with reason, attempt count, and countdown."""
    reason = _RETRY_REASON_LABELS.get(classify_model_error(exc), "Connection dropped")
    attempt_label = (
        f"attempt {next_attempt}/{max_attempts}"
        if max_attempts is not None and max_attempts > 0
        else f"attempt {next_attempt}"
    )
    if wait_seconds is not None and wait_seconds > 0:
        secs = max(1, math.ceil(wait_seconds))
        return f"{reason} — retrying in {secs}s ({attempt_label})…"
    return f"{reason} — retrying ({attempt_label})…"


class RecoveryBudget:
    """Whole-turn ceiling for model-call recovery (issue #408, Phase 2).

    Shared across provider retries, router failover and turn-loop recovery
    for one user turn, via ``request.metadata["recovery_budget"]``. The
    retry unit is always the model call, never the turn: completed tool
    results stay in context and are never re-run.

    ``attempts`` counts recovery attempts in the current failure episode
    (reset when a model call succeeds so isolated drops across a long
    multi-step turn do not starve later steps); ``total_attempts`` keeps
    the turn-wide total for telemetry and terminal errors. Wall clock is
    accumulated recovery time across episodes, so tool execution between
    two separate drops does not eat the budget, while a dead provider
    still cannot hang a turn past ``budget_seconds``.
    """

    def __init__(
        self,
        *,
        budget_seconds: float = 90.0,
        max_attempts: int = 8,
        status_after_seconds: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.budget_seconds = max(0.0, float(budget_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.status_after_seconds = max(0.0, float(status_after_seconds))
        self._clock = clock or time.monotonic
        self.attempts = 0
        self.total_attempts = 0
        self.providers_tried: list[str] = []
        self.status_shown = False
        self.failover_shown = False
        self.parse_retry_used = False
        self._accumulated = 0.0
        self._episode_started: float | None = None

    @classmethod
    def from_settings(cls, settings: Any) -> "RecoveryBudget":
        retry = getattr(getattr(settings, "models", None), "retry", None)
        return cls(
            budget_seconds=float(getattr(retry, "turn_recovery_budget_seconds", 90.0)),
            max_attempts=int(getattr(retry, "turn_recovery_max_attempts", 8)),
            status_after_seconds=float(getattr(retry, "status_after_seconds", 5.0)),
        )

    @property
    def in_episode(self) -> bool:
        return self._episode_started is not None

    def elapsed(self) -> float:
        """Accumulated recovery seconds, including the live episode."""
        total = self._accumulated
        if self._episode_started is not None:
            total += max(0.0, self._clock() - self._episode_started)
        return total

    def remaining(self) -> float:
        if self.budget_seconds <= 0:
            return float("inf")
        return max(0.0, self.budget_seconds - self.elapsed())

    def exhausted(self) -> bool:
        if self.attempts >= self.max_attempts:
            return True
        return self.budget_seconds > 0 and self.elapsed() >= self.budget_seconds

    def _note_provider(self, provider: str) -> None:
        if provider and provider not in self.providers_tried:
            self.providers_tried.append(provider)

    def begin_episode(self, provider: str = "") -> None:
        """Record the first failure of a model call (counts that attempt)."""
        self._note_provider(provider)
        if self._episode_started is None:
            self._episode_started = self._clock()
            self.attempts += 1
            self.total_attempts += 1

    def note_retry_attempt(self, provider: str = "") -> None:
        """Count one retry / failover / turn-loop re-entry attempt."""
        self._note_provider(provider)
        if self._episode_started is None:
            self._episode_started = self._clock()
        self.attempts += 1
        self.total_attempts += 1

    def end_episode(self) -> None:
        """A model call succeeded; bank recovery time and reset episode counters."""
        # A later, separate drop in the same turn is a fresh episode: it gets
        # its own attempt allowance, malformed-data retry, failover notice, and
        # live status, while accumulated recovery wall-clock time still caps the turn.
        self.parse_retry_used = False
        self.attempts = 0
        self.status_shown = False
        self.failover_shown = False
        if self._episode_started is not None:
            self._accumulated += max(0.0, self._clock() - self._episode_started)
            self._episode_started = None

    def can_retry(self) -> bool:
        """Whether one more recovery attempt fits the budget."""
        return not self.exhausted()

    def claim_parse_retry(self) -> bool:
        """Claim the episode's single malformed-data retry, if unused.

        The allowance lives on the shared budget so provider retry, router
        failover and turn-loop re-entry together retry malformed stream
        data at most once per recovery episode (review of #409): a
        deterministic stream error must surface, not loop to the attempt cap.
        """
        if self.parse_retry_used:
            return False
        self.parse_retry_used = True
        return True

    def status_due(self) -> bool:
        """One status line, only once recovery runs past the threshold."""
        if self.status_shown or not self.in_episode:
            return False
        episode = self._clock() - (self._episode_started or self._clock())
        if episode >= self.status_after_seconds and self.attempts >= 1:
            self.status_shown = True
            return True
        return False

    def annotate(self, error: BaseException) -> BaseException:
        """Stamp attempt/provider truth onto a terminal error."""
        if isinstance(error, ModelError):
            error.attempts = max(self.attempts, self.total_attempts, 1 if self.in_episode else 0)
            error.providers_tried = list(self.providers_tried)
            error.recovery_exhausted = self.exhausted()
        return error


def recovery_budget_for(request: ModelRequest) -> RecoveryBudget | None:
    """The turn's shared budget from request metadata, if one was attached."""
    metadata = getattr(request, "metadata", None)
    if isinstance(metadata, Mapping):
        budget = metadata.get("recovery_budget")
        if isinstance(budget, RecoveryBudget):
            return budget
    return None


def attach_recovery_budget(request: ModelRequest, budget: RecoveryBudget) -> None:
    metadata = getattr(request, "metadata", None)
    merged = dict(metadata) if isinstance(metadata, Mapping) else {}
    merged["recovery_budget"] = budget
    request.metadata = merged  # type: ignore[attr-defined]


# Gateways spell "ran out of output tokens" differently. These are all the
# same failure when neither answer text nor a tool call was produced.
MAX_TOKENS_REASONS: frozenset[str] = frozenset({"max_tokens", "max_output_tokens", "length"})


def empty_output_reason(finish_reason: Any, content: str, tool_calls: Any) -> str | None:
    """Return the finish reason when a response is an unusable max_tokens turn."""
    reason = str(finish_reason or "").strip().lower()
    if reason not in MAX_TOKENS_REASONS:
        return None
    if str(content or "").strip() or tool_calls:
        return None
    return reason


def estimate_tokens(text: str) -> int:
    """Estimated token count for text (characters / 4, rounded up)."""
    return math.ceil(len(text or "") / CHARS_PER_TOKEN)


def estimate_request_tokens(request: ModelRequest) -> int:
    """Estimated input tokens for a request, including tool schemas (estimate only)."""
    parts = [m.content for m in request.messages]
    parts.extend(m.get("description", "") for m in request.tools if isinstance(m, Mapping))
    parts.append(json.dumps(request.tools, ensure_ascii=False, default=str))
    return estimate_tokens("\n".join(parts))


def _safe_count(value: Any) -> int | None:
    """Coerce a provider-reported token count to a non-negative int.

    Compatible gateways sometimes report counts as strings, floats, or junk.
    Junk must degrade to an estimate rather than crash a whole response.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return None


def usage_from_counts(
    input_tokens: int | None,
    output_tokens: int | None,
    config: ModelProviderConfig,
    request: ModelRequest | None = None,
    output_text: str = "",
    latency_ms: float = 0.0,
) -> Usage:
    """Build Usage from provider-reported counts, falling back to estimates."""
    input_tokens = _safe_count(input_tokens)
    output_tokens = _safe_count(output_tokens)
    estimated = input_tokens is None or output_tokens is None
    in_tokens = input_tokens if input_tokens is not None else (
        estimate_request_tokens(request) if request is not None else estimate_tokens(output_text)
    )
    out_tokens = output_tokens if output_tokens is not None else estimate_tokens(output_text)
    in_tokens, out_tokens = max(0, int(in_tokens)), max(0, int(out_tokens))
    cost = (
        in_tokens / 1_000_000 * config.cost_per_million_input
        + out_tokens / 1_000_000 * config.cost_per_million_output
    )
    return Usage(
        input_tokens=in_tokens,
        output_tokens=out_tokens,
        total_tokens=in_tokens + out_tokens,
        cost=cost,
        latency_ms=max(0.0, float(latency_ms)),
        estimated=estimated,
    )


def _as_dict(value: Any) -> dict[str, Any]:
    """Parse a JSON object string or return a mapping as a plain dict."""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {"raw": value}
        return dict(parsed) if isinstance(parsed, Mapping) else {"raw": value}
    return {}


def normalize_tool_calls(raw: Iterable[Any] | None, style: str) -> list[dict[str, Any]]:
    """Normalize provider tool calls to the canonical LEO dict shape.

    Canonical shape: ``{"id", "name", "arguments", "actor"}`` where ``arguments``
    is always a dict. Accepts Anthropic ``tool_use`` blocks and OpenAI
    ``function`` calls (including accumulated streaming fragments).
    """
    calls: list[dict[str, Any]] = []
    for item in raw or []:
        if not isinstance(item, Mapping):
            continue
        if style == "anthropic":
            name = item.get("name")
            arguments = _as_dict(item.get("input"))
            call_id = item.get("id") or new_id("call")
        else:
            function = item.get("function")
            # Native OpenAI tool calls nest details under "function", but
            # accumulated streaming fragments (and some compatible gateways)
            # use a flat {"id", "name", "arguments"} shape. Accept both, and
            # prefer the nested values when they are present.
            flat_arguments = item.get("arguments")
            if isinstance(function, Mapping):
                arguments_raw = function.get("arguments")
                if arguments_raw is None:
                    arguments_raw = flat_arguments
            else:
                function = {}
                arguments_raw = flat_arguments
            name = function.get("name") or item.get("name")
            arguments = _as_dict(arguments_raw)
            call_id = item.get("id") or new_id("call")
        if not name:
            continue
        calls.append(
            {
                "id": str(call_id),
                "name": str(name),
                "arguments": arguments,
                "actor": "assistant",
            }
        )
    return calls


def normalize_tool_spec(spec: Mapping[str, Any], style: str) -> dict[str, Any]:
    """Convert a LEO tool definition into the provider's tool schema shape."""
    if spec.get("type") == "function" and isinstance(spec.get("function"), Mapping):
        function = spec["function"]
        if style == "openai":
            return dict(spec)
        if style == "responses":
            # The Responses wire wants the name flat at the top level:
            # ``{"type": "function", "name": ..., "parameters": ...}``.
            # Sending the chat shape (name nested under ``function``) is
            # rejected by the gateway with
            # ``tools/0: must have required property 'name'``.
            return {
                "type": "function",
                "name": function.get("name", ""),
                "description": function.get("description", ""),
                "parameters": function.get("parameters") or {"type": "object", "properties": {}},
            }
        return {
            "name": function.get("name", ""),
            "description": function.get("description", ""),
            "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
        }
    name = str(spec.get("name", ""))
    description = str(spec.get("description", ""))
    schema = spec.get("input_schema") or spec.get("parameters") or {"type": "object", "properties": {}}
    if style == "anthropic":
        return {"name": name, "description": description, "input_schema": dict(schema)}
    if style == "responses":
        return {
            "type": "function",
            "name": name,
            "description": description,
            "parameters": dict(schema),
        }
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": dict(schema)},
    }


def _decode_sse_data(lines: list[str]) -> list[dict[str, Any]]:
    """Decode the ``data:`` lines collected for one SSE event.

    A spec-compliant event may put one JSON value across several ``data:``
    lines; those are joined with newlines before parsing. Some compatible
    gateways instead emit one complete JSON object per line *without* blank
    event separators. Joining those produces invalid JSON, so fall back to
    decoding each line independently instead of dropping every event.
    """
    if not lines:
        return []
    payload = "\n".join(lines)
    if payload.strip() == "[DONE]":
        return []
    try:
        decoded = json.loads(payload)
    except ValueError:
        results: list[dict[str, Any]] = []
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped == "[DONE]":
                continue
            try:
                item = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(item, dict):
                results.append(item)
        if not results:
            log.warning("ignored malformed SSE payload")
        return results
    return [decoded] if isinstance(decoded, dict) else []


async def iter_sse(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON payloads from an SSE response, handling split data lines."""
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            for payload in _decode_sse_data(data_lines):
                yield payload
            data_lines.clear()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        # event:, id:, retry: and comments are metadata; JSON lives in data:.
    # Some streams end without a trailing blank line; do not drop the last event.
    for payload in _decode_sse_data(data_lines):
        yield payload


class BaseHTTPProvider:
    """Shared HTTP, retry, usage, and streaming machinery for adapters.

    Subclasses provide the endpoint path, auth headers, request body, response
    parser, and SSE event handler. A partially consumed stream is never
    replayed: final-answer text already emitted stops same-provider retry,
    while reasoning/tool fragments only are discarded and retried (issue
    #408) unless ``retry_after_partial="never"``.
    """

    style = "base"
    path = ""

    def __init__(
        self,
        config: ModelProviderConfig,
        name: str | None = None,
        client: httpx.AsyncClient | None = None,
        backoff_base: float = 1.0,
        backoff_cap: float = 8.0,
        sleep: Callable[[float], Any] | None = None,
        rand: Callable[[], float] | None = None,
        default_max_retries: int = 3,
        retry_after_partial: str = "discard",
    ) -> None:
        self.config = config
        self._parallel_rejected = False
        self.name = name or config.model or self.style
        self.model = config.model
        self.capabilities: frozenset[str] = frozenset(config.capabilities)
        self.context_window = config.context_window
        configured_retries = getattr(config, "max_retries", None)
        self.max_retries = max(
            0,
            int(default_max_retries)
            if configured_retries is None
            else int(configured_retries),
        )
        self.retry_after_partial = (
            "never" if str(retry_after_partial).lower() == "never" else "discard"
        )
        self.timeout = config.timeout_seconds
        self.backoff_base = max(0.0, backoff_base)
        self.backoff_cap = max(0.0, backoff_cap)
        self._sleep = sleep or asyncio.sleep
        self._rand = rand or random.random
        self.retry_jitter = bool(getattr(config, "retry_jitter", True))
        self.max_retry_after = float(
            getattr(config, "max_retry_after_seconds", 60.0) or 0.0
        )
        self.last_usage: Usage | None = None
        self.last_finish_reason: str | None = None
        self.last_tool_calls: list[dict[str, Any]] = []
        self.last_content: str = ""
        # Provider-supplied reasoning only. Never logged or persisted here.
        self.last_reasoning: str = ""
        # The most recent reasoning translation, for truthful status output.
        # ``last_reasoning_applied`` is None when nothing was sent.
        self.last_reasoning_requested: str | None = None
        self.last_reasoning_applied: str | None = None
        self.last_reasoning_style: str | None = None
        self.last_reasoning_note: str = ""
        self.last_reasoning_summary: str = ""
        # A provider that rejected a reasoning parameter is never sent one
        # again in this process. The next request keeps working instead of
        # paying a 400 on every turn. A rejected *disable* token is remembered
        # separately: that gateway may still accept real effort levels.
        self._reasoning_rejected: bool = False
        self._reasoning_disable_rejected: bool = False
        self._token: str | None = None
        self._owns_client = client is None
        # Never trust environment proxies: a proxied shell (IPv6 entries in
        # NO_PROXY, a corporate HTTP_PROXY) makes httpx raise while parsing
        # the proxy table, before any request is sent. Every other LEO client
        # already passes trust_env=False; the model provider is the one place
        # that did not, so its tests failed on any proxied machine.
        self._client = client or httpx.AsyncClient(
            timeout=self.timeout, trust_env=False
        )
        if not config.base_url:
            raise ModelError(f"provider {self.name!r} has no configured base_url")
        self._url = provider_endpoint(config.base_url, self.path, self.style)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(name={self.name!r}, model={self.model!r})"

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def _reasoning_raw(self, request: ModelRequest) -> str | None:
        """The highest-priority effort source for this request, unparsed."""
        return (
            getattr(request, "reasoning_effort", None)
            or getattr(self.config, "reasoning_effort", None)
            or getattr(self, "default_effort", None)
        )

    def _reasoning_style(self, request: ModelRequest | None = None, *, model: str | None = None) -> str | None:
        """How this provider expresses reasoning, or None when it is off."""
        configured = str(getattr(self.config, "reasoning_style", "auto") or "auto").lower()
        if configured == "off":
            return None
        if configured in ("effort", "budget"):
            return configured
        # ``auto``: modern Claude models use adaptive effort; every other
        # Anthropic-compatible model keeps the broadly-supported budget shape.
        if self.style == "anthropic-compatible":
            chosen = model or getattr(request, "model", None) or self.model
            return "effort" if uses_adaptive_effort(chosen) else "budget"
        if self.style == "openai-compatible":
            return "effort"
        if self.style == "openai-responses":
            return "effort"
        return None

    def _wire_for(self, style: str) -> tuple[str, ...]:
        return ANTHROPIC_WIRE_EFFORTS if style == "budget" else (
            ANTHROPIC_EFFORT_WIRE if style == "effort" and self.style == "anthropic-compatible"
            else OPENAI_WIRE_EFFORTS
        )

    def describe_reasoning(self, effort: str | None) -> dict[str, Any]:
        """Preview a level's translation without sending or mutating last-call state."""
        level = parse_effort(effort)
        style = self._reasoning_style(model=self.model)
        if level is None or style is None:
            note = (
                f"unknown reasoning level {str(effort)[:40]!r}; no parameter will be sent"
                if effort and level is None else ""
            )
            return {
                "requested": level, "applied": None, "style": style, "note": note,
                "rejected": self._reasoning_rejected,
            }
        if self._reasoning_rejected:
            return {
                "requested": level, "applied": None, "style": None,
                "note": "provider rejected reasoning parameters; it is sent without them",
                "rejected": True,
            }
        declared = list(getattr(self.config, "reasoning_efforts", None) or []) or list(
            self._wire_for(style)
        )
        overrides = dict(getattr(self.config, "reasoning_overrides", None) or {})
        if level == "none" and self._reasoning_disable_rejected:
            applied = None if self._reasoning_rejected else clamp_effort("low", declared, overrides)
            note = (
                "provider cannot disable reasoning; it will receive the effort floor"
                if applied else "provider rejected both disable and the effort floor"
            )
            return {
                "requested": level, "applied": applied, "style": style,
                "note": note, "rejected": bool(self._reasoning_rejected),
            }
        applied = "none" if level == "none" else clamp_effort(level, declared, overrides)
        return {
            "requested": level, "applied": applied, "style": style,
            "note": applied_note(level, applied), "rejected": False,
        }

    def _effort_for(self, request: ModelRequest, wire: tuple[str, ...]) -> str | None:
        """Resolve and clamp the reasoning effort for one request.

        Precedence: per-request (set by /reasoning) > per-provider config >
        global config. Unset stays unset so ordinary turns send no reasoning
        parameter. The resolved level is clamped onto ``wire`` (or the
        provider's declared ``reasoning_efforts``) without escalating cost.
        """
        self.last_reasoning_requested = None
        self.last_reasoning_applied = None
        self.last_reasoning_note = ""
        self.last_reasoning_style = None
        raw = self._reasoning_raw(request)
        if not raw or self._reasoning_rejected:
            if raw and self._reasoning_rejected:
                self.last_reasoning_note = (
                    "provider rejected reasoning parameters earlier; "
                    "request sent without them"
                )
            return None
        style = self._reasoning_style(request)
        if style is None:
            return None
        level = parse_effort(raw)
        if level is None:
            self.last_reasoning_note = (
                f"unknown reasoning level {str(raw)[:40]!r}; no reasoning parameter sent"
            )
            log.warning(
                "unknown reasoning level; request sent without it",
                extra={"provider": self.name, "value": str(raw)[:40]},
            )
            return None
        declared = list(getattr(self.config, "reasoning_efforts", None) or []) or list(wire)
        overrides = dict(getattr(self.config, "reasoning_overrides", None) or {})
        if level == "none" and self._reasoning_disable_rejected:
            self.last_reasoning_requested = level
            if self._reasoning_rejected:
                self.last_reasoning_note = (
                    "provider rejected the reasoning-disable token and the effort floor; "
                    "no parameter sent"
                )
                return None
            # The endpoint understands reasoning but refuses to turn it off. Sending
            # nothing would let the provider choose its own (often higher) default, so
            # ask for the lowest real level instead.
            floor = clamp_effort("low", declared, overrides)
            if not floor or floor == "none":
                self.last_reasoning_note = (
                    "provider rejected the reasoning-disable token; no lower level available"
                )
                return None
            self.last_reasoning_applied = floor
            self.last_reasoning_style = style
            self.last_reasoning_note = (
                f"provider cannot disable reasoning; sending the {floor} floor"
            )
            return floor
        # ``none`` is an explicit disable, not an effort to clamp upward.
        applied = "none" if level == "none" else clamp_effort(level, declared, overrides)
        self.last_reasoning_requested = level
        self.last_reasoning_applied = applied
        self.last_reasoning_style = style
        self.last_reasoning_note = applied_note(level, applied)
        return applied

    def _show_reasoning_summary(self, request: ModelRequest) -> bool:
        """Whether a readable provider summary may be returned to the caller."""
        if not bool(getattr(request, "reasoning_show", False)):
            return False
        if not bool(getattr(self.config, "reasoning_summaries", True)):
            return False
        return not self._reasoning_rejected

    def _drop_rejected_parallel_hint(self, error: BaseException, body: dict[str, Any]) -> bool:
        """Retry only explicit parameter rejections before any output."""
        if (body.get("parallel_tool_calls") and isinstance(error, ModelHTTPError)
                and error.status_code in (400, 422) and "parallel_tool_calls" in str(error).lower()):
            self._parallel_rejected = True
            return True
        return False

    def _is_reasoning_rejection(self, exc: BaseException, request: ModelRequest) -> bool:
        """True when this 400 is about reasoning and a clean retry is possible."""
        return (
            not self._reasoning_rejected
            and bool(self._reasoning_raw(request))
            and isinstance(exc, ModelHTTPError)
            and is_reasoning_rejection(exc.status_code, str(exc))
        )

    def _mark_reasoning_rejected(self, level: str | None = None) -> None:
        """Remember which reasoning shape this provider refuses.

        A rejected ``none`` disable token only blocks future disable attempts;
        real effort levels may still be supported and are retried. Any other
        rejection disables reasoning parameters for this provider entirely, so
        an unsupported gateway pays a 400 once, not on every turn.
        """
        self.last_reasoning_applied = None
        self.last_reasoning_style = None
        if str(level or "").lower() == "none" and not self._reasoning_disable_rejected:
            self._reasoning_disable_rejected = True
            self.last_reasoning_note = (
                "provider rejected the reasoning-disable token; retrying at the lowest "
                "effort instead of its own default"
            )
            return
        self._reasoning_rejected = True
        self.last_reasoning_note = (
            "provider rejected reasoning parameters; retried without them and will skip them"
        )

    @property
    def base_url(self) -> str:
        return str(self.config.base_url or "")

    def _read_token(self) -> str | None:
        env_name = self.config.api_key_env
        if not env_name:
            return None
        token = os.environ.get(env_name)
        if not token:
            raise ModelError(f"provider {self.name!r}: credential environment variable {env_name!r} is not set")
        return token

    def _headers(self) -> dict[str, str]:
        """Build auth headers; the token never appears in logs or error text."""
        raise NotImplementedError

    def _with_extra_headers(self, headers: dict[str, str]) -> dict[str, str]:
        """Add configured gateway headers; secret values come from env by name."""
        result = dict(headers)
        for key, value in self.config.extra_headers.items():
            result[str(key)] = str(value)
        for key, env_name in self.config.extra_header_env.items():
            value = os.environ.get(str(env_name))
            if value:
                result[str(key)] = value
        return result

    def _body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        raise NotImplementedError

    def _parse(self, payload: Mapping[str, Any], request: ModelRequest, latency_ms: float) -> ModelResponse:
        raise NotImplementedError

    def _new_state(self, request: ModelRequest) -> dict[str, Any]:
        return {"request": request}

    def _event_chunks(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        raise NotImplementedError

    def _event_reasoning(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        """Provider-supplied thinking deltas for this event; empty by default."""
        return []

    def _stream_usage(self, state: dict[str, Any], request: ModelRequest, latency_ms: float) -> Usage:
        raise NotImplementedError

    def _record_stream_state(
        self, state: dict[str, Any], request: ModelRequest, latency_ms: float
    ) -> None:
        """Publish the in-memory 'last ...' view, including partial streams."""
        self.last_usage = self._stream_usage(state, request, latency_ms)
        self.last_tool_calls = list(state.get("tool_calls") or [])
        self.last_content = "".join(state.get("text") or [])
        self.last_reasoning = "".join(state.get("reasoning") or [])
        # Only an effort-style stream carries summary text; budget-style
        # thinking is raw and must never be labeled a summary.
        self.last_reasoning_summary = (
            self.last_reasoning
            if bool(getattr(request, "reasoning_show", False))
            and self.last_reasoning_style == "effort"
            else ""
        )

    def _redact(self, text: str) -> str:
        if self._token:
            text = text.replace(self._token, "[REDACTED]")
        # Gateway headers from extra_header_env can carry credentials (the
        # documented x-opencode-session is one). Re-read the env values at
        # call time so rotation is covered and no error or warning path can
        # echo them (F-11 residual in the provider layer).
        for env_name in getattr(self.config, "extra_header_env", {}).values():
            value = os.environ.get(str(env_name))
            if value:
                text = text.replace(value, "[REDACTED]")
        return text

    def _describe_transport_error(self, exc: BaseException) -> str:
        """A scrubbed message that is never empty.

        ``httpx`` raises transport failures whose ``str()`` is legitimately
        empty — ``ReadError('')``, ``RemoteProtocolError('')``, ``ReadTimeout('')``
        — when a connection dies between chunks. Wrapping that in
        ``ModelError(str(exc))`` produced an exception with no text at all, so
        the operator saw the same canned sentence whether the stream dropped, the
        provider timed out, or it returned nothing usable.
        """
        text = self._redact(str(exc)).strip()
        if text:
            return text
        name = type(exc).__name__
        if name in {"ReadError", "RemoteProtocolError", "WriteError", "WriteTimeout"}:
            return f"{self.name}: connection dropped mid-response ({name})"
        if name in {"ReadTimeout", "ConnectTimeout", "PoolTimeout", "TimeoutException"}:
            return f"{self.name}: provider stopped responding ({name})"
        if name in {"ConnectError", "NetworkError", "ProxyError"}:
            return f"{self.name}: could not reach the provider ({name})"
        return f"{self.name}: {name} with no message"

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, Mapping):
            return {k: self._redact_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact_value(v) for v in value]
        return value

    def _error_message(self, response: httpx.Response) -> str:
        detail = ""
        try:
            payload = response.json()
            if isinstance(payload, Mapping):
                error = payload.get("error")
                if isinstance(error, Mapping):
                    detail = str(error.get("message") or error.get("type") or "")
                detail = detail or str(payload.get("message") or payload.get("detail") or "")
        except ValueError:
            pass
        detail = detail or response.text[:200]
        return self._redact(f"{self.name} HTTP {response.status_code} for {self.path}: {detail[:300]}")

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        """Provider-requested wait, in seconds, capped at ten minutes."""
        raw = response.headers.get("retry-after") or response.headers.get(
            "x-ratelimit-reset-after"
        )
        seconds: float | None = None
        if raw:
            try:
                seconds = float(str(raw).strip())
            except (TypeError, ValueError):
                try:
                    when = parsedate_to_datetime(str(raw))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    seconds = (when - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    seconds = None
        if seconds is None:
            reset = response.headers.get("x-ratelimit-reset")
            try:
                value = float(str(reset))
                # Epoch seconds vs a relative duration.
                seconds = (
                    max(0.0, value - time.time()) if value > 1_000_000 else max(0.0, value)
                )
            except (TypeError, ValueError):
                seconds = None
        if seconds is None:
            return None
        return max(0.0, min(float(seconds), MAX_RETRY_AFTER_SECONDS))

    @staticmethod
    def _throttle_scope(response: httpx.Response, detail: str) -> str:
        """'upstream' when the provider behind a healthy key is throttled."""
        text = " ".join(
            [detail or ""]
            + [
                f"{key}: {value}"
                for key, value in response.headers.items()
                if key.lower() in {"x-upstream-provider", "x-provider", "x-gateway"}
            ]
        ).lower()
        if "upstream" in text or "concurrency limit" in text:
            return "upstream"
        return "key"

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        header = response.headers.get("x-should-retry", "").lower()
        retry_after = self._retry_after_seconds(response)
        retryable = (
            response.status_code in RETRYABLE_STATUSES
            or response.status_code >= 500
            or header == "true"
            or retry_after is not None
        )
        if header == "false" and retry_after is None:
            retryable = False
        scope = (
            self._throttle_scope(response, self._error_message(response))
            if response.status_code == 429
            else None
        )
        raise ModelHTTPError(
            response.status_code,
            self._error_message(response),
            retryable=retryable,
            retry_after=retry_after,
            throttle_scope=scope,
        )

    @staticmethod
    def _is_retryable(exc: BaseException) -> bool:
        return is_retryable_model_error(exc)

    def _wrap_transport_error(self, exc: BaseException) -> ModelError:
        """Wrap an httpx failure without losing retryability (Gap 1)."""
        if isinstance(exc, ModelError):
            return exc
        if isinstance(exc, httpx.TimeoutException):
            described = self._describe_transport_error(exc)
            if "timed out" not in described.lower():
                described = f"{described} — request timed out"
            error: ModelError = ModelTimeoutError(described)
        elif isinstance(exc, httpx.DecodingError):
            error = ModelTransportError(
                self._describe_transport_error(exc), kind="stream_parse"
            )
        else:
            error = ModelTransportError(self._describe_transport_error(exc))
        error.__cause__ = exc
        return error

    def _stream_error(self, detail: Any, label: str = "stream error") -> ModelError:
        """Build a correctly classified error from an SSE error event."""
        if isinstance(detail, Mapping):
            message = detail.get("message") or detail.get("type") or detail.get("code")
        else:
            message = detail
        kind = stream_error_kind(detail, str(message or ""))
        codes = {
            "rate_limit": "model_rate_limited",
            "auth_quota": "model_unauthorized",
            "bad_request": "model_bad_request",
            "server": "model_upstream_error",
        }
        return ModelError(
            self._redact(f"{self.name}: {label}: {message}"),
            code=codes.get(kind, "model_transport_error"),
            kind=kind,
            retryable=kind in RETRYABLE_KINDS,
        )

    def _backoff_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """Compute backoff delay before retry ``attempt`` (1-based)."""
        if retry_after is not None:
            return min(max(0.0, float(retry_after)), MAX_RETRY_AFTER_SECONDS)
        delay = min(
            self.backoff_base * (2 ** max(0, attempt - 1)), self.backoff_cap
        )
        if self.retry_jitter:
            delay *= 0.5 + 0.5 * self._rand()
        return max(0.0, delay)

    async def _backoff(self, attempt: int, retry_after: float | None = None) -> None:
        """Sleep before retry ``attempt`` (1-based): 1s, 2s, 4s, cap 8s.

        Jitter is uniform 0.5–1.0x so concurrent turns do not retry in
        lockstep, while the first retry still waits long enough for a
        dropped gateway connection to be worth re-issuing. An explicit
        provider Retry-After wins; its cap is applied by the retry loop
        before we ever sleep. Cancellation during the sleep propagates:
        a user stop in backoff cancels the turn immediately.
        """
        delay = self._backoff_delay(attempt, retry_after)
        if delay > 0:
            await self._sleep(delay)

    async def complete(self, request: ModelRequest) -> ModelResponse:
        """Send one completion request with bounded retries and backoff.

        Transport drops retry on this provider (issue #408 Gap 1); the
        shared turn recovery budget, when attached to the request, caps
        total recovery attempts/time across providers.
        """
        headers = self._with_extra_headers(self._headers())
        started = time.perf_counter()
        budget = recovery_budget_for(request)
        attempt = 0
        max_attempts = self.max_retries + 1
        parse_retried = False
        while attempt < max_attempts:
            attempt += 1
            # Rebuilt per attempt: a rejected reasoning parameter is removed
            # for the retry without changing the caller's request.
            body = self._body(request, stream=False)
            try:
                response = await self._client.post(self._url, headers=headers, json=body, timeout=self.timeout)
                self._raise_for_status(response)
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise ModelValidationError(f"{self.name}: non-JSON response from {self.path}") from exc
                if not isinstance(payload, Mapping):
                    raise ModelValidationError(f"{self.name}: unexpected response shape from {self.path}")
                elapsed_ms = (time.perf_counter() - started) * 1000
                result = self._parse(payload, request, elapsed_ms)
                # A truncated turn with neither answer nor tool calls is not a
                # response: it must fail with a typed, retryable-by-router code
                # instead of being persisted as a blank "completed" answer.
                blank_reason = empty_output_reason(
                    result.finish_reason, result.content, result.tool_calls
                )
                if blank_reason:
                    raise ModelEmptyOutputError(self.name, blank_reason)
                self.last_usage = result.usage
                self.last_finish_reason = result.finish_reason
                # Keep the "last ..." view consistent between complete() and
                # stream(); callers may read these after either call.
                self.last_tool_calls = list(result.tool_calls)
                self.last_content = result.content
                self.last_reasoning = result.reasoning
                self.last_reasoning_summary = result.reasoning_summary
                if budget is not None:
                    budget.end_episode()
                log.info(
                    "model complete",
                    extra={
                        "provider": self.name,
                        "task_id": request.task_id,
                        "agent_id": request.agent_id,
                        "attempt": attempt,
                        "latency_ms": round(elapsed_ms, 2),
                    },
                )
                return result
            except ModelEmptyOutputError:
                raise
            except (httpx.HTTPError, ModelError) as exc:
                error = self._wrap_transport_error(exc)
            if budget is not None:
                budget.begin_episode(self.name)
            if self._drop_rejected_parallel_hint(error, body):
                max_attempts += 1
                if budget is not None:
                    budget.note_retry_attempt(self.name)
                continue
            if self._is_reasoning_rejection(error, request):
                # A provider that does not understand the reasoning parameter
                # must still answer. Retry once without it, and remember the
                # rejection for every later call to this provider.
                self._mark_reasoning_rejected(self.last_reasoning_requested)
                max_attempts += 1
                if budget is not None:
                    budget.note_retry_attempt(self.name)
                log.warning(
                    "model reasoning parameter rejected; retrying without it",
                    extra={"provider": self.name, "attempt": attempt,
                           "error": self._redact(str(error))[:200]},
                )
                continue
            retry_after = getattr(error, "retry_after", None)
            if (
                retry_after is not None
                and self.max_retry_after > 0
                and retry_after > self.max_retry_after
            ):
                # Too long to wait interactively: let the router fail over now.
                raise error
            # Malformed payloads get exactly one retry per recovery
            # episode, claimed on the shared budget so router failover and
            # turn-loop re-entry cannot each add another; a second parse
            # failure is a provider bug, not a transient drop. This covers
            # validation failures and stream_parse (e.g. response.failed)
            # alike — neither gets the full same-provider retry count.
            parse_candidate = (
                isinstance(error, ModelValidationError)
                or classify_model_error(error) == "stream_parse"
            )
            parse_retry = parse_candidate and (
                budget.claim_parse_retry() if budget is not None
                else not parse_retried
            )
            if parse_retry:
                parse_retried = True
                max_attempts += 1
            retryable = parse_retry or (
                self._is_retryable(error)
                and classify_model_error(error) != "stream_parse"
            )
            if not retryable or attempt >= max_attempts:
                raise error
            if budget is not None and not budget.can_retry():
                raise budget.annotate(error)
            if (
                budget is not None
                and retry_after is not None
                and retry_after > budget.remaining()
            ):
                # Waiting would eat the whole recovery budget; fail over.
                raise error
            log.warning(
                "model request retry",
                extra={"provider": self.name, "attempt": attempt, "error": self._redact(str(error))[:200]},
            )
            if budget is not None:
                budget.note_retry_attempt(self.name)
            await self._backoff(attempt, retry_after)
        raise ModelError(f"{self.name}: retries exhausted")

    async def stream_events(self, request: ModelRequest) -> AsyncIterator[StreamChunk]:
        """Stream typed text and reasoning deltas with partial-aware retry.

        Three partial states per model call (issue #408 Gap 2): nothing
        emitted retries/fails over freely; reasoning/tool fragments only are
        discarded (a ``reset`` chunk tells consumers to clear partial
        buffers — no tool has executed, no final text was delivered) and
        retried; final-answer text already delivered is never replayed, the
        error carries ``partial_state="final_text"`` plus ``partial_text``
        so the turn loop can continue instead of duplicating.

        Reasoning chunks are emitted only when the provider actually supplied
        a readable summary. Raw chain-of-thought is never forwarded.
        """
        headers = self._with_extra_headers(self._headers())
        budget = recovery_budget_for(request)
        attempt = 0
        max_attempts = self.max_retries + 1
        parse_retried = False
        recovery_started: float | None = None
        status_shown = False
        while attempt < max_attempts:
            attempt += 1
            body = self._body(request, stream=True)
            state = self._new_state(request)
            text_parts: list[str] = []
            reasoning_yielded = False
            started = time.perf_counter()
            try:
                async with self._client.stream(
                    "POST", self._url, headers=headers, json=body, timeout=self.timeout
                ) as response:
                    if response.status_code >= 400:
                        # Error bodies must be buffered before they can be parsed.
                        await response.aread()
                    self._raise_for_status(response)
                    async for event in iter_sse(response):
                        for text in self._event_chunks(event, state):
                            if text:
                                text_parts.append(text)
                            yield StreamChunk(kind="text", text=text)
                        for reasoning in self._event_reasoning(event, state):
                            if reasoning:
                                reasoning_yielded = True
                            yield StreamChunk(kind="reasoning", text=reasoning)
            except (httpx.HTTPError, ModelError) as exc:
                # ModelError includes SSE error events raised by _event_chunks;
                # catching it lets the bookkeeping below record partial output
                # before the error is re-raised or the partial discarded.
                error = self._wrap_transport_error(exc)
            else:
                self._record_stream_state(state, request, (time.perf_counter() - started) * 1000)
                blank_reason = empty_output_reason(
                    state.get("finish_reason"), self.last_content, self.last_tool_calls
                )
                if blank_reason:
                    raise ModelEmptyOutputError(self.name, blank_reason)
                if budget is not None:
                    budget.end_episode()
                log.info(
                    "model stream complete",
                    extra={"provider": self.name, "task_id": request.task_id, "attempt": attempt},
                )
                return
            # Classify how much of this call reached the consumer.
            state_text = "".join(state.get("text") or [])
            partial_text = state_text or "".join(text_parts)
            if partial_text.strip():
                partial_state = "final_text"
            elif reasoning_yielded or state.get("tools") or state.get("reasoning"):
                partial_state = "reasoning_tool"
            else:
                partial_state = "none"
            error.partial_state = partial_state
            error.partial_text = partial_text if partial_state == "final_text" else ""
            if budget is not None:
                budget.begin_episode(self.name)
            if recovery_started is None:
                recovery_started = time.monotonic()
            discardable = partial_state != "final_text" and (
                partial_state == "none" or self.retry_after_partial == "discard"
            )
            if discardable and self._drop_rejected_parallel_hint(error, body):
                max_attempts += 1
                if budget is not None:
                    budget.note_retry_attempt(self.name)
                if reasoning_yielded:
                    yield StreamChunk(kind="reset", text="")
                continue
            if discardable and self._is_reasoning_rejection(error, request):
                self._mark_reasoning_rejected(self.last_reasoning_requested)
                max_attempts += 1
                if budget is not None:
                    budget.note_retry_attempt(self.name)
                log.warning(
                    "model stream reasoning parameter rejected; retrying without it",
                    extra={"provider": self.name, "attempt": attempt,
                           "error": self._redact(str(error))[:200]},
                )
                if reasoning_yielded:
                    yield StreamChunk(kind="reset", text="")
                continue
            retry_after = getattr(error, "retry_after", None)
            too_long = (
                retry_after is not None
                and self.max_retry_after > 0
                and retry_after > self.max_retry_after
            )
            # Malformed stream data retries exactly once per recovery
            # episode, claimed on the shared budget (see complete()).
            parse_retry = (
                classify_model_error(error) == "stream_parse"
                and discardable
                and (
                    budget.claim_parse_retry() if budget is not None
                    else not parse_retried
                )
            )
            if parse_retry:
                parse_retried = True
                max_attempts += 1
            retryable = self._is_retryable(error) and (
                classify_model_error(error) != "stream_parse" or parse_retry
            )
            if (
                too_long
                or not discardable
                or not retryable
                or attempt >= max_attempts
            ):
                self._record_stream_state(state, request, (time.perf_counter() - started) * 1000)
                raise budget.annotate(error) if budget is not None else error
            if budget is not None and not budget.can_retry():
                self._record_stream_state(state, request, (time.perf_counter() - started) * 1000)
                raise budget.annotate(error)
            if (
                budget is not None
                and retry_after is not None
                and retry_after > budget.remaining()
            ):
                self._record_stream_state(state, request, (time.perf_counter() - started) * 1000)
                raise budget.annotate(error)
            log.warning(
                "model stream retry",
                extra={"provider": self.name, "attempt": attempt, "error": self._redact(str(error))[:200]},
            )
            # Discard the partial: no tool executed, and stale partial tool
            # calls must never be visible to the caller during the retry.
            self.last_tool_calls = []
            self.last_content = ""
            self.last_reasoning = ""
            self.last_reasoning_summary = ""
            if reasoning_yielded:
                yield StreamChunk(kind="reset", text="")
            delay = self._backoff_delay(attempt, retry_after)
            next_attempt = (budget.attempts + 1) if budget is not None else (attempt + 1)
            attempt_cap = budget.max_attempts if budget is not None else max_attempts
            if budget is not None:
                budget.note_retry_attempt(self.name)
            if delay > 0:
                status_shown = True
                if budget is not None:
                    budget.status_shown = True
                remaining = delay
                while remaining > 0:
                    yield StreamChunk(
                        kind="status",
                        text=format_retry_status(
                            error,
                            next_attempt=next_attempt,
                            max_attempts=attempt_cap,
                            wait_seconds=remaining,
                        ),
                    )
                    tick = 15.0 if remaining > 60.0 else (5.0 if remaining > 15.0 else 1.0)
                    step = min(tick, remaining)
                    await self._sleep(step)
                    remaining -= step
                yield StreamChunk(
                    kind="status",
                    text=format_retry_status(
                        error,
                        next_attempt=next_attempt,
                        max_attempts=attempt_cap,
                        wait_seconds=0.0,
                    ),
                )
            else:
                status_due = budget.status_due() if budget is not None else (
                    not status_shown
                    and recovery_started is not None
                    and time.monotonic() - recovery_started >= 5.0
                )
                if status_due:
                    status_shown = True
                    yield StreamChunk(
                        kind="status",
                        text=format_retry_status(
                            error,
                            next_attempt=next_attempt,
                            max_attempts=attempt_cap,
                        ),
                    )

    async def stream(self, request: ModelRequest) -> AsyncIterator[str]:
        """Stream answer text only, as plain strings (backward compatible)."""
        async for chunk in self.stream_events(request):
            if chunk.kind == "text":
                yield chunk.text

    async def aclose(self) -> None:
        """Close only clients owned by this provider."""
        if self._owns_client:
            await self._client.aclose()


class AnthropicProvider(BaseHTTPProvider):
    """Adapter for ``POST {base_url}/v1/messages`` (Messages API shape)."""

    style = "anthropic-compatible"
    path = "/v1/messages"

    def _headers(self) -> dict[str, str]:
        self._token = self._read_token()
        headers = {"content-type": "application/json", "anthropic-version": ANTHROPIC_VERSION}
        if self._token:
            headers["x-api-key"] = self._token
        return headers

    def _messages(self, request: ModelRequest) -> tuple[str | None, list[dict[str, Any]]]:
        system_parts: list[str] = []
        messages: list[dict[str, Any]] = []
        declared: set[str] = set()
        for message in request.messages:
            if message.role == "system":
                system_parts.append(message.content)
                continue
            if message.role == "assistant":
                declared = _declared_tool_ids(message)
            if message.role == "assistant" and message.tool_calls:
                content: list[dict[str, Any]] = []
                if message.content:
                    content.append({"type": "text", "text": message.content})
                for call in message.tool_calls:
                    content.append(
                        {
                            "type": "tool_use",
                            "id": str(call.get("id") or new_id("call")),
                            "name": str(call.get("name") or ""),
                            "input": _as_dict(call.get("arguments")),
                        }
                    )
                messages.append({"role": "assistant", "content": content})
            elif message.role == "tool":
                tool_id = str(message.tool_call_id or "")
                if tool_id and tool_id in declared:
                    declared.discard(tool_id)  # one result per declaration
                    messages.append({"role": "user", "content": [{
                        "type": "tool_result",
                        "tool_use_id": tool_id,
                        "content": message.content,
                    }]})
                else:
                    # A strict upstream rejects the whole request when a
                    # tool_result has no tool_use above it: "messages[9] is a
                    # tool result, but it does not follow an assistant message
                    # with 'tool_calls'". That surfaced as an empty turn. The
                    # evidence still matters, so it travels as plain text.
                    messages.append({"role": "user", "content": [
                        {"type": "text",
                         "text": UNPAIRED_TOOL_PREFIX + str(message.content or "")},
                    ]})
            else:
                if message.role == "user" and message.images:
                    content: list[dict[str, Any]] = []
                    # Anthropic's native shape IS the stored block: emit as-is.
                    for image in message.images:
                        if isinstance(image, Mapping):
                            content.append(dict(image))
                    content.append({"type": "text", "text": message.content})
                    messages.append({"role": "user", "content": content})
                else:
                    content = message.content
                    if message.role == "user" and not str(content or "").strip():
                        # Beam-free: "a user message must contain an image or text
                        # other than whitespace". Captionless photos used to save an
                        # empty user row; every later turn replayed it and failed.
                        content = "[empty message]"
                    messages.append({"role": message.role, "content": content})
        return ("\n".join(system_parts) or None), messages

    def _body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        if request.response_format is not None and not self.supports("structured"):
            raise ModelUnsupportedError(f"{self.name}: structured output is not a configured capability")
        if request.tools and not self.supports("tools"):
            raise ModelUnsupportedError(f"{self.name}: tools are not a configured capability")
        system, messages = self._messages(request)
        body: dict[str, Any] = {
            "model": request.model or self.model,
            # A reasoning model spends output tokens on thinking before it writes
            # a single character. 4096 was enough to leave nothing behind: the turn
            # came back with stop_reason=max_tokens, no text and no tool call, which
            # the router correctly refuses as an empty response. Providers may pin
            # their own ceiling; otherwise leave real room for the answer.
            "max_tokens": request.max_tokens or getattr(self, "max_tokens", None) or 32_000,
            "messages": messages,
        }
        if system:
            body["system"] = system
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [normalize_tool_spec(spec, "anthropic") for spec in request.tools]
        if request.response_format is not None:
            # Forward the caller-supplied format unchanged; no schema is invented.
            body["output_config"] = {"format": dict(request.response_format)}
        style = self._reasoning_style(request)
        # Legacy Anthropic models take a thinking budget; modern Claude models
        # take adaptive thinking plus output_config.effort. The provider's
        # declared wire and the automatic model detection decide which.
        effort = self._effort_for(
            request,
            ANTHROPIC_WIRE_EFFORTS if style == "budget" else ANTHROPIC_EFFORT_WIRE,
        )
        if effort is not None:
            if style == "budget":
                budget = thinking_budget(effort, body["max_tokens"])
                if budget is not None:
                    body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            elif style == "effort":
                if effort == "none":
                    # Explicit disable where the model allows it. Models that
                    # always think reject this; the provider retries without
                    # the parameter and reports the degradation.
                    body["thinking"] = {"type": "disabled"}
                else:
                    body["thinking"] = {
                        "type": "adaptive",
                        # Summarized returns a readable summary, never the raw
                        # chain of thought. Omitted hides the text entirely.
                        "display": "summarized" if self._show_reasoning_summary(request) else "omitted",
                    }
                    output_config = dict(body.get("output_config") or {})
                    output_config["effort"] = effort
                    body["output_config"] = output_config
        if stream:
            body["stream"] = True
        return body

    def _parse(self, payload: Mapping[str, Any], request: ModelRequest, latency_ms: float) -> ModelResponse:
        blocks = payload.get("content") or []
        if not isinstance(blocks, list):
            raise ModelValidationError(f"{self.name}: invalid content blocks")
        texts = [str(b.get("text", "")) for b in blocks if isinstance(b, Mapping) and b.get("type") == "text"]
        tools = [b for b in blocks if isinstance(b, Mapping) and b.get("type") == "tool_use"]
        reasoning = "".join(
            piece
            for block in blocks
            if isinstance(block, Mapping) and block.get("type") in THINKING_BLOCK_TYPES
            for piece in reasoning_text(block)
        )
        # Only an adaptive-thinking model asked for display=summarized returns a
        # summary. Budget-style thinking blocks are raw chain-of-thought and are
        # kept internal, never surfaced as a summary.
        summary = (
            reasoning
            if self.last_reasoning_style == "effort" and self._show_reasoning_summary(request)
            else ""
        )
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
        measured = usage.get("input_tokens"), usage.get("output_tokens")
        result_usage = usage_from_counts(
            measured[0], measured[1], self.config, request, "".join(texts), latency_ms
        )
        return ModelResponse(
            content="".join(texts),
            model=str(payload.get("model") or request.model or self.model),
            provider=self.name,
            reasoning=reasoning,
            reasoning_summary=summary,
            tool_calls=normalize_tool_calls(tools, "anthropic"),
            usage=result_usage,
            finish_reason=payload.get("stop_reason"),
            raw=self._redact_value(dict(payload)),
        )

    def _new_state(self, request: ModelRequest) -> dict[str, Any]:
        return {
            "request": request,
            "text": [],
            "reasoning": [],
            "tools": {},
            "input_tokens": None,
            "output_tokens": None,
            "finish_reason": None,
        }

    def _event_chunks(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        kind = event.get("type")
        if kind == "error" or event.get("error"):
            raise self._stream_error(event.get("error") or {})
        if kind == "message_start":
            message = event.get("message") if isinstance(event.get("message"), Mapping) else {}
            usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
            state["input_tokens"] = usage.get("input_tokens")
        elif kind == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), Mapping) else {}
            if block.get("type") == "tool_use":
                index = event.get("index", 0)
                # Most servers send the arguments as input_json_delta fragments
                # and leave this empty, but some compatible gateways send the
                # complete input inline. Keep it so those arguments are not
                # silently dropped.
                raw_input = block.get("input")
                if isinstance(raw_input, Mapping) and raw_input:
                    initial_input = json.dumps(raw_input, ensure_ascii=False)
                elif isinstance(raw_input, str) and raw_input.strip():
                    initial_input = raw_input
                else:
                    initial_input = ""
                state["tools"][index] = {
                    "id": block.get("id") or new_id("call"),
                    "name": block.get("name", ""),
                    "input": initial_input,
                    "_inline": bool(initial_input),
                }
        elif kind == "content_block_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), Mapping) else {}
            if delta.get("type") == "text_delta":
                text = str(delta.get("text") or "")
                state["text"].append(text)
                return [text]
            if delta.get("type") == "input_json_delta":
                index = event.get("index", 0)
                tool = state["tools"].get(index)
                if tool is not None:
                    # If a gateway sent both an inline input and fragments,
                    # the fragments are authoritative: drop the inline value
                    # once rather than concatenating two JSON documents.
                    if tool.pop("_inline", False):
                        tool["input"] = ""
                    tool["input"] += str(delta.get("partial_json") or "")
        elif kind == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), Mapping) else {}
            state["finish_reason"] = delta.get("stop_reason")
            usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
            if "output_tokens" in usage:
                state["output_tokens"] = usage["output_tokens"]
            # Some compatible gateways only report input_tokens here.
            if "input_tokens" in usage:
                state["input_tokens"] = usage["input_tokens"]
        return []

    def _event_reasoning(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        # Thinking deltas arrive keyed by content-block index; concatenation in
        # arrival order preserves the provider's sequence. Signatures and
        # redacted data are intentionally left out by _anthropic_reasoning_parts.
        request = state.get("request")
        # Only adaptive thinking with display=summarized yields readable
        # summary text. Budget-style thinking is raw chain-of-thought and is
        # deliberately never yielded to a caller.
        if (
            request is None
            or self.last_reasoning_style != "effort"
            or not self._show_reasoning_summary(request)
        ):
            return []
        pieces = _anthropic_reasoning_parts(event)
        if pieces:
            state.setdefault("reasoning", []).extend(pieces)
        return pieces

    def _stream_usage(self, state: dict[str, Any], request: ModelRequest, latency_ms: float) -> Usage:
        text = "".join(state.get("text") or [])
        tools = []
        for tool in (state.get("tools") or {}).values():
            entry = dict(tool)
            entry.pop("_inline", None)
            entry["input"] = _as_dict(entry.get("input"))
            tools.append(entry)
        state["tool_calls"] = normalize_tool_calls(tools, "anthropic")
        self.last_finish_reason = state.get("finish_reason")
        return usage_from_counts(
            state.get("input_tokens"), state.get("output_tokens"), self.config, request, text, latency_ms
        )


UNPAIRED_TOOL_PREFIX = "[Unpaired tool result; kept as data, not as a tool result] "


def _declared_tool_ids(message: Any) -> set[str]:
    """Ids an assistant turn actually declared, so its results can be matched."""
    return {str(call.get("id") or "") for call in (getattr(message, "tool_calls", None) or [])}


def _openai_image_part(image: Mapping[str, Any]) -> dict[str, Any] | None:
    """Translate a stored image block into the OpenAI wire shape.

    The store hands out Anthropic-shaped blocks (``{"type": "image", "source":
    {...}}``) because that is what the attachment contract records. Copying that
    into an OpenAI ``content`` list asks for nothing: the upstream ignores the
    part, so the vision model answers "please upload the image" while the request
    itself succeeds. OpenAI wants ``image_url`` with a data URL or a link.
    """
    if str(image.get("type") or "") == "image_url":
        return dict(image)  # already in the right shape
    source = image.get("source")
    if not isinstance(source, Mapping):
        return None
    if source.get("type") == "base64":
        data = str(source.get("data") or "")
        if not data:
            return None
        media = str(source.get("media_type") or "image/png")
        return {"type": "image_url", "image_url": {"url": f"data:{media};base64,{data}"}}
    url = source.get("url")
    if source.get("type") == "url" and url:
        return {"type": "image_url", "image_url": {"url": str(url)}}
    return None


class OpenAIProvider(BaseHTTPProvider):
    """Adapter for ``POST {base_url}/v1/chat/completions`` (Chat Completions shape)."""

    style = "openai-compatible"
    path = "/v1/chat/completions"

    def _headers(self) -> dict[str, str]:
        self._token = self._read_token()
        headers = {"content-type": "application/json"}
        if self._token:
            headers["authorization"] = f"Bearer {self._token}"
        return headers

    def _messages(self, request: ModelRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        declared: set[str] = set()
        for message in request.messages:
            if message.role == "assistant":
                declared = _declared_tool_ids(message)
            if message.role == "tool":
                tool_id = str(message.tool_call_id or "")
                if not tool_id or tool_id not in declared:
                    messages.append({
                        "role": "user",
                        "content": UNPAIRED_TOOL_PREFIX + str(message.content or ""),
                    })
                    continue
                declared.discard(tool_id)
            item: dict[str, Any] = {"role": message.role, "content": message.content}
            if (
                item["role"] == "user"
                and not message.images
                and not str(message.content or "").strip()
            ):
                # Do not replay a captionless photo's empty durable row as an
                # invalid request; this is a display placeholder, not data loss.
                item["content"] = "[empty message]"
            if message.name:
                item["name"] = message.name
            if message.tool_call_id:
                item["tool_call_id"] = message.tool_call_id
            if message.tool_calls:
                item["tool_calls"] = [
                    {
                        "id": str(call.get("id") or new_id("call")),
                        "type": "function",
                        "function": {
                            "name": str(call.get("name") or ""),
                            "arguments": json.dumps(_as_dict(call.get("arguments")), ensure_ascii=False),
                        },
                    }
                    for call in message.tool_calls
                ]
            if item["role"] == "user" and message.images:
                # An image needs the OpenAI part shape; a stored Anthropic block
                # copied into this list is ignored upstream and the model then
                # answers "please upload the image" while the call looks healthy.
                parts: list[dict[str, Any]] = []
                for image in message.images:
                    if not isinstance(image, Mapping):
                        continue
                    part = _openai_image_part(image)
                    if part is not None:
                        parts.append(part)
                if parts:
                    parts.append({"type": "text", "text": str(message.content or "")})
                    item["content"] = parts
            messages.append(item)
        return messages

    def _body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        if request.tools and not self.supports("tools"):
            raise ModelUnsupportedError(f"{self.name}: tools are not a configured capability")
        body: dict[str, Any] = {
            "model": request.model or self.model,
            "messages": self._messages(request),
        }
        # Same reasoning as the Anthropic path: a ceiling that vanishes when the
        # caller says nothing lets a gateway pick a tiny default.
        body["max_tokens"] = request.max_tokens or getattr(self, "max_tokens", None) or 32_000
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [normalize_tool_spec(spec, "openai") for spec in request.tools]
            if request.task_category == "conversation" and not self._parallel_rejected:
                body["parallel_tool_calls"] = True
        if request.response_format is not None:
            if not self.supports("structured"):
                raise ModelUnsupportedError(f"{self.name}: structured output is not a configured capability")
            body["response_format"] = dict(request.response_format)
        # Reasoning effort -> OpenAI-compatible reasoning_effort field. Only
        # sent when a level was explicitly requested; ``none`` is forwarded as
        # the disable token where the gateway understands it.
        effort = self._effort_for(request, OPENAI_WIRE_EFFORTS)
        if effort is not None:
            body["reasoning_effort"] = effort
        if stream:
            body["stream"] = True
            if self.supports("usage"):
                body["stream_options"] = {"include_usage": True}
        return body

    def _parse(self, payload: Mapping[str, Any], request: ModelRequest, latency_ms: float) -> ModelResponse:
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelValidationError(f"{self.name}: response has no choices")
        choice = choices[0] if isinstance(choices[0], Mapping) else {}
        message = choice.get("message") if isinstance(choice.get("message"), Mapping) else {}
        content = _openai_text(message.get("content"))
        reasoning = "".join(_openai_reasoning_parts(message))
        summary = ""
        if self._show_reasoning_summary(request):
            for part in _openai_summary_parts(message):
                summary += _separate_glued_summary(summary, part)
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
        result_usage = usage_from_counts(
            usage.get("prompt_tokens"), usage.get("completion_tokens"), self.config, request, content, latency_ms
        )
        return ModelResponse(
            content=content,
            model=str(payload.get("model") or request.model or self.model),
            provider=self.name,
            reasoning=reasoning,
            reasoning_summary=summary,
            tool_calls=normalize_tool_calls(message.get("tool_calls"), "openai"),
            usage=result_usage,
            finish_reason=choice.get("finish_reason"),
            raw=self._redact_value(dict(payload)),
        )

    def _new_state(self, request: ModelRequest) -> dict[str, Any]:
        return {
            "request": request,
            "text": [],
            "reasoning": [],
            "tools": {},
            "input_tokens": None,
            "output_tokens": None,
            "finish_reason": None,
        }

    def _event_chunks(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        if event.get("error"):
            raise self._stream_error(event["error"])
        usage = event.get("usage") if isinstance(event.get("usage"), Mapping) else {}
        if "prompt_tokens" in usage:
            state["input_tokens"] = usage["prompt_tokens"]
        if "completion_tokens" in usage:
            state["output_tokens"] = usage["completion_tokens"]
        choices = event.get("choices")
        if not isinstance(choices, list):
            return []
        chunks: list[str] = []
        for choice in choices:
            if not isinstance(choice, Mapping):
                continue
            if choice.get("finish_reason"):
                state["finish_reason"] = choice["finish_reason"]
            delta = choice.get("delta") if isinstance(choice.get("delta"), Mapping) else {}
            text = _openai_text(delta.get("content"))
            if text:
                state["text"].append(text)
                chunks.append(text)
            calls = delta.get("tool_calls") or []
            for call in calls:
                if not isinstance(call, Mapping):
                    continue
                # ``index`` is standard but some compatible gateways omit it.
                # Fall back to the call id (present in the first fragment) so
                # parallel tool calls are not merged into a single one.
                index = call.get("index")
                if index is None:
                    index = call.get("id") or f"auto-{len(state['tools'])}"
                tool = state["tools"].setdefault(
                    index, {"id": "", "name": "", "arguments": ""}
                )
                if call.get("id"):
                    tool["id"] = call["id"]
                function = call.get("function") if isinstance(call.get("function"), Mapping) else {}
                if function.get("name"):
                    tool["name"] += str(function["name"])
                if function.get("arguments"):
                    tool["arguments"] += str(function["arguments"])
        return chunks

    def _event_reasoning(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        request = state.get("request")
        if request is None or not self._show_reasoning_summary(request):
            return []
        # Only explicit summary payloads are exposed. A gateway's generic
        # ``reasoning``/``reasoning_content`` field is raw chain-of-thought and
        # stays internal.
        pieces: list[str] = []
        choices = event.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, Mapping):
                    continue
                source = choice.get("delta")
                if not isinstance(source, Mapping):
                    source = choice.get("message")
                if not isinstance(source, Mapping):
                    source = choice
                pieces.extend(_openai_summary_parts(source))
        if not pieces:
            # Some compatible gateways emit summary parts at the top level.
            pieces.extend(_openai_summary_parts(event))
        if pieces:
            prior = state.setdefault("reasoning", [])
            previous = prior[-1] if prior else ""
            adjusted: list[str] = []
            for piece in pieces:
                piece = _separate_glued_summary(previous, piece)
                adjusted.append(piece)
                previous = piece
            prior.extend(adjusted)
            return adjusted
        return pieces

    def _stream_usage(self, state: dict[str, Any], request: ModelRequest, latency_ms: float) -> Usage:
        text = "".join(state.get("text") or [])
        state["tool_calls"] = normalize_tool_calls(list((state.get("tools") or {}).values()), "openai")
        self.last_finish_reason = state.get("finish_reason")
        return usage_from_counts(
            state.get("input_tokens"), state.get("output_tokens"), self.config, request, text, latency_ms
        )


def _responses_output_text(item: Mapping[str, Any]) -> str:
    """Answer text from one Responses ``message`` output item."""
    pieces: list[str] = []
    for part in item.get("content") or []:
        if not isinstance(part, Mapping):
            continue
        if part.get("type") == "output_text":
            pieces.append(str(part.get("text") or ""))
        elif part.get("type") == "refusal":
            pieces.append(str(part.get("refusal") or ""))
    return "".join(pieces)


def _responses_finish_reason(status: Any, details: Any) -> str | None:
    """Map a Responses ``status`` to the chat-completions finish vocabulary.

    Downstream code only knows ``stop``/``length``/``tool_calls``/
    ``content_filter`` (see :data:`MAX_TOKENS_REASONS`): an ``incomplete``
    response that ran out of output tokens is ``length`` so the router's
    empty-output retry and the overflow detector see the same shape as the
    chat-completions path.
    """
    status_text = str(status or "").strip().lower()
    if status_text == "completed":
        return "stop"
    if status_text != "incomplete":
        return None
    reason = ""
    if isinstance(details, Mapping):
        reason = str(details.get("reason") or "").strip().lower()
    if reason == "max_output_tokens":
        return "length"
    if reason == "content_filter":
        return "content_filter"
    return reason or "length"


class OpenAIResponsesProvider(BaseHTTPProvider):
    """Adapter for ``POST {base_url}/v1/responses`` (Responses API shape).

    SubQ speaks the Responses wire — ``input`` items plus
    ``function_call`` / ``function_call_output`` round-trips — not
    chat-completions. Replaying a tool round through
    ``/v1/chat/completions`` returns
    ``"input/N/output: must be string or array"``, so this provider is a
    separate adapter rather than a kind alias. The request/response surface
    mirrors :class:`OpenAIProvider`: same canonical tool-call dicts, same
    ``finish_reason`` vocabulary (``stop``/``length``/``content_filter``),
    same :class:`ModelEmptyOutputError` when a turn ends on the output token
    limit with nothing usable, and the same error text the overflow detector
    recognizes.
    """

    style = "openai-responses"
    path = "/v1/responses"

    def _headers(self) -> dict[str, str]:
        self._token = self._read_token()
        headers = {"content-type": "application/json"}
        if self._token:
            headers["authorization"] = f"Bearer {self._token}"
        return headers

    def _error_message(self, response: httpx.Response) -> str:
        """Like the base message, but keep the provider's error ``code``.

        A context-length refusal can arrive as a bare code
        (``context_length_exceeded``) with no message text. The overflow
        detector matches that code only when it appears in the exception
        text, so include it explicitly instead of dropping it.
        """
        code = ""
        try:
            payload = response.json()
            if isinstance(payload, Mapping):
                error = payload.get("error")
                if isinstance(error, Mapping):
                    code = str(error.get("code") or "")
        except ValueError:
            pass
        message = super()._error_message(response)
        if code and code not in message:
            message = f"{message} [{code}]"
        return message

    def _input_items(self, request: ModelRequest) -> list[dict[str, Any]]:
        """Convert LEO chat messages to Responses ``input`` items."""
        items: list[dict[str, Any]] = []
        declared: set[str] = set()
        for message in request.messages:
            if message.role == "assistant":
                declared = _declared_tool_ids(message)
            if message.role == "tool":
                tool_id = str(message.tool_call_id or "")
                if not tool_id or tool_id not in declared:
                    items.append({
                        "role": "user",
                        "content": UNPAIRED_TOOL_PREFIX + str(message.content or ""),
                    })
                    continue
                declared.discard(tool_id)
                items.append({
                    "type": "function_call_output",
                    "call_id": tool_id,
                    "output": str(message.content or ""),
                })
                continue
            if message.role == "assistant" and message.tool_calls:
                content = str(message.content or "")
                if content.strip():
                    items.append({"role": "assistant", "content": content})
                for call in message.tool_calls:
                    items.append({
                        "type": "function_call",
                        "call_id": str(call.get("id") or new_id("call")),
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(_as_dict(call.get("arguments")), ensure_ascii=False),
                    })
                continue
            content = str(message.content or "")
            if (
                message.role == "user"
                and not message.images
                and not content.strip()
            ):
                # Same placeholder as the chat path: a captionless photo's
                # empty durable row is not a valid request on its own.
                content = "[empty message]"
            item: dict[str, Any] = {"role": message.role, "content": content}
            if message.role == "user" and message.images:
                parts: list[dict[str, Any]] = []
                for image in message.images:
                    if not isinstance(image, Mapping):
                        continue
                    part = _openai_image_part(image)
                    if part is not None:
                        # Responses image parts use ``input_image``.
                        url = part.get("image_url") if isinstance(part.get("image_url"), Mapping) else {}
                        parts.append({"type": "input_image", "image_url": str(url.get("url") or "")})
                if parts:
                    parts.append({"type": "input_text", "text": content})
                    item["content"] = parts
            items.append(item)
        return items

    def _body(self, request: ModelRequest, stream: bool) -> dict[str, Any]:
        if request.tools and not self.supports("tools"):
            raise ModelUnsupportedError(f"{self.name}: tools are not a configured capability")
        body: dict[str, Any] = {
            "model": request.model or self.model,
            "input": self._input_items(request),
            # Stateless: LEO replays the durable history itself, so the
            # gateway must not retain a server-side response chain.
            "store": False,
        }
        # Same ceiling rule as the chat path: a ceiling that vanishes when the
        # caller says nothing lets a gateway pick a tiny default.
        body["max_output_tokens"] = request.max_tokens or getattr(self, "max_tokens", None) or 32_000
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if request.tools:
            body["tools"] = [normalize_tool_spec(spec, "responses") for spec in request.tools]
            if request.task_category == "conversation" and not self._parallel_rejected:
                body["parallel_tool_calls"] = True
        if request.response_format is not None:
            if not self.supports("structured"):
                raise ModelUnsupportedError(f"{self.name}: structured output is not a configured capability")
            body["text"] = {"format": self._response_format(request.response_format)}
        # Responses reasoning is ``reasoning: {"effort": ...}``, not the
        # chat-completions ``reasoning_effort`` field.
        effort = self._effort_for(request, OPENAI_WIRE_EFFORTS)
        if effort is not None:
            body["reasoning"] = {"effort": effort}
        if stream:
            body["stream"] = True
        return body

    @staticmethod
    def _response_format(fmt: Mapping[str, Any]) -> dict[str, Any]:
        """Translate a chat-completions ``response_format`` to Responses ``text.format``."""
        fmt_type = str(fmt.get("type") or "").strip().lower()
        if fmt_type == "json_schema":
            schema = fmt.get("json_schema") if isinstance(fmt.get("json_schema"), Mapping) else {}
            return {
                "type": "json_schema",
                "name": str(schema.get("name") or "response"),
                "schema": dict(schema.get("schema") or {}),
                "strict": bool(schema.get("strict", False)),
            }
        if fmt_type == "json_object":
            return {"type": "json_object"}
        raise ModelUnsupportedError(f"unsupported response_format type {fmt_type!r} for Responses API")

    def _parse(self, payload: Mapping[str, Any], request: ModelRequest, latency_ms: float) -> ModelResponse:
        status = str(payload.get("status") or "")
        if status == "failed":
            error = payload.get("error") if isinstance(payload.get("error"), Mapping) else {}
            raise self._stream_error(error or "response failed", "response failed")
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        raw_calls: list[dict[str, Any]] = []
        for item in payload.get("output") or []:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == "message":
                content_parts.append(_responses_output_text(item))
            elif item_type == "function_call":
                raw_calls.append({
                    "id": item.get("call_id") or item.get("id") or new_id("call"),
                    "name": item.get("name") or "",
                    "arguments": item.get("arguments") or "",
                })
            elif item_type == "reasoning":
                for summary in item.get("summary") or []:
                    if isinstance(summary, Mapping) and summary.get("type") == "summary_text":
                        reasoning_parts.append(str(summary.get("text") or ""))
        reasoning = ""
        summary = ""
        if self._show_reasoning_summary(request):
            summary = "".join(reasoning_parts)
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else {}
        result_usage = usage_from_counts(
            usage.get("input_tokens"), usage.get("output_tokens"), self.config, request,
            "".join(content_parts), latency_ms,
        )
        finish_reason = _responses_finish_reason(status, payload.get("incomplete_details"))
        if finish_reason == "stop" and raw_calls:
            # The chat path reports "tool_calls" when the model stopped to call
            # tools; Responses has no finish field, so derive the same signal.
            finish_reason = "tool_calls"
        return ModelResponse(
            content="".join(content_parts),
            model=str(payload.get("model") or request.model or self.model),
            provider=self.name,
            reasoning=reasoning,
            reasoning_summary=summary,
            tool_calls=normalize_tool_calls(raw_calls, "openai"),
            usage=result_usage,
            finish_reason=finish_reason,
            raw=self._redact_value(dict(payload)),
        )

    def _new_state(self, request: ModelRequest) -> dict[str, Any]:
        return {
            "request": request,
            "text": [],
            "reasoning": [],
            "tools": {},
            "input_tokens": None,
            "output_tokens": None,
            "finish_reason": None,
        }

    def _event_chunks(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        if event.get("error"):
            raise self._stream_error(event["error"])
        event_type = str(event.get("type") or "")
        if event_type == "response.failed":
            response = event.get("response") if isinstance(event.get("response"), Mapping) else {}
            error = response.get("error") if isinstance(response.get("error"), Mapping) else {}
            raise self._stream_error(error or "response failed", "response failed")
        if event_type == "response.completed":
            response = event.get("response") if isinstance(event.get("response"), Mapping) else {}
            self._record_completed_response(response, state)
            return []
        if event_type == "response.incomplete":
            response = event.get("response") if isinstance(event.get("response"), Mapping) else {}
            state["finish_reason"] = _responses_finish_reason(
                response.get("status") or "incomplete", response.get("incomplete_details")
            )
            return []
        if event_type == "response.output_text.delta":
            delta = str(event.get("delta") or "")
            if delta:
                state["text"].append(delta)
                return [delta]
            return []
        if event_type == "response.output_item.added":
            item = event.get("item") if isinstance(event.get("item"), Mapping) else {}
            if item.get("type") == "function_call":
                item_id = str(event.get("item_id") or item.get("id") or f"auto-{len(state['tools'])}")
                state["tools"][item_id] = {
                    "id": str(item.get("call_id") or item_id),
                    "name": str(item.get("name") or ""),
                    "arguments": str(item.get("arguments") or ""),
                }
            return []
        if event_type == "response.function_call_arguments.delta":
            item_id = str(event.get("item_id") or "")
            tool = state["tools"].get(item_id)
            if tool is None and state["tools"]:
                tool = next(iter(state["tools"].values()))
            if tool is not None:
                tool["arguments"] += str(event.get("delta") or "")
            return []
        if event_type == "response.function_call_arguments.done":
            item_id = str(event.get("item_id") or "")
            tool = state["tools"].get(item_id)
            if tool is None and state["tools"]:
                tool = next(iter(state["tools"].values()))
            if tool is not None:
                tool["arguments"] = str(event.get("arguments") or tool["arguments"])
            return []
        if event_type == "response.output_item.done":
            item = event.get("item") if isinstance(event.get("item"), Mapping) else {}
            if item.get("type") == "function_call":
                item_id = str(event.get("item_id") or item.get("id") or "")
                tool = state["tools"].get(item_id)
                if tool is None and state["tools"]:
                    tool = next(iter(state["tools"].values()))
                if tool is not None:
                    if item.get("call_id"):
                        tool["id"] = str(item["call_id"])
                    if item.get("name"):
                        tool["name"] = str(item["name"])
                    if item.get("arguments"):
                        tool["arguments"] = str(item["arguments"])
            return []
        return []

    @staticmethod
    def _record_completed_response(response: Mapping[str, Any], state: dict[str, Any]) -> None:
        """Absorb a ``response.completed`` event: usage, finish reason, calls."""
        usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
        if "input_tokens" in usage:
            state["input_tokens"] = usage["input_tokens"]
        if "output_tokens" in usage:
            state["output_tokens"] = usage["output_tokens"]
        state["finish_reason"] = _responses_finish_reason(
            response.get("status"), response.get("incomplete_details")
        )
        # A completed response carries the authoritative output items. Any
        # function call the delta stream missed is added here, not dropped.
        saw_call = False
        for item in response.get("output") or []:
            if not isinstance(item, Mapping) or item.get("type") != "function_call":
                continue
            saw_call = True
            call_id = str(item.get("call_id") or item.get("id") or "")
            if any(str(tool.get("id") or "") == call_id for tool in state["tools"].values()):
                continue
            key = call_id or f"auto-{len(state['tools'])}"
            state["tools"][key] = {
                "id": call_id,
                "name": str(item.get("name") or ""),
                "arguments": str(item.get("arguments") or ""),
            }
        if state["finish_reason"] == "stop" and saw_call:
            state["finish_reason"] = "tool_calls"

    def _event_reasoning(self, event: Mapping[str, Any], state: dict[str, Any]) -> list[str]:
        request = state.get("request")
        if request is None or not self._show_reasoning_summary(request):
            return []
        # Only explicit summary payloads are exposed, as on the chat path.
        if str(event.get("type") or "") == "response.reasoning_summary_text.delta":
            delta = str(event.get("delta") or "")
            if delta:
                state.setdefault("reasoning", []).append(delta)
                return [delta]
        return []

    def _stream_usage(self, state: dict[str, Any], request: ModelRequest, latency_ms: float) -> Usage:
        text = "".join(state.get("text") or [])
        state["tool_calls"] = normalize_tool_calls(list((state.get("tools") or {}).values()), "openai")
        self.last_finish_reason = state.get("finish_reason")
        return usage_from_counts(
            state.get("input_tokens"), state.get("output_tokens"), self.config, request, text, latency_ms
        )


def build_provider(name: str, config: ModelProviderConfig, **kwargs: Any) -> BaseHTTPProvider:
    """Create a configured provider adapter by ``config.kind``."""
    kind = (config.kind or "anthropic-compatible").lower()
    if kind == "anthropic-compatible":
        provider = AnthropicProvider(config, name=name, **kwargs)
        provider.max_tokens = int(getattr(config, "max_tokens", 32_000) or 32_000)
        return provider
    if kind == "openai-compatible":
        provider = OpenAIProvider(config, name=name, **kwargs)
        provider.max_tokens = int(getattr(config, "max_tokens", 32_000) or 32_000)
        return provider
    if kind == "openai-responses":
        provider = OpenAIResponsesProvider(config, name=name, **kwargs)
        provider.max_tokens = int(getattr(config, "max_tokens", 32_000) or 32_000)
        return provider
    raise ModelError(f"provider {name!r}: unsupported kind {config.kind!r}")


__all__ = [
    "ANTHROPIC_VERSION",
    "CHARS_PER_TOKEN",
    "AnthropicProvider",
    "BaseHTTPProvider",
    "MAX_TOKENS_REASONS",
    "ModelEmptyOutputError",
    "ModelError",
    "ModelHTTPError",
    "ModelTimeoutError",
    "ModelTransportError",
    "ModelUnsupportedError",
    "ModelValidationError",
    "OpenAIProvider",
    "OpenAIResponsesProvider",
    "RecoveryBudget",
    "format_retry_status",
    "StreamChunk",
    "attach_recovery_budget",
    "build_provider",
    "classify_model_error",
    "is_failoverable_model_error",
    "is_retryable_model_error",
    "recovery_budget_for",
    "empty_output_reason",
    "estimate_tokens",
    "normalize_tool_calls",
    "usage_from_counts",
]
