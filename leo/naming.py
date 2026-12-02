"""Human-readable names for identifiers LEO shows a person.

Schedule names, skill ids and card subjects are storage keys: ``pr-157-ci-check``,
``pakistan-news-10am``, ``approval_friction_analysis``. Reading them back in a
chat line or a card title looks like a config dump, so every surface that shows
one to the operator renders this form instead.

Rules: split on underscores, hyphens and whitespace; capitalise each word; keep
well-known acronyms upper-case (``pr`` -> ``PR``); leave tokens that already
carry digits and mixed case alone (``10am``, ``K2.7``). Dots are preserved
because a version number (``k2.7``) is not a word boundary.
"""

from __future__ import annotations

import re

#: Short words that read as noise in lower case. Deliberately small: an
#: over-eager list turns every short word into shouting.
ACRONYMS = frozenset(
    {
        "ai", "api", "aws", "ci", "cli", "cpu", "db", "dns", "gpu", "http",
        "https", "id", "ip", "json", "llm", "mcp", "os", "pdf", "pkt", "pr",
        "ram", "sql", "ssh", "tts", "ui", "url", "utc", "vps", "xml", "yaml",
    }
)

_SPLIT = re.compile(r"[_\-\s]+")
#: A token that is already mixed-case or number-bearing is left as typed.
_VERBATIM = re.compile(r"[A-Z]|\d")


def display_name(name: str) -> str:
    """Title form of an identifier, or "" for empty input."""
    words = [word for word in _SPLIT.split(str(name or "").strip()) if word]
    rendered: list[str] = []
    for word in words:
        if word.lower() in ACRONYMS:
            rendered.append(word.upper())
        elif _VERBATIM.search(word):
            # ``10am`` keeps its shape; ``k2.7`` keeps its dots.
            rendered.append(word[:1].upper() + word[1:] if word[:1].islower() else word)
        else:
            rendered.append(word[:1].upper() + word[1:])
    return " ".join(rendered)


__all__ = ["display_name", "ACRONYMS"]
