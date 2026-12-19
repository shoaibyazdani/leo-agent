"""T8: the string catalog and the Ink frontend agree on one key list."""

from __future__ import annotations

import re
from pathlib import Path

from leo.tui.strings import (
    STRINGS,
    Strings,
    available_languages,
    catalog_for,
    normalize_language,
)

UI_SOURCES = Path(__file__).resolve().parents[1] / "ui-tui" / "src"


def test_every_ink_key_exists_and_every_catalog_key_is_used() -> None:
    used: set[str] = set()
    for path in sorted(UI_SOURCES.glob("*.ts*")):
        used |= set(
            re.findall(
                r"""tr\(\s*["'](ink\.[a-z0-9_.]+)["']""",
                path.read_text(encoding="utf-8"),
            )
        )
    catalog = {key for key in STRINGS if key.startswith("ink.")}
    assert used, "the frontend should route its prose through the catalog"
    assert used == catalog, {
        "missing_from_catalog": sorted(used - catalog),
        "unused_catalog_keys": sorted(catalog - used),
    }


def test_language_resolution_falls_back_to_english() -> None:
    assert normalize_language("en-US") == "en"
    assert normalize_language("EN_us") == "en"
    assert normalize_language("zz-ZZ") == "en"
    assert normalize_language("") == "en"
    assert available_languages() == ["en"]
    language, catalog = catalog_for("en-GB")
    assert language == "en"
    assert catalog["ink.status.ready"] == STRINGS["ink.status.ready"]


def test_configure_switches_the_module_default(monkeypatch) -> None:
    from leo.tui import strings

    monkeypatch.setattr(strings, "DEFAULT", strings.Strings())
    configured = strings.configure("en-US")
    assert configured.language == "en"
    assert strings.DEFAULT is configured
    assert strings.t("ink.status.ready") == STRINGS["ink.status.ready"]


def test_partial_catalog_falls_back_per_key_and_formats_safely() -> None:
    translator = Strings(
        {"a": "hello {name}"},
        language="xx",
        fallback={"a": "fallback a", "b": "bee {n}"},
    )
    assert translator("a", name="x") == "hello x"
    assert translator("b", n=2) == "bee 2"  # missing key -> English fallback
    assert translator("missing") == "missing"
    assert translator("b") == "bee {n}"  # missing placeholder leaves the template
