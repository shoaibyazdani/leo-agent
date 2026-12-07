"""Replay-time tool-output pruning (issue 193, Phase 1).

A conversation stores every tool result as a full ``messages`` row, and replay
sent all of it back to the model: measured on the live database, tool output was
~97% of replayed context. Auto-compaction is the only brake and it fires at 90%
of the window, so ~720k tokens of mostly tool output piled up behind the last
boundary without ever compacting.

Pruning trims what is *sent*, never what is *stored*: the transcript stays
byte-identical, and a replayed prompt can still be traced back to its rows.

Two layers, cheapest first:

* **soft-trim** — a single tool result larger than ``trim_chars`` keeps its head
  and tail with an explicit omitted marker between them. The marker is phrased
  as a system note in brackets, so a model cannot mistake it for content it
  should imitate.
* **hard-clear** — once the replayed text passes ``clear_at_ratio`` of the
  budget, the oldest tool results are replaced by a short placeholder, newest
  kept whole.

Invariants:

* a tool call row and its result rows are kept or cleared as a group, so a
  provider never sees an orphaned ``tool_call_id``;
* the newest ``keep_recent_tools`` results are never cleared;
* user/system text is never touched.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

#: A tool result longer than this is soft-trimmed to head + tail.
DEFAULT_TRIM_CHARS = 4_000
#: Head/tail kept from a trimmed result (OpenClaw uses 1,500 each).
DEFAULT_KEEP_HEAD = 1_500
DEFAULT_KEEP_TAIL = 1_500
#: Clearing starts once replayed text passes this share of the budget.
DEFAULT_CLEAR_AT_RATIO = 0.5
#: The newest N tool results are always kept whole.
DEFAULT_KEEP_RECENT_TOOLS = 6
#: Placeholder for a cleared result. Bracketed system note, not prose.
CLEARED_PLACEHOLDER = (
    "[tool output omitted from replay: older result, full text remains stored]"
)


def omitted_marker(removed: int) -> str:
    """The note placed where a trimmed middle was."""
    return f"[... {removed} characters omitted from replay; full text stored ...]"


@dataclass
class PruneStats:
    """What one pruning pass did, for the log and for tests."""

    trimmed: int = 0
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
            "trimmed": self.trimmed,
            "cleared": self.cleared,
            "chars_before": self.chars_before,
            "chars_after": self.chars_after,
            "saved": self.saved,
            "budget": self.budget,
        }


def _tool_indices(messages: Sequence[Any]) -> list[int]:
    return [i for i, message in enumerate(messages) if str(getattr(message, "role", "")) == "tool"]


def _text(message: Any) -> str:
    return str(getattr(message, "content", "") or "")


def soft_trim(text: str, *, trim_chars: int, head: int, tail: int) -> str | None:
    """Return the trimmed text, or None when it is already small enough."""
    if len(text) <= trim_chars:
        return None
    # A pathological head+tail that exceeds the original saves nothing.
    if head + tail >= len(text):
        return None
    removed = len(text) - head - tail
    return f"{text[:head]}\n{omitted_marker(removed)}\n{text[-tail:]}"


def prune_tool_output(
    messages: Iterable[Any],
    *,
    budget: int,
    trim_chars: int = DEFAULT_TRIM_CHARS,
    keep_head: int = DEFAULT_KEEP_HEAD,
    keep_tail: int = DEFAULT_KEEP_TAIL,
    clear_at_ratio: float = DEFAULT_CLEAR_AT_RATIO,
    keep_recent_tools: int = DEFAULT_KEEP_RECENT_TOOLS,
) -> tuple[list[Any], PruneStats]:
    """Return (pruned_messages, stats). Input objects are never mutated.

    ``messages`` is expected to be the replay list, oldest first. The returned
    list has the same length and the same order; only ``content`` changes.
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
    indices = _tool_indices(original)

    # --- soft trim, newest-first so the freshest large output is kept intact
    if trim_chars > 0:
        for index in reversed(indices):
            message = pruned[index]
            trimmed = soft_trim(
                _text(message), trim_chars=trim_chars, head=keep_head, tail=keep_tail,
            )
            if trimmed is None:
                continue
            pruned[index] = message.model_copy(update={"content": trimmed})
            stats.trimmed += 1
            stats.details.append(f"trim row {index}")

    # --- hard clear, oldest tool results first
    live_chars = sum(len(_text(message)) for message in pruned)
    if clear_at_ratio >= 0 and live_chars > stats.budget * float(clear_at_ratio):
        keep = set(indices[-keep_recent_tools:]) if keep_recent_tools > 0 else set()
        for index in indices:
            if live_chars <= stats.budget * float(clear_at_ratio):
                break
            if index in keep:
                continue
            message = pruned[index]
            text = _text(message)
            if text == CLEARED_PLACEHOLDER or not text.strip():
                continue
            pruned[index] = message.model_copy(update={"content": CLEARED_PLACEHOLDER})
            live_chars = sum(len(_text(item)) for item in pruned)
            stats.cleared += 1
            stats.details.append(f"clear row {index}")

    stats.chars_after = sum(len(_text(message)) for message in pruned)
    return pruned, stats


__all__ = [
    "prune_tool_output",
    "soft_trim",
    "omitted_marker",
    "PruneStats",
    "CLEARED_PLACEHOLDER",
    "DEFAULT_TRIM_CHARS",
    "DEFAULT_CLEAR_AT_RATIO",
    "DEFAULT_KEEP_RECENT_TOOLS",
]
