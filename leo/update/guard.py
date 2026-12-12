"""Preconditions for moving a checkout forward - and only forward.

The updater may fast-forward, never rewind or reconcile. ``git merge --ff-only``
already refuses to create a merge commit, but it happily reports "Already up to
date" when ``origin`` is *behind* HEAD, which is how a downgrade request
silently does nothing (or, worse, how a later reset implements it by hand).
``git merge-base --is-ancestor HEAD <target>`` is the one check that covers
both cases: divergence and downgrade fail it, a pure fast-forward passes.

Everything here fails closed. A detached HEAD, a dirty tree, an unreachable
remote or an unresolvable target all refuse before any file is touched.
"""

from __future__ import annotations

from .progress import stage

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .channels import remote_branch

# git(*args, cwd=root) -> (returncode, stdout-or-stderr). Matches the helper in
# leo.commands.builtins so tests can inject the same fake for both layers.
GitRunner = Callable[..., tuple[int, str]]

# Any of these moving means the Python environment may no longer match the
# code. Keep in sync with the files the update pipeline reinstalls for.
DEPENDENCY_FILES = frozenset({
    "pyproject.toml", "uv.lock", "requirements.txt", "requirements-dev.txt",
    "install.sh", "install.ps1",
})


class UpdateRefused(RuntimeError):
    """A precondition failed; nothing was changed."""

    def __init__(self, reason: str, *, data: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.data = dict(data or {})


@dataclass(frozen=True)
class UpdateTarget:
    """A resolved, safe fast-forward from ``head`` to ``target``."""

    root: Path
    branch: str
    head: str
    target: str
    behind: int
    commits: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    deps_moved: bool = False
    remote_ref: str = "origin"
    # Set when the move follows a named release channel (stable/dev/extended/
    # explicit ref) instead of the checked-out branch's own upstream.
    channel: str | None = None

    @property
    def head_short(self) -> str:
        return self.head[:7]

    @property
    def target_short(self) -> str:
        return self.target[:7]

    @property
    def label(self) -> str:
        """Human name of what is being moved to: branch, plus channel if any."""
        return f"{self.branch} (channel {self.channel})" if self.channel else self.branch

    def as_data(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "branch": self.branch,
            "channel": self.channel,
            "ref": self.remote_ref,
            "behind": self.behind,
            "head": self.head_short,
            "target": self.target_short,
            "deps_moved": self.deps_moved,
        }


def plan_update(
    root: Path,
    git: GitRunner,
    *,
    target_ref: str | None = None,
    channel: str | None = None,
    offline: bool = False,
) -> UpdateTarget:
    """Resolve and validate the move, or raise :class:`UpdateRefused`.

    Read-only: it fetches (which updates remote-tracking refs, not the working
    tree) and inspects, but never merges, resets or checks out.

    ``target_ref`` pins the move to a ref the channel layer already resolved
    and verified, instead of the checked-out branch's upstream; ``channel`` is
    carried into the report so a receipt can explain which promise was
    followed. ``offline`` skips the fetch (the last fetched state is judged),
    never the ancestry or working-tree checks.
    """
    root = Path(root)
    if not (root / ".git").exists():
        raise UpdateRefused(
            f"Not a git checkout ({root}) - update with your package manager.",
            data={"root": str(root)},
        )

    stage("guard")
    code, branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
    if code != 0 or not branch or branch == "HEAD":
        raise UpdateRefused(
            f"Cannot determine the checked-out branch in {root}. "
            "A detached HEAD has no branch to fast-forward - check out a branch first.",
            data={"root": str(root)},
        )

    code, dirty = git("status", "--porcelain", cwd=root)
    if code != 0:
        raise UpdateRefused(
            f"Cannot read the working tree: {dirty[:160]}",
            data={"root": str(root), "branch": branch},
        )
    if dirty:
        raise UpdateRefused(
            f"{len(dirty.splitlines())} uncommitted change(s) in {root}. Commit or stash "
            "them first - an update must never overwrite local work.",
            data={
                "root": str(root), "branch": branch,
                "dirty_files": len(dirty.splitlines()),
            },
        )

    if target_ref is None:
        # Fetch is also the remote check: a missing/unreachable origin fails here.
        stage("fetch")
        code, out = git("fetch", "--quiet", "origin", branch, cwd=root)
        if code != 0:
            raise UpdateRefused(
                f"Cannot reach the remote: {out[:160]}",
                data={"root": str(root), "branch": branch},
            )
        remote_ref = f"origin/{branch}"
    else:
        remote_ref = str(target_ref).strip()
        if not remote_ref:
            raise UpdateRefused(
                "Empty target ref - nothing to update to.",
                data={"root": str(root), "branch": branch, "channel": channel},
            )
        # Only a remote-tracking ref needs the network; a local tag or branch
        # is already whatever it is, and offline never fetches at all.
        fetch_branch = remote_branch(remote_ref)
        if fetch_branch and not offline:
            stage("fetch")
            code, out = git("fetch", "--quiet", "origin", fetch_branch, cwd=root)
            if code != 0:
                raise UpdateRefused(
                    f"Cannot reach the remote: {out[:160]}",
                    data={"root": str(root), "branch": branch, "ref": remote_ref},
                )

    stage("compare")
    code, target = git("rev-parse", remote_ref, cwd=root)
    target = target.strip()
    if code != 0 or not target:
        raise UpdateRefused(
            f"Cannot resolve {remote_ref}: {target[:160] or 'unknown ref'}",
            data={"root": str(root), "branch": branch, "ref": remote_ref},
        )

    code, head = git("rev-parse", "HEAD", cwd=root)
    head = head.strip()
    if code != 0 or not head:
        raise UpdateRefused(
            f"Cannot resolve HEAD in {root}: {head[:160] or 'unknown revision'}",
            data={"root": str(root), "branch": branch},
        )

    code, behind_raw = git("rev-list", "--count", f"HEAD..{remote_ref}", cwd=root)
    try:
        behind = int((behind_raw or "0").strip())
    except ValueError:
        raise UpdateRefused(
            f"Cannot compare with {remote_ref}: {behind_raw[:160]}",
            data={"root": str(root), "branch": branch, "ref": remote_ref},
        ) from None

    # The fast-forward check: target must contain HEAD. Exit 1 means it does
    # not - the histories diverged, or the target is older than what we run.
    code, out = git("merge-base", "--is-ancestor", "HEAD", remote_ref, cwd=root)
    if code == 1:
        if behind == 0:
            reason = (
                f"{remote_ref} is behind HEAD ({head[:7]}); this would be a downgrade. "
                "Refusing to move the checkout backwards - that is a manual "
                "'git reset --hard' decision, not an update."
            )
        else:
            reason = (
                f"{remote_ref} has diverged from HEAD ({head[:7]}): it does not contain "
                "your local history. Nothing was changed; rebase or reset manually."
            )
        raise UpdateRefused(reason, data={
            "root": str(root), "branch": branch, "ref": remote_ref,
            "channel": channel, "behind": behind,
            "head": head[:7], "target": target[:7], "diverged": behind > 0,
        })
    if code != 0:
        raise UpdateRefused(
            f"Cannot compare HEAD with {remote_ref}: {out[:160]}",
            data={"root": str(root), "branch": branch, "ref": remote_ref},
        )

    commits: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    if behind:
        code, log = git("log", "--oneline", "-n", "8", f"HEAD..{remote_ref}", cwd=root)
        commits = tuple(line for line in log.splitlines() if line.strip())
        code, changed = git("diff", "--name-only", f"HEAD..{remote_ref}", cwd=root)
        changed_files = tuple(line for line in changed.splitlines() if line.strip())

    deps_moved = any(name in DEPENDENCY_FILES for name in changed_files)
    return UpdateTarget(
        root=root, branch=branch, head=head, target=target, behind=behind,
        commits=commits, changed_files=changed_files, deps_moved=deps_moved,
        remote_ref=remote_ref, channel=channel,
    )
