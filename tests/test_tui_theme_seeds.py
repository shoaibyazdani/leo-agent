"""Seed-derived theme engine (Tier-2 T4): colour math and contrast floors."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from leo.config import DisplayConfig, Settings
from leo.tui.theme import TOKENS, theme_for
from leo.tui.theme_seeds import (
    DEFAULT_BACKGROUND,
    LIGHT_DEFAULT_BACKGROUND,
    ThemeSeed,
    contrast_ratio,
    derive_skin,
    ensure_contrast,
    mix,
    normalize_hex,
    relative_luminance,
    seed_from_display,
)


def test_hex_normalization_and_mixing() -> None:
    assert normalize_hex("22D3EE") == "#22d3ee"
    assert normalize_hex("not-a-color", "#000000") == "#000000"
    assert mix("#000000", "#ffffff", 0.5) == "#808080"
    assert mix("#000000", "#ffffff", 2.0) == "#ffffff"  # clamped
    assert relative_luminance("#000000") == 0.0
    assert relative_luminance("#ffffff") == pytest.approx(1.0)
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0, rel=1e-3)


@pytest.mark.parametrize("background", ["#000000", "#ffffff", "#7f7f7f", "#0a0e12"])
def test_contrast_floor_is_enforced(background: str) -> None:
    for floor in (2.0, 3.0, 4.5):
        adjusted = ensure_contrast("#777777", background, floor)
        assert contrast_ratio(adjusted, background) >= floor


def test_light_dark_is_detected_from_the_background() -> None:
    assert ThemeSeed(background="#000000").dark is True
    assert ThemeSeed(background="#ffffff").dark is False
    # Mid-greys are light: black text already wins the contrast crossover.
    for light_grey in ("#aaaaaa", "#bbbbbb", "#7f7f7f"):
        assert ThemeSeed(background=light_grey).dark is False, light_grey
    assert ThemeSeed(background="#333333").dark is True
    assert ThemeSeed(background="#ffffff", mode="dark").dark is True
    assert ThemeSeed(background="#000000", mode="light").dark is False


def test_derived_skin_covers_every_token_with_contrast() -> None:
    for seed in (
        ThemeSeed(primary="#22d3ee", background=DEFAULT_BACKGROUND),
        ThemeSeed(primary="#ff00aa", background="#ffffff"),
    ):
        skin = derive_skin(seed)
        assert set(skin.styles) == set(TOKENS)
        assert skin.dark is seed.dark

        def hex_of(token: str) -> str:
            return next(
                part for part in skin.styles[token].split() if part.startswith("#")
            )

        assert contrast_ratio(hex_of("text"), seed.background) >= 4.5
        assert contrast_ratio(hex_of("primary"), seed.background) >= 4.5
        assert contrast_ratio(hex_of("muted"), seed.background) >= 3.0
        assert contrast_ratio(hex_of("chip"), seed.background) >= 4.5
        assert contrast_ratio(hex_of("statusFg"), hex_of("statusBg")) >= 4.5
        assert contrast_ratio(hex_of("selectionFg"), hex_of("selectionBg")) >= 4.5


def test_display_seeds_resolve_and_validate() -> None:
    assert seed_from_display(DisplayConfig()) is None
    seeded = DisplayConfig(seed_primary="#ff0000", seed_background="#ffffff")
    seed = seed_from_display(seeded)
    assert seed is not None and seed.primary == "#ff0000" and seed.dark is False

    settings = Settings(display=seeded)
    assert theme_for(settings).name == "seed"
    assert theme_for(Settings()).name == "leo"
    assert theme_for({"display": {"seed_background": "#000000"}}).name == "seed"

    # Pinning light without a background picks a light canvas, not the
    # near-black default with a contradictory dark=false flag.
    pinned = seed_from_display(
        DisplayConfig(seed_primary="#22d3ee", seed_mode="light")
    )
    assert pinned is not None
    assert pinned.background == LIGHT_DEFAULT_BACKGROUND
    assert pinned.dark is False

    with pytest.raises(ValidationError):
        DisplayConfig(seed_primary="red")
