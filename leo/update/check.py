"""Read-only comparison between the running checkout and a channel target.

Nothing here writes to the repository: it may fetch one remote branch (the
only network action), counts commits in both directions, and reports whether
the target would be a downgrade. Every git call goes through an injectable
runner and the clock is injectable too, so the logic is testable offline with
no repository at all. Failures are returned in ``UpdateCheck.error`` instead
of raised: an update check is a report, and a broken checkout must still get
one honest line back.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

from leo.update.channels import GitRunner, default_runner, resolve_channel

if TYPE_CHECKING:  # config imports no update code; keep this import type-only.
    from leo.config import Settings

DEFAULT_COMMIT_LIMIT = 20
# A caller may ask for fewer commits but never for an unbounded log.
MAX_COMMIT_LIMIT = 100


Clock = Callable[[], datetime]


@dataclass(frozen=True)
class UpdateCheck:
    """One comparison of HEAD against a channel target.

    ``ref`` names what was compared, ``head``/``target`` are the resolved
    commit ids, and ``behind``/``ahead`` count commits in each direction.
    ``is_downgrade`` is true when the target is already an ancestor of HEAD
    (updating would move backwards). ``commits`` lists incoming commits,
    newest first, capped. ``error`` is set when the comparison could not be
    completed; the counts are then zero rather than guessed.
    """

    ref: str | None
    head: str | None
    target: str | None
    behind: int
    ahead: int
    is_downgrade: bool
    commits: list[str] = field(default_factory=list)
    checked_at: str = ""
    error: str | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(now: Clock | None) -> str:
    moment = (now or _utcnow)()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _run(git: GitRunner, *args: str) -> tuple[int, str]:
    """Runner calls are values; a missing git binary is one more error line."""
    try:
        code, out = git(*args)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return int(code), str(out or "")


def _count(out: str) -> int | None:
    text = out.strip()
    return int(text) if text.isdigit() else None


def _remote_branch(ref: str) -> str | None:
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


def compare_ref(
    ref: str,
    *,
    git: GitRunner,
    offline: bool = False,
    max_commits: int = DEFAULT_COMMIT_LIMIT,
    now: Clock | None = None,
) -> UpdateCheck:
    """Compare HEAD with ``ref`` using only ``git`` (injected) and a clock.

    A remote-tracking ref is fetched first unless ``offline`` is set; offline
    compares against the last fetched state, which may be stale, and never
    touches the network. The ref is resolved after the fetch so ``target`` is
    the commit the check actually saw.
    """
    checked_at = _stamp(now)
    limit = max(0, min(int(max_commits), MAX_COMMIT_LIMIT))

    def failure(
        message: str, *, head: str | None = None, target: str | None = None,
        behind: int = 0, ahead: int = 0,
    ) -> UpdateCheck:
        return UpdateCheck(
            ref=ref, head=head, target=target, behind=behind, ahead=ahead,
            is_downgrade=False, commits=[], checked_at=checked_at, error=message,
        )

    code, head = _run(git, "rev-parse", "HEAD")
    head = head.strip()
    if code != 0 or not head:
        return failure("cannot determine the running HEAD")

    branch = _remote_branch(ref)
    if branch and not offline:
        code, out = _run(git, "fetch", "--quiet", "origin", branch)
        if code != 0:
            return failure(
                f"cannot fetch origin/{branch}: {(out or 'fetch failed').strip()[:160]}",
                head=head,
            )

    # ``^{commit}`` peels an annotated tag to the commit it names, so
    # ``target`` is comparable with ``head`` instead of being a tag-object id.
    code, target = _run(git, "rev-parse", "--verify", f"{ref}^{{commit}}")
    target = target.strip()
    if code != 0 or not target:
        return failure(f"git ref {ref!r} does not resolve", head=head)

    code, out = _run(git, "rev-list", "--count", f"HEAD..{ref}")
    behind = _count(out) if code == 0 else None
    if behind is None:
        return failure(
            f"cannot count commits behind {ref}: {(out or 'rev-list failed').strip()[:160]}",
            head=head, target=target,
        )

    code, out = _run(git, "rev-list", "--count", f"{ref}..HEAD")
    ahead = _count(out) if code == 0 else None
    if ahead is None:
        return failure(
            f"cannot count commits ahead of {ref}: {(out or 'rev-list failed').strip()[:160]}",
            head=head, target=target, behind=behind,
        )

    # Ancestry is the literal definition of a downgrade. Equal commits are
    # "up to date", not a downgrade, even though a commit is its own ancestor.
    code, out = _run(git, "merge-base", "--is-ancestor", ref, "HEAD")
    if code not in (0, 1):
        return failure(
            f"cannot determine whether {ref} is an ancestor of HEAD: "
            f"{(out or 'merge-base failed').strip()[:160]}",
            head=head, target=target, behind=behind, ahead=ahead,
        )
    is_downgrade = code == 0 and target != head

    commits: list[str] = []
    if behind and limit:
        code, out = _run(git, "log", "--oneline", "-n", str(limit), f"HEAD..{ref}")
        if code != 0:
            return failure(
                f"cannot list commits behind {ref}: {(out or 'git log failed').strip()[:160]}",
                head=head, target=target, behind=behind, ahead=ahead,
            )
        commits = [line.strip() for line in out.splitlines() if line.strip()][:limit]

    return UpdateCheck(
        ref=ref, head=head, target=target, behind=behind, ahead=ahead,
        is_downgrade=is_downgrade, commits=commits, checked_at=checked_at,
    )


def check_for_update(
    channel: str | None = None,
    *,
    settings: "Settings | None" = None,
    git: GitRunner | None = None,
    offline: bool = False,
    max_commits: int = DEFAULT_COMMIT_LIMIT,
    now: Clock | None = None,
) -> UpdateCheck:
    """Resolve the configured channel and compare HEAD with it.

    ``channel`` overrides ``updates.channel``; an unresolvable channel is
    reported as an error and never replaced by a guessed ref. Pass ``offline``
    to skip the fetch entirely (no network, last fetched state).
    """
    runner = git if git is not None else default_runner(
        settings.root if settings is not None else None
    )
    resolved = resolve_channel(channel, settings=settings, git=runner)
    if not resolved.ok or resolved.ref is None:
        return UpdateCheck(
            ref=None, head=None, target=None, behind=0, ahead=0,
            is_downgrade=False, commits=[], checked_at=_stamp(now),
            error=resolved.reason or f"cannot resolve channel {resolved.channel!r}",
        )
    return compare_ref(
        resolved.ref, git=runner, offline=offline, max_commits=max_commits, now=now,
    )
