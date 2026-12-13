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


# One porcelain entry: a two-letter status and the path it names.
MAX_NAMED_FILES = 8


@dataclass(frozen=True)
class WorkingTree:
    """A parsed ``git status --porcelain`` view.

    ``tracked`` is real local work an update could overwrite (modified, staged,
    deleted, renamed...). ``untracked`` and ``ignored`` are files git does not
    manage: a fast-forward only touches them when an incoming tracked file has
    the same path, which :func:`untracked_collisions` decides.
    """

    tracked: tuple[tuple[str, str], ...] = ()
    untracked: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.tracked and not self.untracked

    def tracked_names(self) -> tuple[str, ...]:
        return tuple(path for _status, path in self.tracked)


def parse_status(output: str) -> WorkingTree:
    """Split porcelain v1 output into tracked changes, untracked and ignored.

    A rename entry (``R  old -> new``) is judged by its destination, the path
    that exists now. Quoted paths (git escapes unusual names) keep their
    escaped form: this decides blocking, and the exact bytes are still what git
    itself reports.
    """
    tracked: list[tuple[str, str]] = []
    untracked: list[str] = []
    ignored: list[str] = []
    for line in str(output or "").splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1].strip()
        if code == "??":
            untracked.append(path)
        elif code == "!!":
            ignored.append(path)
        else:
            tracked.append((code.strip() or code, path))
    return WorkingTree(tuple(tracked), tuple(untracked), tuple(ignored))


def untracked_collisions(
    untracked: tuple[str, ...], incoming: tuple[str, ...]
) -> tuple[str, ...]:
    """Untracked paths a fast-forward would refuse to write over.

    Git only objects on a real overlap: an incoming file at the exact untracked
    path, an incoming file inside an untracked directory, or an incoming
    directory where an untracked file of that name already sits. Junk beside
    the incoming files is not in the way and must not block an update.
    """
    hits: list[str] = []
    incoming_set = set(incoming)
    for raw in untracked:
        path = raw.rstrip("/")
        if not path:
            continue
        if raw.endswith("/"):
            prefix = path + "/"
            if any(name.startswith(prefix) for name in incoming_set):
                hits.append(raw)
            continue
        if path in incoming_set or any(
            name.startswith(path + "/") for name in incoming_set
        ):
            hits.append(raw)
    return tuple(hits)


def _names(paths: tuple[str, ...]) -> str:
    shown = ", ".join(paths[:MAX_NAMED_FILES])
    more = f" (+{len(paths) - MAX_NAMED_FILES} more)" if len(paths) > MAX_NAMED_FILES else ""
    return shown + more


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
    # Local state the guard saw. Untracked files that the incoming commits do
    # not touch are reported, never blocking; colliding or tracked work is only
    # recorded when the caller asked for it to be parked (``allow_local_changes``).
    untracked: tuple[str, ...] = ()
    tracked_changes: tuple[tuple[str, str], ...] = ()
    untracked_collisions: tuple[str, ...] = ()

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
            "untracked": len(self.untracked),
            "tracked_changes": len(self.tracked_changes),
            "untracked_collisions": list(self.untracked_collisions),
        }


def plan_update(
    root: Path,
    git: GitRunner,
    *,
    target_ref: str | None = None,
    channel: str | None = None,
    offline: bool = False,
    allow_local_changes: bool = False,
    allow_feature_branch: bool = False,
) -> UpdateTarget:
    """Resolve and validate the move, or raise :class:`UpdateRefused`.

    Read-only: it fetches (which updates remote-tracking refs, not the working
    tree) and inspects, but never merges, resets or checks out.

    ``target_ref`` pins the move to a ref the channel layer already resolved
    and verified, instead of the checked-out branch's upstream; ``channel`` is
    carried into the report so a receipt can explain which promise was
    followed. ``offline`` skips the fetch (the last fetched state is judged),
    never the ancestry or working-tree checks. ``allow_local_changes`` records
    local work on the returned target instead of refusing, so a caller that
    will park it (stash) can still compute the incoming file list.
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
            "A detached HEAD has no branch to fast-forward - /update switches "
            "the checkout to main first, or check out a branch manually.",
            data={"root": str(root), "needs_switch_main": True},
        )

    code, dirty = git("status", "--porcelain", cwd=root)
    if code != 0:
        raise UpdateRefused(
            f"Cannot read the working tree: {dirty[:160]}",
            data={"root": str(root), "branch": branch},
        )
    tree = parse_status(dirty)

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
    if not allow_feature_branch and branch != "main" and remote_branch(remote_ref) == "main":
        # The stable/dev channel resolved origin/main while this checkout is a
        # feature branch. Fast-forwarding it would silently turn the feature
        # branch into main's merge commit and abandon its own history.
        raise UpdateRefused(
            f"This checkout is on branch {branch!r}, but the update target is "
            f"{remote_ref}. Switch to main first ('git switch main'), or re-run "
            "/update --switch-main to let LEO do it.",
            data={
                "root": str(root), "branch": branch, "ref": remote_ref,
                "channel": channel, "needs_switch_main": True,
            },
        )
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
    collisions = untracked_collisions(tree.untracked, changed_files)
    if not allow_local_changes:
        # Tracked changes are real work a fast-forward could overwrite. An
        # untracked file only blocks when an incoming tracked file takes its
        # path - test artifacts and notes beside the update are not in the way.
        if tree.tracked:
            raise UpdateRefused(
                f"{len(tree.tracked)} tracked file(s) modified in {root}: "
                f"{_names(tree.tracked_names())}. An update must never overwrite "
                "local work. Commit them, or re-run /update --stash to park them "
                "and restore them after the update.",
                data={
                    "root": str(root), "branch": branch, "ref": remote_ref,
                    "tracked_files": len(tree.tracked),
                    "files": list(tree.tracked_names()),
                },
            )
        if collisions:
            raise UpdateRefused(
                f"{len(collisions)} untracked path(s) would be overwritten by this "
                f"update: {_names(collisions)}. Rename or remove them, or re-run "
                "/update --stash to move them to a park directory first.",
                data={
                    "root": str(root), "branch": branch, "ref": remote_ref,
                    "untracked_collisions": list(collisions),
                },
            )
    return UpdateTarget(
        root=root, branch=branch, head=head, target=target, behind=behind,
        commits=commits, changed_files=changed_files, deps_moved=deps_moved,
        remote_ref=remote_ref, channel=channel,
        untracked=tree.untracked, tracked_changes=tree.tracked,
        untracked_collisions=collisions,
    )
