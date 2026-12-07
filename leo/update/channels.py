"""Resolve a release channel name to a verified git ref.

A channel is a promise about *what* an update tracks, so this module is where
that promise is kept or refused. Every returned ref was verified with
``git rev-parse``: a name that cannot be resolved fails closed with a reason
instead of falling back to a guessed branch. ``kind`` records how the ref was
derived so a caller can explain the choice to the operator.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # config imports no update code; keep this import type-only.
    from leo.config import Settings

DEFAULT_CHANNEL = "stable"

# Only plain release tags are trustworthy for "extended". ``v:refname`` sorts a
# pre-release above the last stable version, so accepting any tag would quietly
# turn the most conservative channel into the least conservative one.
STABLE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

# Characters git refuses in a ref (or that turn one into revision syntax).
_FORBIDDEN_REF_CHARS = frozenset(" ~^:?*[\\")


class GitRunner(Protocol):
    """Callable form of git: returns ``(exit_code, stdout-or-stderr)``."""

    def __call__(self, *args: str) -> tuple[int, str]: ...


def run_git(*args: str, cwd: str | Path | None = None) -> tuple[int, str]:
    """Run one git command without a shell; git failures are values, not raises."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *args],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout or done.stderr or "").strip()


def default_runner(root: str | Path | None = None) -> GitRunner:
    """A runner bound to ``root`` (the checkout the update applies to)."""
    return partial(run_git, cwd=root)


@dataclass(frozen=True)
class ChannelRef:
    """One channel resolution.

    ``ref`` is set only when ``ok`` is true: a caller may hand it to git
    without re-checking. ``kind`` is ``stable``, ``branch``, ``tag``,
    ``explicit`` or ``unknown`` and names how the ref was derived, not what it
    points at. ``reason`` explains a refusal; it is never a fabricated ref.
    """

    channel: str
    ref: str | None
    kind: str
    ok: bool
    reason: str | None = None


def is_stable_tag(tag: str) -> bool:
    """True only for ``v<major>.<minor>.<patch>`` (no rc/beta/canary suffix)."""
    return bool(STABLE_TAG_RE.match(tag.strip()))


def remote_branch(ref: str) -> str | None:
    """The origin branch a remote-tracking ref follows, if it is one.

    Only ``origin`` is fetched: it is the remote the update path has always
    trusted, and following an arbitrary remote would widen what a channel name
    can reach. Tags and local branches are never fetched.
    """
    for prefix in ("origin/", "refs/remotes/origin/"):
        if ref.startswith(prefix):
            branch = ref[len(prefix):]
            # A branch name is never an option, and ``HEAD`` is symbolic.
            if branch and branch != "HEAD" and not branch.startswith("-"):
                return branch
    return None


def _ref_candidate(name: str) -> str | None:
    """Conservatively reject strings that are not ref-shaped before git sees them.

    ``rev-parse`` treats a leading ``-`` as an option and ``~``/``^``/``:`` as
    revision syntax. A channel or explicit ref never needs those, so refusing
    them here keeps a config value from changing which git command runs.
    """
    name = name.strip()
    if not name or name == "@" or name.startswith("-"):
        return None
    if any(ch in _FORBIDDEN_REF_CHARS or ord(ch) < 32 for ch in name):
        return None
    if ".." in name or "@{" in name or name.endswith(".") or name.endswith(".lock"):
        return None
    return name


def _verify(git: GitRunner, ref: str) -> bool:
    """Ask git whether ``ref`` exists; a non-zero code means no."""
    code, out = git("rev-parse", "--verify", ref)
    return code == 0 and bool(out.strip())


def resolve_channel(
    channel: str | None = None,
    *,
    settings: "Settings | None" = None,
    git: GitRunner | None = None,
) -> ChannelRef:
    """Resolve a channel name (or ``updates.channel``) to one verified ref.

    ``stable`` follows ``origin/main``, ``dev`` follows the branch checked out
    right now, and ``extended`` follows the newest stable release tag. Any
    other value is an explicit git ref and must resolve as one. An argument
    overrides the configured channel; with neither, ``stable`` is the default.
    """
    if channel is None:
        channel = settings.updates.channel if settings is not None else DEFAULT_CHANNEL
    name = str(channel).strip()
    runner = git if git is not None else default_runner(
        settings.root if settings is not None else None
    )

    if name == "stable":
        ref = "origin/main"
        if not _verify(runner, ref):
            return ChannelRef(
                name, None, "stable", False,
                f"stable tracks {ref}, which does not resolve in this checkout",
            )
        return ChannelRef(name, ref, "stable", True)

    if name == "dev":
        code, branch = runner("rev-parse", "--abbrev-ref", "HEAD")
        branch = (branch or "").strip()
        if code != 0 or not branch or branch == "HEAD":
            return ChannelRef(
                name, None, "branch", False,
                "cannot determine the checked-out branch (detached HEAD?)",
            )
        if not _verify(runner, branch):
            return ChannelRef(
                name, None, "branch", False,
                f"checked-out branch {branch!r} does not resolve",
            )
        return ChannelRef(name, branch, "branch", True)

    if name == "extended":
        code, out = runner("tag", "--sort=-v:refname")
        if code != 0:
            return ChannelRef(
                name, None, "tag", False,
                f"cannot list release tags: {(out or 'git tag failed')[:160]}",
            )
        tags = [line.strip() for line in out.splitlines() if is_stable_tag(line)]
        if not tags:
            return ChannelRef(
                name, None, "tag", False,
                "no stable release tag (v<major>.<minor>.<patch>) found",
            )
        tag = tags[0]
        if not _verify(runner, tag):
            return ChannelRef(name, None, "tag", False, f"release tag {tag!r} does not resolve")
        return ChannelRef(name, tag, "tag", True)

    candidate = _ref_candidate(name)
    if candidate is None:
        return ChannelRef(
            name, None, "unknown", False,
            f"not a channel or a valid git ref: {name!r}",
        )
    if not _verify(runner, candidate):
        return ChannelRef(
            name, None, "explicit", False,
            f"git ref {candidate!r} does not resolve",
        )
    return ChannelRef(name, candidate, "explicit", True)
