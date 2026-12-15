"""Replay-time tool-output pruning (issue 193, Phase 1).

A conversation stores every tool result as a full ``messages`` row, and replay
sent all of it back to the model: measured on the live database, tool output was
~97% of replayed context. Auto-compaction is the only brake and it fires at 90%
of the window, so ~720k tokens of mostly tool output piled up behind the last
boundary without ever compacting.

**This layer only hard-clears.** Soft-trimming is already owned by
``ContextOptimizer._trim_tool_output``, which truncates every tool result over
``context.tool_output_chars`` (2,000 by default) on the same request that
carries this history. A second head/tail trimmer here would be re-truncated
immediately and its marker would never reach the model, so duplicating it would
add config surface and a false promise.

What hard-clear adds that the optimizer cannot:

* it replaces an old result with a ~90-char placeholder, not a 2,000-char
  truncated body — roughly 1,910 more characters saved per old result;
* it touches only ``content``, so the message *shape* survives. The optimizer's
  ``_fit`` evicts whole groups under pressure, which can drop a user request or
  split a call from its result; clearing keeps every call paired.

Pruning trims what is *sent*, never what is *stored*: the transcript stays
byte-identical, and a replayed prompt can still be traced back to its rows.

Two refinements keep the saving while protecting legitimate context:

* **Hysteresis.** Clearing does not stop at the trigger, it continues to
  ``CLEAR_HYSTERESIS`` of it. Stopping exactly at the trigger re-arms on the
  next tool result, so every turn clears one more old result; the band lets one
  pass clear a batch and the following turns add recent output until the band
  fills again.
* **Evidence is not noise.** An old result that reports an error, a failed
  tool, or a pending approval request is kept verbatim even though it is old:
  the placeholder promises the full text is stored, but the model may still
  need the failure or the approval reason to act. Instructions and approvals
  already ride on ``user``/``assistant`` messages, which are never touched.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: Clearing starts once replayed text passes this share of the budget.
DEFAULT_CLEAR_AT_RATIO = 0.5
#: Once triggered, clearing continues to this share of the trigger threshold.
CLEAR_HYSTERESIS = 0.5
#: The newest N tool results are always kept whole.
DEFAULT_KEEP_RECENT_TOOLS = 6
#: Placeholder for a cleared result. Bracketed system note, not prose.
CLEARED_PLACEHOLDER = (
    "[tool output omitted from replay: older result, full text remains stored]"
)
#: Prefix ``_rows_to_messages`` uses when it demotes an orphaned tool result.
DEMOTED_TOOL_PREFIX = "[Unpaired tool result from earlier in the conversation; data only]"
#: Plain-text fallbacks for results that are not LEO's JSON ``ToolResult``.
EVIDENCE_MARKERS = (
    "error:",
    "traceback",
    "exception",
    "exit code",
    "permission denied",
)


@dataclass
class PruneStats:
    """What one pruning pass did, for the log and for tests."""

    cleared: int = 0
    chars_before: int = 0
    chars_after: int = 0
    budget: int = 0
    details: list[str] = field(default_factory=list)

    @property
    def saved(self) -> int:
        return max(0, self.chars_before - self.chars_after)

    def as_log(self) -> dict[str, Any]:
        return {
            "cleared": self.cleared,
            "chars_before": self.chars_before,
            "chars_after": self.chars_after,
            "saved": self.saved,
            "budget": self.budget,
        }


def _text(message: Any) -> str:
    return str(getattr(message, "content", "") or "")


def _is_evidence(message: Any) -> bool:
    """True when old output must survive: an error, a failure or an approval.

    LEO's own tool rows are JSON ``ToolResult`` payloads, so the precise signal
    is checked first (``error`` set, ``success`` false, or ``approval_required``).
    Plain-text output from older rows or foreign tools falls back to a small
    marker list. A false positive only keeps text that could have been cleared,
    which is the safe direction.
    """
    text = _text(message)
    if text.startswith(DEMOTED_TOOL_PREFIX):
        # A demoted orphan is still tool output; the prefix is presentation,
        # not part of the payload, so strip it before reading the evidence.
        text = text[len(DEMOTED_TOOL_PREFIX):].lstrip()
    if text.lstrip()[:1] in {"{", "["}:
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            if payload.get("error") or payload.get("approval_required"):
                return True
            if payload.get("success") is False:
                return True
    head = text[:500].lower()
    return any(marker in head for marker in EVIDENCE_MARKERS)


def _prunable_indices(messages: Sequence[Any]) -> list[int]:
    """Indices of tool output, including results demoted to user-role text.

    ``_rows_to_messages`` demotes a tool result whose call row fell outside the
    window into a ``user`` message prefixed with ``DEMOTED_TOOL_PREFIX``. That
    text is tool output too, so it must be clearable — otherwise a budget cut
    that lands inside a big tool group leaves the largest rows unpruned.
    """
    indices: list[int] = []
    for index, message in enumerate(messages):
        role = str(getattr(message, "role", ""))
        text = _text(message)
        if role == "tool":
            indices.append(index)
        elif role == "user" and text.startswith(DEMOTED_TOOL_PREFIX):
            indices.append(index)
    return indices


def prune_tool_output(
    messages: Iterable[Any],
    *,
    budget: int,
    clear_at_ratio: float = DEFAULT_CLEAR_AT_RATIO,
    keep_recent_tools: int = DEFAULT_KEEP_RECENT_TOOLS,
) -> tuple[list[Any], PruneStats]:
    """Return (pruned_messages, stats). Input objects are never mutated.

    ``messages`` is the replay list, oldest first. The returned list has the
    same length and order; only ``content`` of old tool output changes.
    """
    original = list(messages)
    stats = PruneStats(
        chars_before=sum(len(_text(message)) for message in original),
        budget=max(1, int(budget)),
    )

    if not original:
        stats.chars_after = 0
        return [], stats

    pruned: list[Any] = list(original)
    live_chars = stats.chars_before

    if clear_at_ratio >= 0 and live_chars > stats.budget * float(clear_at_ratio):
        indices = _prunable_indices(original)
        keep = set(indices[-keep_recent_tools:]) if keep_recent_tools > 0 else set()
        threshold = stats.budget * float(clear_at_ratio)
        target = threshold * CLEAR_HYSTERESIS
        for index in indices:
            if live_chars <= target:
                break
            if index in keep:
                continue
            message = pruned[index]
            text = _text(message)
            if text == CLEARED_PLACEHOLDER or not text.strip():
                continue
            if _is_evidence(message):
                stats.details.append(f"keep evidence row {index}")
                continue
            pruned[index] = message.model_copy(update={"content": CLEARED_PLACEHOLDER})
            # Incremental: recomputing the total per clear is O(n^2) on a
            # tool-heavy history, which is exactly the case this exists for.
            live_chars -= len(text) - len(CLEARED_PLACEHOLDER)
            stats.cleared += 1
            stats.details.append(f"clear row {index}")

    stats.chars_after = sum(len(_text(message)) for message in pruned)
    return pruned, stats


__all__ = [
    "prune_tool_output",
    "PruneStats",
    "CLEARED_PLACEHOLDER",
    "DEMOTED_TOOL_PREFIX",
    "CLEAR_HYSTERESIS",
    "DEFAULT_CLEAR_AT_RATIO",
    "DEFAULT_KEEP_RECENT_TOOLS",
]
