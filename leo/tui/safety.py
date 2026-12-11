"""Terminal-safe display text.

Anything a model, a tool, a transcript file or a remote channel produced is
display data, never terminal control. Rich renders a ``Text`` literally: an
ESC byte inside it reaches the terminal and can move the cursor, change
colours or erase the screen. Every renderer therefore runs untrusted strings
through :func:`clean` before they become a ``Text``.

Newlines and tabs are kept (they are layout the renderers wrap), every other
C0/C1 control is removed. Bidi overrides and isolates are removed too: they
cannot execute anything, but they can reorder a name or a path so it reads as
something else. Zero-width joiners are left alone; they are legitimate in
several scripts.
"""

from __future__ import annotations

import re
from typing import Any

#: A complete ANSI escape sequence (CSI, OSC, or a two-byte ESC form). Whole
#: sequences go first so their parameter text does not survive as "[31m".
_ESCAPE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"           # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL or ST
    r"|\x1b[@-_]"                        # other two-byte ESC forms
)
#: C0 except \n (0x0A) and \t (0x09), DEL, and the C1 block.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
#: Bidi embedding/override/isolate controls.
_BIDI = re.compile(r"[‪-‮⁦-⁩‎‏]")


def clean(value: Any, *, limit: int | None = None) -> str:
    """Return ``value`` as display text with terminal controls removed."""
    text = "" if value is None else str(value)
    text = _ESCAPE.sub("", text)
    text = _CONTROL.sub("", text)
    text = _BIDI.sub("", text)
    if limit is not None and limit >= 0 and len(text) > limit:
        text = text[:limit]
    return text


def one_line(value: Any, *, limit: int = 200) -> str:
    """A control-free single line, for labels and status segments."""
    text = " ".join(clean(value).split())
    return text[:limit]
