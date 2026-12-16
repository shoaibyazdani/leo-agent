"""Install-source detection: the updater must know who owns the files.

Each test builds a fake layout under ``tmp_path`` and injects the uv/Homebrew
prefixes, so nothing here depends on how the host running the suite installed
LEO. The hints are asserted literally: an operator-facing command is a
contract, and a silent rename would be a bug.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from leo.update.install_source import (
    DISTRIBUTION_NAME,
    UPDATE_HINTS,
    InstallSource,
    detect_install_source,
)


def _module_at(root: Path) -> Path:
    """A module path two levels below the install root, like the real one."""
    return root / "leo" / "update" / "install_source.py"


def _detect(package: Path, **kwargs) -> InstallSource:
    """Detect with empty host prefixes unless a test injects its own."""
    kwargs.setdefault("uv_tool_roots", [])
    kwargs.setdefault("brew_prefixes", [])
    return detect_install_source(package_file=package, **kwargs)


def test_git_checkout_is_the_only_self_updating_source(tmp_path):
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)

    source = _detect(_module_at(root), install_root=root)

    assert source.kind == "git"
    assert source.root == root.resolve()
    assert source.can_self_update is True
    assert source.update_hint == "/update apply"
    assert "git checkout" in source.detail


def test_leo_install_root_env_is_the_same_override_as_update(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    # A linked worktree has a .git file, not a directory; both are a checkout.
    (root / ".git").write_text("gitdir: /somewhere/.git/worktrees/checkout\n")
    monkeypatch.setenv("LEO_INSTALL_ROOT", str(root))

    source = _detect(_module_at(tmp_path / "somewhere" / "else"))

    assert source.kind == "git"
    assert source.root == root.resolve()
    assert source.can_self_update is True


def test_site_packages_is_a_pip_install(tmp_path):
    site_packages = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"

    source = _detect(_module_at(site_packages))

    assert source.kind == "pip"
    assert source.root == site_packages.resolve()
    assert source.can_self_update is False
    assert source.update_hint == f"python -m pip install -U {DISTRIBUTION_NAME}"
    assert "site-packages" in source.detail


def test_dist_packages_is_also_a_pip_install(tmp_path):
    dist_packages = tmp_path / "venv" / "lib" / "python3.12" / "dist-packages"

    source = _detect(_module_at(dist_packages))

    assert source.kind == "pip"
    assert source.root == dist_packages.resolve()
    assert source.can_self_update is False


def test_uv_tool_environment_wins_over_its_site_packages(tmp_path):
    tools = tmp_path / "uv-tools"
    environment = tools / "leo-agent-os"
    package = (
        environment / "lib" / "python3.12" / "site-packages"
        / "leo" / "update" / "install_source.py"
    )

    source = _detect(package, uv_tool_roots=[tools])

    assert source.kind == "uv-tool"
    assert source.root == environment.resolve()
    assert source.can_self_update is False
    assert source.update_hint == f"uv tool upgrade {DISTRIBUTION_NAME}"
    assert "uv tool environment" in source.detail


def test_homebrew_cellar_wins_over_its_site_packages(tmp_path):
    prefix = tmp_path / "homebrew"
    package = (
        prefix / "Cellar" / "leo" / "0.1.0" / "libexec" / "lib"
        / "python3.12" / "site-packages" / "leo" / "update" / "install_source.py"
    )

    source = _detect(package, brew_prefixes=[prefix])

    assert source.kind == "brew"
    assert source.root == prefix.resolve()
    assert source.can_self_update is False
    assert source.update_hint == "brew upgrade leo"
    assert "Homebrew" in source.detail


def test_a_prefix_without_cellar_is_not_claimed_as_homebrew(tmp_path):
    """/usr/local is a normal pip prefix too; only Cellar proves brew ownership."""
    prefix = tmp_path / "homebrew"
    package = (
        prefix / "lib" / "python3.12" / "site-packages"
        / "leo" / "update" / "install_source.py"
    )

    source = _detect(package, brew_prefixes=[prefix])

    assert source.kind == "pip"
    assert source.can_self_update is False


@pytest.mark.parametrize("marker", ["pyproject.toml", ".venv"])
def test_standalone_app_directory_is_not_self_updating(tmp_path, marker):
    root = tmp_path / "leo-agent"
    root.mkdir()
    if marker == ".venv":
        (root / marker).mkdir()
    else:
        (root / marker).write_text('name = "leo-agent-os"\n')

    source = _detect(_module_at(root))

    assert source.kind == "standalone"
    assert source.root == root.resolve()
    assert source.can_self_update is False
    assert source.update_hint == "install a new official LEO release: https://github.com/shoaibyazdani/leo-agent/releases/latest"
    assert marker in source.detail


def test_frozen_bundle_is_standalone_without_markers(tmp_path):
    root = tmp_path / "bundle"

    source = _detect(_module_at(root), frozen=True)

    assert source.kind == "standalone"
    assert source.can_self_update is False
    assert "frozen" in source.detail


def test_unrecognized_layout_is_unknown_and_fails_closed(tmp_path):
    root = tmp_path / "mystery"

    source = _detect(_module_at(root), frozen=False)

    assert source.kind == "unknown"
    assert source.root == root
    assert source.can_self_update is False
    assert source.update_hint == "reinstall LEO with install.sh or install.ps1"


def test_windows_style_paths_are_compared_by_parts():
    """Detection runs on Windows too; POSIX tests must not depend on os.sep."""
    tools = Path(r"C:\Users\op\AppData\Roaming\uv\tools")
    package = (
        tools / "leo-agent-os" / "Lib" / "site-packages"
        / "leo" / "update" / "install_source.py"
    )

    source = detect_install_source(
        package_file=package,
        uv_tool_roots=[tools],
        brew_prefixes=[],
        frozen=False,
    )

    assert source.kind == "uv-tool"
    assert source.root == tools / "leo-agent-os"
    assert source.can_self_update is False


def test_every_kind_has_a_hint():
    assert set(UPDATE_HINTS) == {"git", "pip", "uv-tool", "brew", "standalone", "unknown"}
    assert all(UPDATE_HINTS.values())
    assert UPDATE_HINTS["git"] == "/update apply"
    assert DISTRIBUTION_NAME in UPDATE_HINTS["pip"]
    assert DISTRIBUTION_NAME in UPDATE_HINTS["uv-tool"]


def test_install_source_rejects_self_update_for_non_git():
    """The invariant is in the type, not just in each detection branch."""
    with pytest.raises(ValueError):
        InstallSource(
            kind="pip",
            root=Path("site-packages"),
            can_self_update=True,
            update_hint=UPDATE_HINTS["pip"],
            detail="not a checkout",
        )
