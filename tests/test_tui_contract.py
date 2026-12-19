"""Static contracts for the terminal surface.

These are the rules that are easy to break one edit at a time and hard to see
in a screenshot: every user-visible string comes from the catalog, every
colour from the theme, the display section is real configuration, and Tier 1
still adds no runtime dependency.
"""

from __future__ import annotations

import pathlib
import re

from leo.config import Settings
from leo.tui.strings import STRINGS
from leo.tui.theme import SKINS, TOKENS


TUI_MODULES = [
    *sorted(pathlib.Path("leo/tui").glob("*.py")),
    pathlib.Path("leo/interfaces/tui.py"),
    pathlib.Path("leo/interfaces/tui_interactive.py"),
]
#: theme.py and its seed-derivation engine are the theme layer; every other
#: module asks for a token by name.
COLOUR_ALLOWED = {"theme.py", "theme_seeds.py"}


def _literal_keys(path: pathlib.Path) -> set[str]:
    source = path.read_text(encoding="utf-8")
    return set(re.findall(r'\bt\(\s*["\']([a-z][a-z0-9_.]*)[\'"]', source))


def test_every_string_key_used_by_the_tui_exists_in_the_catalog() -> None:
    used: set[str] = set()
    for path in TUI_MODULES:
        used |= _literal_keys(path)
    missing = sorted(used - set(STRINGS))
    assert missing == [], f"missing catalog keys: {missing}"
    # The reverse is not required: a key may be reserved for a panel that is
    # about to be wired, but every used key must resolve.


def test_no_user_visible_word_bypasses_the_string_catalog() -> None:
    """A ``Text("...")`` literal with words in it is a string the catalog
    never sees (R34). Box-drawing glyphs, spaces and data are not words, so
    only literal fragments with three or more ASCII letters count. The
    check is AST-based: only the literal parts of a ``Text`` call are
    examined, so ``Text(clean(...))`` and ``Text(t("..."))`` pass.
    """
    import ast

    offenders: list[str] = []
    for path in TUI_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "Text"
            ):
                continue
            for arg in node.args:
                fragments: list[str] = []
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    fragments.append(arg.value)
                elif isinstance(arg, ast.JoinedStr):
                    fragments.extend(
                        value.value
                        for value in arg.values
                        if isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    )
                for fragment in fragments:
                    if re.search(r"[A-Za-z]{3,}", fragment):
                        offenders.append(f"{path}:{node.lineno} {fragment!r}")
    assert offenders == [], offenders


def test_no_colour_literal_lives_outside_the_theme() -> None:
    offenders: list[str] = []
    for path in TUI_MODULES:
        if path.name in COLOUR_ALLOWED:
            continue
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"#[0-9a-fA-F]{6}\b", source):
            line = source.count("\n", 0, match.start()) + 1
            offenders.append(f"{path}:{line} {match.group(0)}")
    assert offenders == [], offenders


def test_every_skin_defines_the_whole_token_set() -> None:
    for skin in SKINS.values():
        assert set(skin.styles) == set(TOKENS), skin.name


def test_display_configuration_is_parsed_with_safe_defaults() -> None:
    settings = Settings()
    display = settings.display
    assert display.skin == "leo"
    assert display.tui_statusbar in {"off", "top", "bottom"}
    assert display.timestamps is True
    assert display.history_limit >= 10
    assert display.paste_collapse_lines >= 2
    assert display.voice_record_command == ""

    configured = Settings.model_validate({
        "display": {"skin": "mono", "tui_statusbar": "bottom", "markdown": False}
    })
    assert configured.display.skin == "mono"
    assert configured.display.tui_statusbar == "bottom"
    assert configured.display.markdown is False


def test_tier_one_adds_no_runtime_dependency() -> None:
    pyproject = pathlib.Path("pyproject.toml").read_text(encoding="utf-8")
    dependencies = pyproject.split("[project.optional-dependencies]", 1)[0]
    assert "prompt_toolkit" not in dependencies
    assert "textual" not in dependencies
    assert "blessed" not in dependencies


def test_interactive_session_is_the_default_entry_point() -> None:
    source = pathlib.Path("leo/interfaces/tui.py").read_text(encoding="utf-8")
    assert "InteractiveTUI" in source
    # Line mode remains the documented fallback for pipes and tests.
    assert "LineScreen" in pathlib.Path("leo/tui/terminal.py").read_text(encoding="utf-8")
