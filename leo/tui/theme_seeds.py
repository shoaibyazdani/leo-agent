"""Seed-derived palettes for the terminal surfaces (Tier-2 T4).

A skin used to be a hand-written table: adding an identity meant filling in
every token. Here a skin is *derived* from two seeds (a primary and a
background) by a fixed color-mix ladder, with WCAG contrast floors applied to
every text-bearing foreground/background pair. Light/dark is detected from the
background's relative luminance unless the operator pins it.

The result is a regular :class:`~leo.tui.theme.Skin`, so every renderer and the
``leo``/``mono``/``contrast`` skins keep working unchanged. The Ink frontend
receives the same token map over the gateway protocol instead of re-deriving
its own palette.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from .theme import TOKENS, Skin

_HEX = re.compile(r"^#?([0-9a-fA-F]{6})$")

#: WCAG floors. Body text is AA (4.5), large/secondary text AA-large (3.0),
#: and decorative-only tokens get a visible-but-faint floor (2.0).
TEXT_FLOOR = 4.5
SECONDARY_FLOOR = 3.0
DECORATIVE_FLOOR = 2.0

DEFAULT_PRIMARY = "#22d3ee"
DEFAULT_BACKGROUND = "#0a0e12"
LIGHT_DEFAULT_BACKGROUND = "#f8fafc"

#: Relative-luminance crossover for light/dark. Black text overtakes white at
#: ~0.18 (contrast against the background), so greys like #aaaaaa (0.40) are
#: light, not dark, even though they are far from white.
DARK_LUMINANCE_THRESHOLD = 0.18


def normalize_hex(value: Any, fallback: str = DEFAULT_PRIMARY) -> str:
    """``#rrggbb`` from a loose hex string, or ``fallback`` when invalid."""
    match = _HEX.match(str(value or "").strip())
    if not match:
        return fallback
    return "#" + match.group(1).lower()


def _rgb(value: str) -> tuple[int, int, int]:
    text = normalize_hex(value)
    return int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(
        f"{max(0, min(255, round(channel))):02x}" for channel in rgb
    )


def mix(first: str, second: str, weight: float) -> str:
    """Color-mix ``first`` toward ``second`` by ``weight`` (0..1)."""
    amount = max(0.0, min(1.0, float(weight)))
    a, b = _rgb(first), _rgb(second)
    return _hex(tuple(a[i] * (1 - amount) + b[i] * amount for i in range(3)))


def relative_luminance(value: str) -> float:
    channels = []
    for raw in _rgb(value):
        channel = raw / 255
        channels.append(
            channel / 12.92
            if channel <= 0.04045
            else ((channel + 0.055) / 1.055) ** 2.4
        )
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(first: str, second: str) -> float:
    a, b = relative_luminance(first), relative_luminance(second)
    lighter, darker = max(a, b), min(a, b)
    return (lighter + 0.05) / (darker + 0.05)


def ensure_contrast(
    foreground: str, background: str, floor: float = TEXT_FLOOR
) -> str:
    """Push ``foreground`` toward black/white until it clears ``floor``.

    The direction is chosen from the background's luminance, so a light
    background darkens text and a dark one lightens it. If no mix reaches the
    floor (an extreme mid-grey background), pure black/white is returned: the
    floor is a requirement, not a preference.
    """
    fg = normalize_hex(foreground, "#e5e7eb")
    bg = normalize_hex(background, DEFAULT_BACKGROUND)
    if contrast_ratio(fg, bg) >= floor:
        return fg
    # Pick the direction that actually maximises contrast on this background.
    # A mid-grey background can be closer to white while black still wins.
    target = (
        "#000000"
        if contrast_ratio("#000000", bg) >= contrast_ratio("#ffffff", bg)
        else "#ffffff"
    )
    for step in range(1, 21):
        candidate = mix(fg, target, step / 20)
        if contrast_ratio(candidate, bg) >= floor:
            return candidate
    return target


@dataclass(frozen=True)
class ThemeSeed:
    """The two identity colours plus an optional light/dark override."""

    primary: str = DEFAULT_PRIMARY
    background: str = DEFAULT_BACKGROUND
    mode: str = "auto"  # auto | dark | light
    name: str = "seed"
    label: str = "Seeded"

    @property
    def dark(self) -> bool:
        choice = str(self.mode or "auto").strip().lower()
        if choice == "dark":
            return True
        if choice == "light":
            return False
        return relative_luminance(self.background) < DARK_LUMINANCE_THRESHOLD


