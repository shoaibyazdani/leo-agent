"""Incremental sanitizer for model answer text.

A provider's *text* channel is untrusted. Some models stream their own
chain-of-thought inline, wrapped in ``think`` tags or reasoning-channel
tokens, and some emit chat-template special tokens (sentence boundary
markers, role tags) as ordinary text. None of that is an answer, and LEO
must never deliver it to a user on any transport.

:class:`AnswerStreamSanitizer` is a small state machine fed one delta at a
time:

* a reasoning block is dropped entirely; while the block is open nothing is
  emitted, so an unterminated block never reaches the user;
* chat-template special tokens are dropped;
* a possibly-incomplete marker at the end of a chunk is held until the next
  chunk decides it, so a tag split across chunks is still recognized;
* empty output is dropped, so a stream of empty fragments produces nothing.

A bare ``<think>``/``<thinking>`` marker is ambiguous: it opens a block
(``...``) or it closes one whose opener the chat template already
consumed (``reasoning answer``). It is held until the text decides: a later
closer makes it an opener; the end of the stream makes it a closer, so the
answer after it is kept and the reasoning before it is dropped.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator

from ..contracts import StreamChunk

#: Longest ``<``-opened run kept while waiting for a marker's ``>``.
MAX_MARKER_CHARS = 96

_WS = r"\s*"
_BAR = r"[|｜]"
_GAP = r"[_▁\s]*"
_LT = rf"<{_WS}"
_GT = rf"{_WS}>"

_REASONING_TAG = r"(?:think|thinking|reasoning|thought|redacted_thinking|reasoning_summary)"

# ``<think>`` / ``<thinking>``: opener or closer, decided by what follows.
_AMBIGUOUS = re.compile(rf"{_LT}(?:think|thinking){_GT}", re.IGNORECASE)
# Unambiguously an opener.
_TAG_OPENER = re.compile(
    rf"{_LT}(?:reasoning|thought|redacted_thinking|reasoning_summary){_GT}",
    re.IGNORECASE,
)
# Unambiguously a closer.
_TAG_CLOSER = re.compile(rf"{_LT}/{_WS}{_REASONING_TAG}{_GT}", re.IGNORECASE)
_THOUGHT_OPEN = re.compile(
    rf"{_LT}{_BAR}{_WS}(?:"
    rf"begin{_GAP}of{_GAP}(?:thought|thinking)|start{_GAP}of{_GAP}thought|"
    rf"think(?:ing)?"
    rf"){_WS}{_BAR}{_GT}",
    re.IGNORECASE,
)
# The bare ``think`` token is only a closer when it is written as one
# (``<|/think|>`` or ``</|think|>``): ``<|think|>`` opens a block. The slash
# may sit on either side of the bar; gateways have emitted both spellings.
_THOUGHT_CLOSE = re.compile(
    rf"{_LT}(?:/{_WS})?{_BAR}(?:/{_WS})?{_WS}end{_GAP}of{_GAP}(?:thought|thinking){_WS}{_BAR}{_GT}"
    rf"|{_LT}{_WS}/{_WS}{_BAR}{_WS}think(?:ing)?{_WS}{_BAR}{_GT}"
    rf"|{_LT}{_WS}{_BAR}{_WS}/{_WS}think(?:ing)?{_WS}{_BAR}{_GT}",
    re.IGNORECASE,
)
# Chat-template plumbing that is never answer text.
_SENTENCE_BOUND = re.compile(
    rf"{_LT}{_BAR}{_WS}(?:begin|end){_GAP}of{_GAP}sentence{_WS}{_BAR}{_GT}",
    re.IGNORECASE,
)
_CHAT_TEMPLATE = re.compile(
    rf"{_LT}/?{_WS}{_BAR}{_WS}(?:"
    rf"im_start|im_end|eot_id|end_of_text|begin_of_text|"
    rf"start_header_id|end_header_id|end|begin"
    rf"){_WS}{_BAR}{_GT}",
    re.IGNORECASE,
)

_OPENER = "opener"
_AMBIGUOUS_KIND = "ambiguous"
_CLOSER = "closer"
_SPECIAL = "special"

_EXPLICIT_OPENERS = (_TAG_OPENER, _THOUGHT_OPEN)
_UNAMBIGUOUS_CLOSERS = (_TAG_CLOSER, _THOUGHT_CLOSE)
# While a block is open, the bare marker closes it too.
_OPEN_CLOSERS = (_TAG_CLOSER, _THOUGHT_CLOSE, _AMBIGUOUS)
_SPECIALS = (_SENTENCE_BOUND, _CHAT_TEMPLATE)


def _earliest(
    text: str, patterns: tuple[re.Pattern[str], ...], kind: str
) -> tuple[int, int, str] | None:
    """Earliest match of any pattern, longest match winning a tie."""
    found: tuple[int, int, str] | None = None
    for pattern in patterns:
        match = pattern.search(text)
        if match is None:
            continue
        start, end = match.start(), match.end()
        if found is None or start < found[0] or (start == found[0] and end > found[1]):
            found = (start, end, kind)
    return found


def _normalize_marker(text: str) -> str:
    """Fold the flexible parts of a marker (case, bars, spaces, separators).

    Chat templates spell the same token differently across models and
    gateways: ``<|begin_of_sentence|>``, ``< | begin__of__sentence | >`` and
    ``<｜begin▁of▁sentence｜>`` are one token. Removing case, whitespace and
    the separator variants makes them comparable as plain prefixes.
    """
    folded = str(text or "").lower()
    folded = folded.replace("｜", "|").replace("▁", "")
    return re.sub(r"[\s_]+", "", folded)


# Literal spellings of every marker the sanitizer knows. Used only to decide
# whether a trailing ``<``-run is the first half of a marker.
_MARKER_LITERALS = (
    " thinking", "</think>", "<thinking>", "</thinking>",
    "<reasoning>", "</reasoning>", "<thought>", "</thought>",
    "<redacted_thinking>", "</redacted_thinking>",
    "<reasoning_summary>", "</reasoning_summary>",
    "<|begin_of_sentence|>", "<|end_of_sentence|>",
    "<|begin▁of▁sentence|>", "<|end▁of▁sentence|>",
    "<|im_start|>", "<|im_end|>", "<|eot_id|>",
    "<|end_of_text|>", "<|begin_of_text|>",
    "<|start_header_id|>", "<|end_header_id|>",
    "<|think|>", "<|/think|>", "<|thinking|>",
    "<|begin_of_thought|>", "<|end_of_thought|>", "<|start_of_thought|>",
    "<|begin▁of▁thinking|>", "<|end▁of▁thinking|>",
)
_NORMALIZED_MARKERS = tuple(_normalize_marker(item) for item in _MARKER_LITERALS)


def _is_marker_prefix(text: str) -> bool:
    """Whether ``text`` could be the beginning of a known marker."""
    normalized = _normalize_marker(text)
    return bool(normalized) and normalized.startswith("<") and any(
        marker.startswith(normalized) for marker in _NORMALIZED_MARKERS
    )


def _hold_from_open_angle(text: str) -> str:
    """Suffix starting at an unterminated ``<`` run, so a split marker survives.

    Every marker starts with ``<`` and ends with ``>``, so text after the last
    ``<`` with no ``>`` after it may be the first half of a marker. Only a real
    marker prefix is held, and only up to the longest marker: a lone ``<`` in
    prose is released instead of swallowing the rest of the answer.
    """
    position = text.rfind("<")
    if position < 0 or ">" in text[position:]:
        return ""
    candidate = text[position:]
    if len(candidate) > MAX_MARKER_CHARS:
        return ""
    return candidate if _is_marker_prefix(candidate) else ""


class AnswerStreamSanitizer:
    """Drop reasoning blocks and special tokens from a streamed answer."""

    def __init__(self) -> None:
        self._buffer = ""
        self._in_think = False
        # A block opened by a bare marker: its opener may really have been a
        # closer. ``_held_prefix`` is the text before it, kept until then.
        self._ambiguous = False
        self._held_prefix = ""

    # -- public API ------------------------------------------------------
    def feed(self, text: str) -> str:
        """Consume one delta and return the text that may be shown now."""
        if text:
            self._buffer += str(text)
        return self._drain(final=False)

    def flush(self) -> str:
        """End of stream: release held answer text, drop an open think block."""
        return self._drain(final=True)

    # -- internals -------------------------------------------------------
    def _drain(self, *, final: bool) -> str:
        emitted: list[str] = []
        while self._buffer:
            if self._in_think:
                found = _earliest(self._buffer, _OPEN_CLOSERS, _CLOSER)
                if found is None:
                    if final and self._ambiguous:
                        # No closer ever came: the bare marker closed a block
                        # whose opener the template consumed. Keep the answer
                        # after it and drop the reasoning before it.
                        emitted.append(self._buffer)
                        self._held_prefix = ""
                        self._ambiguous = False
                        self._buffer = ""
                        self._in_think = False
                        break
                    # Never emit text that may be inside an open block. Keep
                    # only what could be the start of the closing marker.
                    self._buffer = "" if final else _hold_from_open_angle(self._buffer)
                    break
                start, end, _ = found
                self._buffer = self._buffer[end:]
                self._in_think = False
                if self._ambiguous:
                    # A closer followed: the bare marker really was an opener,
                    # so the text before it is answer text after all.
                    emitted.append(self._held_prefix)
                    self._held_prefix = ""
                    self._ambiguous = False
                continue

            found: tuple[int, int, str] | None = None
            for candidate in (
                _earliest(self._buffer, _UNAMBIGUOUS_CLOSERS, _CLOSER),
                _earliest(self._buffer, _EXPLICIT_OPENERS, _OPENER),
                _earliest(self._buffer, (_AMBIGUOUS,), _AMBIGUOUS_KIND),
                _earliest(self._buffer, _SPECIALS, _SPECIAL),
            ):
                if candidate is None:
                    continue
                if found is None or candidate[0] < found[0] or (
                    candidate[0] == found[0] and candidate[1] > found[1]
                ):
                    found = candidate

            if found is None:
                # Keep only a possibly-incomplete marker; everything else is
                # answer text and streams immediately.
                keep = _hold_from_open_angle(self._buffer)
                emitted.append(self._buffer[: len(self._buffer) - len(keep)])
                self._buffer = keep if not final else ""
                break

            start, end, kind = found
            if kind == _OPENER:
                emitted.append(self._buffer[:start])
                self._buffer = self._buffer[end:]
                self._in_think = True
            elif kind == _AMBIGUOUS_KIND:
                # Hold the prefix: it is answer text if a closer follows, or
                # reasoning if this marker was the orphaned closer.
                self._held_prefix += self._buffer[:start]
                self._buffer = self._buffer[end:]
                self._in_think = True
                self._ambiguous = True
            elif kind == _CLOSER:
                # A closer with no opener: everything before it is reasoning
                # that leaked into the text channel. Drop it. While streaming
                # only the unflushed remainder is affected; on the complete
                # text the whole leaked block goes.
                self._buffer = self._buffer[end:]
            else:
                emitted.append(self._buffer[:start])
                self._buffer = self._buffer[end:]

        return "".join(emitted)


def sanitize_answer_text(text: str) -> str:
    """Sanitize a complete answer string (same rules as the stream)."""
    sanitizer = AnswerStreamSanitizer()
    return sanitizer.feed(str(text or "")) + sanitizer.flush()


async def sanitize_stream(chunks: AsyncIterator[StreamChunk]) -> AsyncIterator[StreamChunk]:
    """Pass a typed model stream through, sanitizing its text channel.

    Reasoning chunks are untouched: they are a separate, opt-in channel that
    the app redacts and displays on its own. Only answer text is cleaned.
    """
    sanitizer = AnswerStreamSanitizer()
    async for chunk in chunks:
        kind = str(getattr(chunk, "kind", "text") or "text")
        if kind == "reset":
            # Discarded partial (reasoning/tool only): held sanitizer state
            # belongs to the dead attempt and must not leak into the retry.
            sanitizer = AnswerStreamSanitizer()
            yield chunk
            continue
        if kind in {"reasoning", "status"}:
            yield chunk
            continue
        visible = sanitizer.feed(str(getattr(chunk, "text", "") or ""))
        if visible:
            yield StreamChunk(kind="text", text=visible)
    trailing = sanitizer.flush()
    if trailing:
        yield StreamChunk(kind="text", text=trailing)


__all__ = [
    "AnswerStreamSanitizer",
    "sanitize_answer_text",
    "sanitize_stream",
]
