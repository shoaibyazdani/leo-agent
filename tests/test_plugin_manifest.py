"""Declarative plugin manifests: strict validation, real resolution.

Every test either feeds real manifest bytes through the parser or resolves a
parsed record against a real ``ToolRegistry``/roster. The security properties
are asserted directly: nothing executes, unknown fields are rejected, a
reference to nothing real is a load error, a digest mismatch is caught, and one
broken manifest never takes down the rest of the roster.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from leo.plugins import (
    PluginManifestError,
    load_and_resolve,
    load_manifest_file,
    load_plugins,
    parse_manifest,
)
from leo.plugins.resolve import resolve_plugins
from leo.tools import ToolRegistry
from leo.tools.builtins import register_builtins

VALID = """
name: deploy-helpers
version: 1.2.0
description: Expose the deploy runbooks as first-class tools.
risk: medium
tools: [calculator, current_time]
channels: [slack]
author: ops@example.com
"""


def _write(tmp_path: Path, text: str, name: str = "plugin.yaml") -> Path:
    directory = tmp_path / "plugins-root" / "deploy-helpers"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text)
    return path


# -- parsing -----------------------------------------------------------------

def test_valid_manifest_parses(tmp_path: Path) -> None:
    record = parse_manifest(VALID.encode(), Path("plugin.yaml"))
    assert record.name == "deploy-helpers"
    assert record.version == "1.2.0"
    assert record.risk == "medium"
    assert record.tools == ("calculator", "current_time")
    assert record.channels == ("slack",)


def test_unknown_field_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(PluginManifestError, match="unknown field"):
        parse_manifest((VALID + "\nscripts: [run.sh]\n").encode(), Path("plugin.yaml"))


@pytest.mark.parametrize("text,match", [
    ("name: Bad Name\nversion: 1.0.0\ntools: [calculator]\n", "name"),
    ('name: ok\nversion: "1.0"\ntools: [calculator]\n', "semver"),
    ("name: ok\nversion: 1.0.0\nrisk: dangerous\ntools: [calculator]\n", "risk"),
    ("name: ok\nversion: 1.0.0\ndigest: md5:abc\n", "sha256"),
    ("name: ok\nversion: 1.0.0\n", "contribute something"),
    ("name: ../etc\nversion: 1.0.0\ntools: [calculator]\n", "name"),
    ("name: \nversion: 1.0.0\ntools: [calculator]\n", "name"),
])
def test_invalid_fields_are_rejected_with_the_field_named(tmp_path: Path, text: str, match: str) -> None:
    with pytest.raises(PluginManifestError, match=match):
        parse_manifest(text.encode(), Path("plugin.yaml"))


def test_duplicate_list_entries_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(PluginManifestError, match="duplicate"):
        parse_manifest(
            b"name: ok\nversion: 1.0.0\ntools: [calculator, calculator]\n",
            Path("plugin.yaml"),
        )


def test_not_yaml_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(PluginManifestError, match="not valid YAML"):
        parse_manifest(b"\x00\x01not yaml at all", Path("plugin.yaml"))


# -- digest ------------------------------------------------------------------

def test_digest_mismatch_is_caught(tmp_path: Path) -> None:
    data = VALID.encode()
    wrong = "sha256:" + "0" * 64
    text = VALID + f"digest: {wrong}\n"
    path = _write(tmp_path, text)
    with pytest.raises(PluginManifestError, match="digest mismatch"):
        load_manifest_file(path)


def test_matching_digest_passes(tmp_path: Path) -> None:
    from leo.plugins.manifest import _digest_payload

    digest = "sha256:" + hashlib.sha256(
        _digest_payload((VALID + "digest: placeholder\n").encode())
    ).hexdigest()
    path = _write(tmp_path, VALID + f"digest: {digest}\n")
    record = load_manifest_file(path)  # a mismatch raises; this must not
    assert record.digest == digest


# -- discovery and loading ---------------------------------------------------

def test_load_plugins_finds_and_reports(tmp_path: Path) -> None:
    _write(tmp_path, VALID)
    records, problems = load_plugins([tmp_path / "plugins-root"])
    assert [r.name for r in records] == ["deploy-helpers"]
    assert problems == []


def test_one_broken_manifest_does_not_sink_the_rest(tmp_path: Path) -> None:
    _write(tmp_path, VALID)
    broken_dir = tmp_path / "plugins-root" / "broken"
    broken_dir.mkdir(parents=True, exist_ok=True)
    (broken_dir / "plugin.yaml").write_text("name: broken\nversion: not-semver\n")
    records, problems = load_plugins([tmp_path / "plugins-root"])
    assert [r.name for r in records] == ["deploy-helpers"]
    assert len(problems) == 1 and "broken" in problems[0]


def test_duplicate_plugin_name_first_wins(tmp_path: Path) -> None:
    root = tmp_path / "plugins-root"
    _write(tmp_path, VALID)
    second = root / "copy"
    second.mkdir(parents=True)
    (second / "plugin.yaml").write_text(VALID)
    records, problems = load_plugins([root])
    assert [r.name for r in records] == ["deploy-helpers"]
    assert any("already loaded" in problem for problem in problems)


def test_missing_directory_is_not_an_error(tmp_path: Path) -> None:
    records, problems = load_plugins([tmp_path / "does-not-exist"])
    assert records == [] and problems == []


# -- resolution against live state -------------------------------------------

@pytest.fixture()
def live_registry() -> ToolRegistry:
    registry = ToolRegistry()
    register_builtins(registry)
    return registry


def test_real_references_resolve(live_registry: ToolRegistry, tmp_path: Path) -> None:
    record = parse_manifest(VALID.encode(), Path("plugin.yaml"))
    resolved, problems = resolve_plugins(
        [record], registry=live_registry,
        tool_roster={"builtins": ["calculator"]}, channel_names=["slack"],
    )
    assert not problems
    assert resolved[0].resolved_tools == ("calculator", "current_time")


def test_unknown_tool_reference_is_dropped_with_a_reason(
    live_registry: ToolRegistry,
) -> None:
    record = parse_manifest(
        b"name: bad\nversion: 1.0.0\ntools: [tool_that_does_not_exist]\n",
        Path("plugin.yaml"),
    )
    resolved, problems = resolve_plugins(
        [record], registry=live_registry, tool_roster={}, channel_names=[]
    )
    assert resolved == []
    assert any("tool_that_does_not_exist" in problem for problem in problems)


def test_unknown_channel_reference_is_dropped(live_registry: ToolRegistry) -> None:
    record = parse_manifest(
        b"name: bad\nversion: 1.0.0\nchannels: [carrier_pigeon]\n",
        Path("plugin.yaml"),
    )
    resolved, problems = resolve_plugins(
        [record], registry=live_registry, tool_roster={}, channel_names=[]
    )
    assert resolved == []
    assert any("carrier_pigeon" in problem for problem in problems)


def test_mcp_declaration_is_inert_but_does_not_veto_the_plugin(
    live_registry: ToolRegistry,
) -> None:
    """An MCP wish-list must not veto the tools/channels that resolve today."""
    record = parse_manifest(
        b"name: future\nversion: 1.0.0\nmcp_servers: [github]\n"
        b"tools: [calculator]\n",
        Path("plugin.yaml"),
    )
    resolved, problems = resolve_plugins(
        [record], registry=live_registry, tool_roster={}, channel_names=[]
    )
    assert [r.name for r in resolved] == ["future"]
    assert resolved[0].mcp_servers == ("github",)
    assert any("no MCP client yet" in problem for problem in problems)


def test_registrar_module_reference_resolves(live_registry: ToolRegistry) -> None:
    record = parse_manifest(
        b"name: by-module\nversion: 1.0.0\ntools: [git_tools]\n",
        Path("plugin.yaml"),
    )
    resolved, problems = resolve_plugins(
        [record], registry=live_registry,
        tool_roster={"git_tools": ["git_status", "git_diff"]}, channel_names=[],
    )
    assert not problems
    assert resolved[0].resolved_tools == ("git_tools",)


def test_digest_ignores_only_the_top_level_digest_line(tmp_path: Path) -> None:
    """An indented `digest:` inside a block scalar is content, not metadata."""
    from leo.plugins.manifest import _digest_payload

    body = b"description: |\n  digest: not-metadata\n  more text\n"
    payload = _digest_payload(body)
    # The indented line stays in the hashed payload...
    assert b"digest: not-metadata" in payload
    # ...while a column-0 digest line is excluded.
    assert _digest_payload(b"digest: sha256:abc\n" + body) == body


def test_oversized_manifest_is_rejected() -> None:
    from leo.plugins.manifest import MAX_MANIFEST_BYTES

    with pytest.raises(PluginManifestError, match="limit"):
        parse_manifest(
            b"name: ok\nversion: 1.0.0\ndescription: " + b"x" * (MAX_MANIFEST_BYTES + 1),
            Path("plugin.yaml"),
        )


def test_alias_bomb_is_rejected() -> None:
    from leo.plugins.manifest import MAX_ANCHORS_AND_ALIASES

    bomb = (b"name: ok\nversion: 1.0.0\ntools: [calculator]\ndescription: "
            + b"*a " * (MAX_ANCHORS_AND_ALIASES + 1))
    with pytest.raises(PluginManifestError, match="anchors/aliases"):
        parse_manifest(bomb, Path("plugin.yaml"))


def test_oversized_file_is_rejected_before_it_is_read(tmp_path: Path) -> None:
    """The cap must run before path.read_bytes() hands over the whole file."""
    from leo.plugins.manifest import MAX_MANIFEST_BYTES

    path = _write(tmp_path, "name: ok\nversion: 1.0.0\ntools: [calculator]\n")
    with path.open("r+b") as handle:
        handle.seek(MAX_MANIFEST_BYTES + 10)
        handle.write(b"x")
    with pytest.raises(PluginManifestError, match="larger than"):
        load_manifest_file(path)


def test_load_and_resolve_end_to_end(tmp_path: Path, live_registry: ToolRegistry) -> None:
    _write(tmp_path, VALID)
    resolved, problems = load_and_resolve(
        [tmp_path / "plugins-root"], registry=live_registry,
        tool_roster={}, channel_names=["slack"],
    )
    assert [r.name for r in resolved] == ["deploy-helpers"]
    assert problems == []