def seed_from_display(display: Any) -> ThemeSeed | None:
    """Read ``display.seed_*`` from settings, or ``None`` when unset."""
    if display is None:
        return None
    get = (
        (lambda key: display.get(key))
        if isinstance(display, Mapping)
        else (lambda key: getattr(display, key, None))
    )
    primary = str(get("seed_primary") or "").strip()
    background = str(get("seed_background") or "").strip()
    if not primary and not background:
        return None
    mode = str(get("seed_mode") or "auto").strip().lower()
    if background:
        resolved_background = normalize_hex(background)
    else:
        # Pinning light without a background must not derive a light theme on
        # a near-black canvas; pick the mode-appropriate default instead.
        resolved_background = (
            LIGHT_DEFAULT_BACKGROUND if mode == "light" else DEFAULT_BACKGROUND
        )
    return ThemeSeed(
        primary=normalize_hex(primary or DEFAULT_PRIMARY),
        background=resolved_background,
        mode=mode,
    )


def derive_skin(seed: ThemeSeed) -> Skin:
    """Build a complete, contrast-checked :class:`Skin` from the seeds."""
    background = normalize_hex(seed.background, DEFAULT_BACKGROUND)
    dark = seed.dark
    ink = "#e5e7eb" if dark else "#111827"
    text = ensure_contrast(ink, background, TEXT_FLOOR)
    primary = ensure_contrast(seed.primary, background, TEXT_FLOOR)
    accent = ensure_contrast(mix(primary, text, 0.25), background, TEXT_FLOOR)
    muted = ensure_contrast(mix(text, background, 0.45), background, SECONDARY_FLOOR)
    ghost = ensure_contrast(mix(text, background, 0.62), background, DECORATIVE_FLOOR)
    border = ensure_contrast(mix(primary, background, 0.45), background, DECORATIVE_FLOOR)
    thinking = ensure_contrast(
        mix(text, background, 0.35), background, SECONDARY_FLOOR
    )
    status_bg = mix(background, primary, 0.18 if dark else 0.12)
    status_fg = ensure_contrast(text, status_bg, TEXT_FLOOR)
    selection_bg = mix(background, primary, 0.35)
    selection_fg = ensure_contrast(text, selection_bg, TEXT_FLOOR)
    ok = ensure_contrast("#34d399", background, TEXT_FLOOR)
    error = ensure_contrast("#f87171", background, TEXT_FLOOR)
    warn = ensure_contrast("#fbbf24", background, TEXT_FLOOR)
    tool = ensure_contrast(mix(primary, "#a5b4fc", 0.5), background, SECONDARY_FLOOR)
    user_echo = ensure_contrast(mix(primary, text, 0.2), background, TEXT_FLOOR)
    puppy_base = mix(primary, text, 0.15)
    puppy_muzzle = ensure_contrast(
        mix("#fff1d9", background, 0.1), background, SECONDARY_FLOOR
    )

    styles: dict[str, str] = {
        "accent": accent,
        "approvalBody": text,
        "approvalTitle": warn,
        "border": border,
        "boxBorder": border,
        "busy": primary,
        "chip": ensure_contrast(mix(primary, text, 0.35), background, TEXT_FLOOR),
        "contextBad": error,
        "contextCritical": f"{error} bold",
        "contextGood": ok,
        "contextWarn": warn,
        "cursor": "reverse",
        "error": error,
        "ghost": ghost,
        "muted": muted,
        "ok": ok,
        "panelTitle": f"{primary} bold",
        "placeholder": f"{ghost} italic",
        "primary": primary,
        "prompt": primary,
        "puppyBlush": mix("#ff97ac", primary, 0.3),
        "puppyEar": mix(primary, background, 0.35),
        "puppyFur": puppy_base,
        "puppyHighlight": mix(puppy_base, "#ffffff", 0.35),
        "puppyInk": ensure_contrast(background, puppy_base, SECONDARY_FLOOR),
        "puppyMuzzle": puppy_muzzle,
        "puppyShadow": mix(primary, background, 0.55),
        "selectionBg": selection_bg,
        "selectionFg": selection_fg,
        "statusBg": status_bg,
        "statusFg": status_fg,
        "text": text,
        "thinking": thinking,
        "thinkingBody": f"{thinking} italic",
        "tool": tool,
        "toolError": error,
        "toolOk": ok,
        "userEcho": user_echo,
        "warn": warn,
    }
    missing = [token for token in TOKENS if token not in styles]
    if missing:  # pragma: no cover - the table above is the contract
        raise ValueError(f"seed skin is missing tokens: {', '.join(missing)}")
    return Skin(name=seed.name, label=seed.label, styles=styles, dark=dark)


__all__ = [
    "DEFAULT_BACKGROUND",
    "DEFAULT_PRIMARY",
    "ThemeSeed",
    "contrast_ratio",
    "derive_skin",
    "ensure_contrast",
    "mix",
    "normalize_hex",
    "relative_luminance",
    "seed_from_display",
]
