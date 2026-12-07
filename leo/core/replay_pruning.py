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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: Clearing starts once replayed text passes this share of the budget.
DEFAULT_CLEAR_AT_RATIO = 0.5
#: The newest N tool results are always kept whole.
DEFAULT_KEEP_RECENT_TOOLS = 6
#: Placeholder for a cleared result. Bracketed system note, not prose.
CLEARED_PLACEHOLDER = (
    "[tool output omitted from replay: older result, full text remains stored]"
)
#: Prefix ``_rows_to_messages`` uses when it demotes an orphaned tool result.
DEMOTED_TOOL_PREFIX = "[Unpaired tool result from earlier in the conversation; data only]"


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
        for index in indices:
            if live_chars <= threshold:
                break
            if index in keep:
                continue
            message = pruned[index]
            text = _text(message)
            if text == CLEARED_PLACEHOLDER or not text.strip():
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
    "DEFAULT_CLEAR_AT_RATIO",
    "DEFAULT_KEEP_RECENT_TOOLS",
]
