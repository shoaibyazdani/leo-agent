"""Classify how this LEO process was installed, and how it should be updated.

An updater that guesses wrong is worse than one that refuses. Running
``/update apply`` on a pip install would rewrite a checkout that is not the
running code; running ``pip install -U`` on a git checkout would leave the
checkout stale. So detection is evidence-based, ordered from the most specific
layout (uv tool, Homebrew, site-packages) to the least, and every path and
prefix is injectable so tests can describe a layout without owning the host's
real installation.

The module is pure in the useful sense: no subprocesses, no network, no
writes, and no import-time probing. The only I/O is ``Path.exists``/``resolve``
on the candidate paths it is given.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence

# The distribution name lives in pyproject.toml (project.name). Keep the hints
# tied to one constant so a rename is a single deliberate edit, not a hunt.
DISTRIBUTION_NAME = "leo-agent-os"

InstallKind = Literal["git", "pip", "uv-tool", "brew", "standalone", "unknown"]

# Exact operator instruction per install kind. Only ``git`` is something the
# running process may do to itself; every other kind belongs to the manager
# that owns the files, so the hint names that manager instead of pretending.
UPDATE_HINTS: dict[InstallKind, str] = {
    "git": "/update apply",
    "pip": f"python -m pip install -U {DISTRIBUTION_NAME}",
    "uv-tool": f"uv tool upgrade {DISTRIBUTION_NAME}",
    "brew": "brew upgrade leo",
    "standalone": "install a new official LEO release: https://github.com/shoaibyazdani/leo-agent/releases/latest",
    "unknown": "reinstall LEO with install.sh or install.ps1",
}

_SITE_PACKAGES = frozenset({"site-packages", "dist-packages"})
_STANDALONE_MARKERS = ("pyproject.toml", ".venv", "leo", "leo.exe", "leo.cmd")


@dataclass(frozen=True, slots=True)
class InstallSource:
    """Where LEO came from, and the one update instruction that fits it.

    ``can_self_update`` is deliberately conservative: only a git checkout has
    a tree the running process may rewrite in place. Package-manager installs
    must go through their manager, so ``/update`` never claims it can replace
    them. ``root`` is the most specific directory that explains the install
    (checkout, uv tool environment, Homebrew prefix, site-packages, app dir);
    ``detail`` carries the evidence for an operator who needs to reproduce it.
    """

    kind: InstallKind
    root: Path
    can_self_update: bool
    update_hint: str
    detail: str

    def __post_init__(self) -> None:
        """Fail closed: only a git checkout may claim in-place self-update."""
        if self.can_self_update and self.kind != "git":
            raise ValueError(f"a {self.kind} install cannot self-update")


def detect_install_source(
    *,
    package_file: str | Path | None = None,
    install_root: str | Path | None = None,
    uv_tool_roots: Sequence[str | Path] | None = None,
    brew_prefixes: Sequence[str | Path] | None = None,
    standalone_markers: Sequence[str] | None = None,
    frozen: bool | None = None,
) -> InstallSource:
    """Return the install source for ``package_file`` (default: this module).

    Detection order matters: a uv tool environment and a Homebrew Cellar both
    contain ``site-packages``, so the narrower layouts are checked first. A git
    checkout wins over everything because ``install_root`` (or
    ``LEO_INSTALL_ROOT``) is the authoritative statement that the running code
    lives in a tree we may update.

    Every default is overridable, so tests can build fake layouts under
    ``tmp_path`` and never depend on the host's real uv/Homebrew prefixes.
    """
    package = _canonical(Path(package_file) if package_file is not None else Path(__file__))
    root = (
        _canonical(Path(install_root))
        if install_root is not None
        else _default_install_root(package)
    )
    markers = tuple(standalone_markers) if standalone_markers is not None else _STANDALONE_MARKERS
    is_frozen = _is_frozen() if frozen is None else frozen

    if (root / ".git").exists():
        return InstallSource(
            kind="git",
            root=root,
            can_self_update=True,
            update_hint=UPDATE_HINTS["git"],
            detail=f"git checkout at {root}",
        )

    # A frozen bundle carries its own interpreter and package copy; no package
    # manager owns it, so it is updated by replacing the app, not by pip.
    if is_frozen:
        return InstallSource(
            kind="standalone",
            root=root,
            can_self_update=False,
            update_hint=UPDATE_HINTS["standalone"],
            detail=f"frozen/standalone bundle at {root}",
        )

    for tool_root in _uv_tool_roots(uv_tool_roots):
        tool_root = _canonical(tool_root)
        if not _is_within(package, tool_root):
            continue
        relative = _relative_parts(package, tool_root)
        environment = tool_root / relative[0] if relative else tool_root
        return InstallSource(
            kind="uv-tool",
            root=environment,
            can_self_update=False,
            update_hint=UPDATE_HINTS["uv-tool"],
            detail=f"uv tool environment at {environment}",
        )

    for prefix in _brew_prefixes(brew_prefixes):
        prefix = _canonical(prefix)
        if not _is_within(package, prefix):
            continue
        relative = _relative_parts(package, prefix)
        # /usr/local is also a plain pip prefix. Only a Cellar (or the opt
        # symlink into it) is evidence of Homebrew ownership.
        if (relative and relative[0] in ("Cellar", "opt")) or (prefix / "Cellar").is_dir():
            return InstallSource(
                kind="brew",
                root=prefix,
                can_self_update=False,
                update_hint=UPDATE_HINTS["brew"],
                detail=f"Homebrew prefix at {prefix}",
            )

    site_packages = _path_through(package, _SITE_PACKAGES)
    if site_packages is not None:
        return InstallSource(
            kind="pip",
            root=site_packages,
            can_self_update=False,
            update_hint=UPDATE_HINTS["pip"],
            detail=f"installed into {site_packages}",
        )

    found = [marker for marker in markers if (root / marker).exists()]
    if found:
        return InstallSource(
            kind="standalone",
            root=root,
            can_self_update=False,
            update_hint=UPDATE_HINTS["standalone"],
            detail=f"standalone app directory at {root} (found {', '.join(found)})",
        )

    return InstallSource(
        kind="unknown",
        root=root,
        can_self_update=False,
        update_hint=UPDATE_HINTS["unknown"],
        detail=f"cannot determine how LEO was installed (package at {package})",
    )


def _is_frozen() -> bool:
    """True for PyInstaller-style bundles that ship their own interpreter."""
    return bool(getattr(sys, "frozen", False) or getattr(sys, "_MEIPASS", None))


def _default_install_root(package: Path) -> Path:
    """Infer the tree LEO runs from: env override, else the ``leo`` package parent.

    Walking up to the nearest directory named ``leo`` is more robust than a
    fixed ``parents[N]``: it gives the same answer for ``leo/update/...`` and
    ``leo/__init__.py``, and for a package inside site-packages it yields the
    site-packages directory rather than a random ancestor.
    """
    override = os.environ.get("LEO_INSTALL_ROOT")
    if override:
        return _canonical(Path(override))
    for parent in package.parents:
        if parent.name == "leo":
            return parent.parent
    parents = package.parents
    return parents[2] if len(parents) >= 3 else package.parent


def _canonical(path: Path) -> Path:
    """Resolve absolute paths, leave Windows-style strings intact on POSIX.

    ``Path.resolve()`` on a non-absolute Windows path would prepend the current
    directory on POSIX, breaking the injected-prefix comparison in tests. Real
    installs are absolute, so they still get symlink resolution - which is what
    makes a Homebrew ``opt`` path report as its Cellar directory.
    """
    path = Path(path).expanduser()
    if not path.is_absolute():
        return path
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def _normalized(path: Path) -> Path:
    """Compare by parts, accepting Windows separators on every host."""
    return Path(str(path).replace("\\", "/"))


def _is_within(path: Path, base: Path) -> bool:
    try:
        _normalized(path).relative_to(_normalized(base))
    except ValueError:
        return False
    return True


def _relative_parts(path: Path, base: Path) -> tuple[str, ...]:
    return _normalized(path).relative_to(_normalized(base)).parts


def _path_through(path: Path, names: frozenset[str]) -> Path | None:
    """Return the path truncated through the first component in ``names``."""
    parts = _normalized(path).parts
    for index, part in enumerate(parts):
        if part.lower() in names:
            return Path(*parts[: index + 1])
    return None


def _uv_tool_roots(values: Sequence[str | Path] | None) -> tuple[Path, ...]:
    """uv's tool directory: explicit argument, else uv's own env/defaults."""
    if values is not None:
        return tuple(Path(value) for value in values)
    roots: list[Path] = []
    explicit = os.environ.get("UV_TOOL_DIR")
    if explicit:
        roots.append(Path(explicit))
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        roots.append(Path(xdg) / "uv" / "tools")
    roots.append(Path.home() / ".local" / "share" / "uv" / "tools")
    for variable in ("APPDATA", "LOCALAPPDATA"):
        value = os.environ.get(variable)
        if value:
            roots.append(Path(value) / "uv" / "tools")
    return tuple(dict.fromkeys(roots))


def _brew_prefixes(values: Sequence[str | Path] | None) -> tuple[Path, ...]:
    """Homebrew's prefix: explicit argument, else the known platform defaults."""
    if values is not None:
        return tuple(Path(value) for value in values)
    prefixes: list[Path] = []
    explicit = os.environ.get("HOMEBREW_PREFIX")
    if explicit:
        prefixes.append(Path(explicit))
    prefixes.extend((Path("/opt/homebrew"), Path("/usr/local"), Path("/home/linuxbrew/.linuxbrew")))
    return tuple(dict.fromkeys(prefixes))
