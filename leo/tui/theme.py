"""Theme tokens and skins for the terminal UI.

Every colour the TUI can paint lives here as a named token. A skin is a
complete mapping from token to a Rich style fragment, so switching skins
recolours the banner, prompt, status bar, panels and approval cards together.
No other TUI module may contain a colour literal: they ask the theme for a
token by name.

The default ``leo`` skin keeps LEO's cyan identity. ``mono`` is a grayscale
skin for colour-blind and low-colour terminals, and ``contrast`` is a
high-contrast skin for bright environments. The token *structure* is
deliberate: adding a skin means filling in the same names, not editing the
renderers.

Style fragments are valid Rich styles (``"bold #22d3ee on #083344"``), so they
work with ``Text(..., style=theme.style("primary"))`` and markup-free output.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #
#: Every token a renderer may ask for. Keep this list sorted; tests assert the
#: shipped skins define exactly these names.
TOKENS: tuple[str, ...] = (
    "accent",
    "approvalBody",
    "approvalTitle",
    "border",
    "boxBorder",
    "busy",
    "chip",
    "contextBad",
    "contextCritical",
    "contextGood",
    "contextWarn",
    "cursor",
    "error",
    "ghost",
    "muted",
    "ok",
    "panelTitle",
    "placeholder",
    "primary",
    "prompt",
    "puppyBlush",
    "puppyEar",
    "puppyFur",
    "puppyHighlight",
    "puppyInk",
    "puppyMuzzle",
    "puppyShadow",
    "selectionBg",
    "selectionFg",
    "statusBg",
    "statusFg",
    "text",
    "thinking",
    "thinkingBody",
    "tool",
    "toolError",
    "toolOk",
    "userEcho",
    "warn",
)

#: Tokens the issue names explicitly. Kept as a separate tuple so a review can
#: see the required surface at a glance and so a test can pin it.
REQUIRED_TOKENS: tuple[str, ...] = (
    "primary", "accent", "border", "text", "muted", "ok", "error", "warn",
    "tool", "thinking", "prompt", "statusBg", "statusFg", "selectionBg",
)

DEFAULT_SKIN = "leo"


@dataclass(frozen=True)
class Skin:
    """A named palette: token -> Rich style fragment."""

    name: str
    label: str
    styles: Mapping[str, str] = field(default_factory=dict)
    #: True when the palette is designed for a dark terminal background.
    dark: bool = True

    def __post_init__(self) -> None:
        missing = [token for token in TOKENS if token not in self.styles]
        if missing:
            raise ValueError(
                f"skin {self.name!r} is missing tokens: {', '.join(missing)}"
            )


def _skin(name: str, label: str, dark: bool, **styles: str) -> Skin:
    defaults = {
        "accent": styles.get("primary", "#22d3ee"),
        "approvalBody": styles.get("text", "#e5e7eb"),
        "approvalTitle": styles.get("warn", "#fbbf24"),
        "border": "#155e75",
        "boxBorder": "#155e75",
        "busy": "#22d3ee",
        "chip": "#67e8f9",
        "contextBad": "#f87171",
        "contextCritical": "#f87171 bold",
        "contextGood": "#34d399",
        "contextWarn": "#fbbf24",
        "cursor": "reverse",
        "error": "#f87171",
        "ghost": "#4b5563",
        "muted": "#6b7280",
        "ok": "#34d399",
        "panelTitle": "#22d3ee bold",
        "placeholder": "#4b5563 italic",
        "primary": "#22d3ee",
        "prompt": "#22d3ee",
        "puppyBlush": "#ff97ac",
        "puppyEar": "#a066d4",
        "puppyFur": "#d79afa",
        "puppyHighlight": "#f1caff",
        "puppyInk": "#191124",
        "puppyMuzzle": "#fff1d9",
        "puppyShadow": "#73469f",
        "selectionBg": "#0e7490",
        "selectionFg": "#f0fdfa",
        "statusBg": "#083344",
        "statusFg": "#cffafe",
        "text": "#e5e7eb",
        "thinking": "#94a3b8",
        "thinkingBody": "#64748b italic",
        "tool": "#a5b4fc",
        "toolError": "#f87171",
        "toolOk": "#34d399",
        "userEcho": "#67e8f9",
        "warn": "#fbbf24",
    }
    defaults.update({key: value for key, value in styles.items() if key in TOKENS})
    return Skin(name=name, label=label, styles=defaults, dark=dark)


LEO = _skin("leo", "LEO cyan", True)
MONO = _skin(
    "mono",
    "Monochrome",
    True,
    primary="#d4d4d4",
    accent="#e5e5e5",
    border="#525252",
    boxBorder="#525252",
    busy="#d4d4d4",
    chip="#e5e5e5",
    text="#e5e5e5",
    muted="#737373",
    thinking="#a3a3a3",
    thinkingBody="#737373 italic",
    tool="#c4c4c4",
    prompt="#d4d4d4",
    userEcho="#e5e5e5",
    statusBg="#262626",
    statusFg="#f5f5f5",
    selectionBg="#525252",
    selectionFg="#fafafa",
    ghost="#525252",
    placeholder="#525252 italic",
    panelTitle="#f5f5f5 bold",
    ok="#a3e635",
    toolOk="#a3e635",
    error="#f87171",
    toolError="#f87171",
    warn="#fbbf24",
    contextGood="#a3e635",
    contextWarn="#fbbf24",
    contextBad="#f87171",
    contextCritical="#f87171 bold",
)
CONTRAST = _skin(
    "contrast",
    "High contrast",
    True,
    primary="#00ffff",
    accent="#ffff00",
    border="#ffffff",
    boxBorder="#ffffff",
    text="#ffffff",
    muted="#c0c0c0",
    thinking="#ffff00",
    thinkingBody="#c0c0c0 italic",
    tool="#00ffff",
    prompt="#00ffff",
    userEcho="#ffffff",
    statusBg="#000000",
    statusFg="#ffffff",
    selectionBg="#0000ff",
    selectionFg="#ffffff",
    ghost="#808080",
    placeholder="#c0c0c0 italic",
    panelTitle="#ffff00 bold",
    ok="#00ff00",
    toolOk="#00ff00",
    error="#ff0000",
    toolError="#ff0000",
    warn="#ffff00",
    contextGood="#00ff00",
    contextWarn="#ffff00",
    contextBad="#ff0000",
    contextCritical="#ff0000 bold",
)

SKINS: dict[str, Skin] = {skin.name: skin for skin in (LEO, MONO, CONTRAST)}


def skin_names() -> list[str]:
    return list(SKINS)


def resolve_skin(name: str | None) -> Skin:
    """Look up a skin by name; unknown or empty names fall back to the default.

    A configuration typo must never leave the TUI unable to paint, and it must
    never crash the prompt either.
    """
    key = str(name or "").strip().lower()
    return SKINS.get(key, LEO)


@dataclass(frozen=True)
class Theme:
    """A resolved skin plus small helpers renderers use to build styles."""

    skin: Skin

    @property
    def name(self) -> str:
        return self.skin.name

    def style(self, token: str, *, bold: bool = False, dim: bool = False) -> str:
        """The Rich style for ``token``, optionally bold/dimmed.

        Unknown tokens return the plain text style rather than raising: a new
        renderer asking for a token before it is themed should still paint.
        """
        base = self.skin.styles.get(token) or self.skin.styles.get("text", "")
        extras = [part for part, on in (("bold", bold), ("dim", dim)) if on]
        if not extras:
            return base
        return " ".join([*extras, base]).strip()

    def style_on(self, token: str, background_token: str) -> str:
        """A style painting ``token``'s foreground on another token's colour.

        Used where a one-line bar needs a solid background without a Rich
        ``Panel`` (the status bar and selection rows).
        """
        bg = self.skin.styles.get(background_token, "")
        # Extract only the colour part ("#083344", "default", etc.) so a
        # "bold" in the source style does not leak into the "on" clause.
        colours = [part for part in bg.split() if part.startswith("#") or part.isalpha()]
        colour = colours[-1] if colours else "default"
        return f"{self.style(token)} on {colour}"


def ansi_foreground(theme: Theme, token: str = "prompt") -> str:
    """A truecolour SGR prefix for surfaces that cannot use Rich (readline).

    Line-mode input uses ``input(prompt)``, so the prompt must be a raw
    string. This keeps it on the same skin token as the interactive composer
    instead of hard-coding cyan. A style without a hex colour returns "".
    """
    import re as _re

    style = theme.skin.styles.get(token, "")
    match = _re.search(r"#([0-9a-fA-F]{6})", style)
    if not match:
        return ""
    value = int(match.group(1), 16)
    red, green, blue = (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF
    return f"\x1b[38;2;{red};{green};{blue}m"


def theme_for(settings: object | None = None) -> Theme:
    """Resolve the theme from a ``Settings`` object (or plain config mapping).

    A seed-derived palette wins when ``display.seed_primary`` or
    ``display.seed_background`` is set (Tier 2, T4). Otherwise ``display.skin``
    wins; the ``LEO_TUI_SKIN`` environment variable is the escape hatch for a
    one-off session. Unknown values fall back to the default skin.

    Mapping input is not schema-validated: an invalid seed hex falls back to
    its default colour here rather than raising (the ``Settings`` model rejects
    it on the config path).
    """
    import os

    display: object | None = None
    if settings is not None:
        display = getattr(settings, "display", None)
        if display is None and isinstance(settings, Mapping):
            display = settings.get("display") or {}

    from .theme_seeds import derive_skin, seed_from_display

    seed = seed_from_display(display)
    if seed is not None:
        return Theme(derive_skin(seed))

    name = None
    if display is not None:
        name = (
            display.get("skin")
            if isinstance(display, Mapping)
            else getattr(display, "skin", None)
        )
    if not name:
        name = os.getenv("LEO_TUI_SKIN", "").strip() or None
    return Theme(resolve_skin(name))
