"""The update pipeline: refuse, lock, record, snapshot, move, verify, restart.

This module is deliberately UI-free. It returns plain reports; the slash
command renders them, tests drive them directly, and an automation could do the
same. The order of operations is the safety property:

1. preconditions and fast-forward check (read-only),
2. exclusive lock (a second updater refuses instead of racing),
3. durable receipt (so a dead process still leaves an explanation),
4. database snapshot (a code rollback must not lose data),
5. ``git merge --ff-only``,
6. dependency install - a failure stops here, *no restart*,
7. detached verification supervisor, then the restart.

Nothing after step 5 is allowed to claim more than it knows: an update that has
not been confirmed by the supervisor is reported unverified, and one whose
supervisor could not be spawned says so.
"""

from __future__ import annotations

from .progress import stage

import os
import shutil
import signal
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .guard import (
    GitRunner,
    UpdateRefused,
    parse_status,
    plan_update,
    untracked_collisions,
)
from .lock import LockHeld, UpdateLock, lock_path
from .receipt import ReceiptStore, utcnow
from .rotation import _prune
from .snapshot import KEEP_DEFAULT, inventory_snapshot_dir, snapshot_database
from . import space, verify

# Receipt step names, kept stable so status/history and the standalone
# supervisor describe the same pipeline.
STEPS = ("guard", "snapshot", "merge", "deps", "verify", "restart", "rollback")


@dataclass
class UpdateDeps:
    """Everything the manager touches outside its own modules.

    Tests inject fakes; the slash command injects LEO's real helpers. Defaults
    exist so a caller only has to provide the root, the home and git.
    """

    install_root: Path
    home: Path
    git: GitRunner
    restart_targets: Callable[[], tuple[list[str], str]] | None = None
    spawn_restart: Callable[[list[str], int], bool] | None = None
    db_path: Callable[[], Path | None] | None = None
    now: Callable[[], datetime] = utcnow
    popen: Callable[..., Any] | None = None
    which: Callable[[str], str | None] | None = None
    install_deps: Callable[[Path], tuple[bool, str]] | None = None
    restart_delay: Callable[[], int] | None = None


@dataclass
class UpdateReport:
    """Outcome of one manager call, rendered verbatim by the command layer."""

    ok: bool
    updated: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)


def _venv_python(root: Path) -> Path:
    """The install's interpreter; Windows venvs use Scripts/python.exe."""
    if os.name == "nt":  # pragma: no cover - Windows only
        return Path(root) / ".venv" / "Scripts" / "python.exe"
    return Path(root) / ".venv" / "bin" / "python"


def _install_deps_default(root: Path) -> tuple[bool, str]:
    """Reinstall the editable package into the install's venv.

    Same command the command layer used before, so an operator's existing
    habits and service files keep working.
    """
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
            ["uv", "pip", "install", "--python", str(_venv_python(root)), "-e", "."],
            cwd=str(root), capture_output=True, text=True, timeout=900, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"dependency install failed: {exc}"
    if done.returncode == 0:
        return True, "dependencies reinstalled"
    tail = ((done.stderr or done.stdout or "").strip().splitlines() or ["no output"])[-5:]
    return False, " | ".join(tail)[:500]


def _desktop_commands(root: Path, changed: tuple[str, ...]) -> list[list[str]] | None:
    """npm commands a changed renderer needs, or None when no rebuild runs.

    One predicate for both the rebuild itself and the space budget: a plan
    that guessed differently from the build would be worse than no plan.
    """
    renderer = root / "leo/interfaces/desktop"
    if not (renderer / "assets/app/main.js").is_file():
        return None
    if not any(path.startswith("leo/interfaces/desktop/") or
               path == "leo/interfaces/static/ui/updates.js" for path in changed):
        return None
    commands = [["run", "build"]]
    if not (renderer / "node_modules").is_dir() or any(
        path in changed for path in (
            "leo/interfaces/desktop/package.json", "leo/interfaces/desktop/package-lock.json",
        )
    ):
        commands.insert(0, ["ci", "--no-audit", "--no-fund"])
    return commands


def _rebuild_desktop(root: Path, changed: tuple[str, ...]) -> None:
    """Refresh a previously built desktop renderer when its sources change."""
    commands = _desktop_commands(root, changed)
    if commands is None:
        return
    renderer = root / "leo/interfaces/desktop"
    stage("desktop")
    npm = shutil.which("npm")
    if not npm:
        raise FileNotFoundError("npm is required to rebuild the desktop UI")
    for args in commands:
        subprocess.run(
            [npm, *args], cwd=renderer, capture_output=True, timeout=900, check=True,
        )


def _uv_cache_dir() -> Path | None:
    """Where uv downloads distributions: it may not be the install's volume."""
    explicit = os.environ.get("UV_CACHE_DIR")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_CACHE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".cache") / "uv"


def _npm_cache_dir() -> Path | None:
    """Where npm keeps its download cache (usually the operator's home)."""
    explicit = os.environ.get("npm_config_cache")
    return Path(explicit) if explicit else Path.home() / ".npm"


def _cache_writes(
    cache: Path | None, root: Path, purpose: str, amount: int,
) -> list[tuple[Path, str, int]]:
    """Charge a package-cache allowance to its own volume when it differs.

    uv and npm download outside the checkout. When the cache shares the
    checkout's filesystem the install allowance already covers the combined
    writes (a documented approximation); on a different volume the cache
    needs its own headroom or a download can fill that disk while the
    checkout still looks free.
    """
    if cache is None or amount <= 0:
        return []
    if space.filesystem_id(cache) == space.filesystem_id(root):
        return []
    return [(Path(cache), purpose, int(amount))]


def _terminate(pid: int | None) -> None:
    """Best-effort stop of a supervisor that is no longer needed."""
    if not pid or int(pid) == os.getpid():
        return
    try:
        os.kill(int(pid), signal.SIGTERM)
    except (OSError, ValueError):
        pass


def _manual_restart_hint(units: list[str]) -> str:
    """How to restart the service by hand, matching this host's supervisor."""
    from leo.service_control import resolve_target

    manager = resolve_target().manager
    if manager == "launchd":
        return "launchctl kickstart -k " + " ".join(
            f"gui/{os.getuid()}/{unit}" for unit in units
        )
    if manager == "desktop":
        # The desktop shell owns the backend: there is no shell command that
        # bounces it, so point at the two ways the operator actually restarts it.
        return "send /restart in LEO (or use Reload backend in the LEO Agent app)"
    if manager == "systemd":
        return "systemctl restart " + " ".join(units)
    return "restart the process that runs 'leo serve' manually"


def _manual_deps_command(root: Path, units: list[str] | None = None) -> str:
    command = f"cd {root} && uv pip install --python {_venv_python(root)} -e ."
    if units:
        command += " && " + _manual_restart_hint(units)
    else:
        command += " && /restart"
    return command


class UpdateManager:
    """One install's updater. Stateless apart from its injected dependencies."""

    def __init__(self, deps: UpdateDeps) -> None:
        self.deps = deps

    # -- small accessors -----------------------------------------------------
    @property
    def root(self) -> Path:
        return Path(self.deps.install_root)

    @property
    def home(self) -> Path:
        return Path(self.deps.home)

    def _now(self) -> datetime:
        return self.deps.now()

    def _which(self, name: str) -> str | None:
        return (self.deps.which or shutil.which)(name)

    def _can_restart(self) -> bool:
        """True if this host's supervisor (systemd, launchd or the desktop shell)."""
        from leo.service_control import resolve_target
        target = resolve_target()
        if target.manager == "launchd":
            return self._which("launchctl") is not None
        if target.manager == "systemd":
            return self._which("systemctl") is not None
        if target.manager == "desktop":
            # resolve_target only names it when the shell's pid file exists;
            # the backend asks the shell to restart it by writing a marker.
            return True
        return False

    def _lock(self) -> UpdateLock:
        return UpdateLock(lock_path(self.root, self.home))

    def _units(self) -> tuple[list[str], str]:
        return self.deps.restart_targets() if self.deps.restart_targets else ([], "none")

    def _delay(self) -> int:
        try:
            return max(1, int(self.deps.restart_delay() if self.deps.restart_delay else 3))
        except (TypeError, ValueError):
            return 3

    # -- read-only check -----------------------------------------------------
    def check(self) -> UpdateReport:
        """Report available updates without touching the checkout or a receipt."""
        try:
            # A check is read-only: local changes or a feature branch are
            # facts to report, never a reason to hide available updates.
            target = plan_update(
                self.root, self.deps.git,
                allow_local_changes=True, allow_feature_branch=True,
            )
        except UpdateRefused as exc:
            return UpdateReport(False, False, str(exc), {**exc.data, "updated": False})

        data = {**target.as_data(), "updated": False,
                "commits": list(target.commits)}
        if target.behind == 0:
            return UpdateReport(
                True, False,
                f"Already up to date on {target.branch} ({target.head_short}).",
                data,
            )
        commits = "\n".join(f"  • {line}" for line in target.commits[:8])
        more = "\n  …" if target.behind > len(target.commits) else ""
        return UpdateReport(
            True, False,
            f"{target.behind} update(s) available on {target.branch}:\n{commits}{more}"
            "\n\nSend /update apply to install and restart.",
            data,
        )

    # -- apply ---------------------------------------------------------------
    def apply(
        self,
        *,
        no_snapshot: bool = False,
        snapshot_keep: int = KEEP_DEFAULT,
        snapshot_compress: bool = False,
        target_ref: str | None = None,
        channel: str | None = None,
        offline: bool = False,
        stash: bool = False,
        switch_main: bool = False,
    ) -> UpdateReport:
        """Run the guarded pipeline, optionally against a resolved channel ref.

        ``target_ref`` is the ref the channel layer verified; ``channel`` is
        only its name, recorded in the receipt so a later reader knows which
        promise was followed. ``offline`` keeps the guard from fetching.
        ``stash`` parks blocking local work (tracked changes in a git stash,
        colliding untracked files in a park directory) and restores the stash
        after the fast-forward. ``switch_main`` moves a clean checkout from a
        feature branch to ``main`` before the guard runs.
        """
        if type(snapshot_keep) is not int or not 1 <= snapshot_keep <= 100:
            return UpdateReport(False, False, "snapshot_keep must be an integer from 1 to 100")
        lock = self._lock()
        try:
            lock.acquire()
        except LockHeld as exc:
            return UpdateReport(
                False, False,
                f"Update refused: {exc}. Wait for it to finish; remove the lock "
                "only if you are sure no updater is running.",
                {"updated": False, "locked": True, "holder": exc.holder},
            )
        try:
            return self._apply_locked(
                snapshot_keep=snapshot_keep, snapshot_compress=snapshot_compress,
                no_snapshot=no_snapshot, target_ref=target_ref,
                channel=channel, offline=offline, stash=stash,
                switch_main=switch_main,
            )
        finally:
            lock.release()

    def _switch_to_main(self, root: Path) -> str | None:
        """Move the checkout to main; returns the branch left behind.

        Git itself refuses when local work would be overwritten, so that
        refusal is reported with its own reason and the --stash remedy.
        """
        code, before = self.deps.git("rev-parse", "--abbrev-ref", "HEAD", cwd=root)
        previous = before.strip() if code == 0 and before.strip() else None
        if previous == "main":
            return None
        code, out = self.deps.git("switch", "main", cwd=root)
        if code != 0:
            first = (out or "git switch failed").splitlines()[0][:160]
            raise UpdateRefused(
                f"Could not switch the checkout to main ({first}). "
                "Commit or stash local work first (/update --stash).",
                data={"updated": False, "switched": False, "branch": previous},
            )
        # A detached HEAD has no branch name to show; the receipt still records
        # that the checkout was moved.
        return None if previous == "HEAD" else previous

    def _park_for_switch(
        self, root: Path, home: Path, now: datetime
    ) -> dict[str, Any]:
        """Park what blocks a branch switch: tracked work and colliding untracked.

        Used when ``--stash`` was requested and the checkout must move to main
        but git refuses because local changes would be overwritten. The stash is
        restored after the update by the same path that handles a normal park.
        """
        stamp = now.strftime("%Y%m%d-%H%M%S")
        parked: dict[str, Any] = {}
        code, status_out = self.deps.git("status", "--porcelain", cwd=root)
        if code != 0:
            return {
                "error": "Update refused: cannot read the working tree "
                f"({status_out[:160]})."
            }
        tree = parse_status(status_out)
        if tree.tracked:
            label = f"leo-update-autostash-{stamp}"
            code, out = self.deps.git("stash", "push", "-m", label, cwd=root)
            if code != 0:
                first = (out or "git stash failed").splitlines()[0][:160]
                return {
                    "error": "Update refused: could not stash local changes "
                    f"({first}). Nothing was changed."
                }
            parked["stash"] = label
        if tree.untracked:
            code, incoming = self.deps.git(
                "diff", "--name-only", "HEAD", "origin/main", cwd=root
            )
            collisions = (
                untracked_collisions(tree.untracked, tuple(incoming.splitlines()))
                if code == 0
                else ()
            )
            park_root = Path(home) / "update-parked" / stamp
            moved: list[str] = []
            for rel in collisions:
                source = Path(root) / rel.rstrip("/")
                destination = park_root / rel.rstrip("/")
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(destination))
                except OSError as exc:
                    return {
                        "error": (
                            f"Update refused: could not park untracked {rel!r} "
                            f"({exc}). Already parked under {park_root}."
                        ),
                        "parked_dir": str(park_root),
                        "parked": moved,
                    }
                moved.append(rel)
            if moved:
                parked["parked_dir"] = str(park_root)
                parked["parked"] = moved
        return parked

    def _park_local_changes(
        self, root: Path, home: Path, target: Any, now: datetime
    ) -> dict[str, Any]:
        """Move blocking local work aside before a fast-forward.

        Tracked changes go to a named git stash (restored after the merge),
        colliding untracked paths to a timestamped park directory outside the
        checkout. Nothing is deleted: a failed update leaves both intact and
        the receipt names them.
        """
        stamp = now.strftime("%Y%m%d-%H%M%S")
        parked: dict[str, Any] = {}
        if target.tracked_changes:
            label = f"leo-update-autostash-{stamp}"
            code, out = self.deps.git("stash", "push", "-m", label, cwd=root)
            if code != 0:
                first = (out or "git stash failed").splitlines()[0][:160]
                return {
                    "error": "Update refused: could not stash local changes "
                    f"({first}). Nothing was changed."
                }
            parked["stash"] = label
        if target.untracked_collisions:
            park_root = Path(home) / "update-parked" / stamp
            moved: list[str] = []
            for rel in target.untracked_collisions:
                source = Path(root) / rel.rstrip("/")
                destination = park_root / rel.rstrip("/")
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(destination))
                except OSError as exc:
                    return {
                        "error": (
                            f"Update refused: could not park untracked {rel!r} "
                            f"({exc}). Already parked under {park_root}; "
                            "nothing was merged."
                        ),
                        "parked_dir": str(park_root),
                        "parked": moved,
                    }
                moved.append(rel)
            parked["parked_dir"] = str(park_root)
            parked["parked"] = moved
        return parked

    def _apply_locked(
        self,
        *,
        snapshot_keep: int,
        snapshot_compress: bool,
        no_snapshot: bool,
        target_ref: str | None = None,
        channel: str | None = None,
        offline: bool = False,
        stash: bool = False,
        switch_main: bool = False,
    ) -> UpdateReport:
        root, home = self.root, self.home
        now = self._now()

        # The lock only covers the pipeline itself, not the detached verifier
        # that keeps watching after apply returns. A second apply while the
        # previous update is still being verified would race two supervisors
        # (each able to reset/restart) - refuse until the first one resolves.
        store = ReceiptStore(home)
        previous = store.latest()
        if previous is not None and previous.display().get("outcome") == "running":
            return UpdateReport(
                False, False,
                f"Update refused: update {previous.id} is still running or waiting "
                f"for verification ({previous.path}). Check '/update status' and "
                "retry when it finishes.",
                {"updated": False, "receipt_id": previous.id, "running": True},
            )

        switched_from: str | None = None
        parked: dict[str, Any] = {}

        def switch() -> None:
            nonlocal switched_from
            switched_from = self._switch_to_main(root)

        if switch_main:
            try:
                switch()
            except UpdateRefused as exc:
                return UpdateReport(False, False, str(exc), {**exc.data, "updated": False})

        try:
            target = plan_update(
                root, self.deps.git, target_ref=target_ref,
                channel=channel, offline=offline, allow_local_changes=stash,
            )
        except UpdateRefused as exc:
            if not exc.data.get("needs_switch_main") or switch_main:
                return UpdateReport(False, False, str(exc), {**exc.data, "updated": False})
            # The target is main while the checkout sits on a feature branch.
            # The update is already approved, so take the documented remedy
            # instead of stalling: switch to main and judge again once.
            try:
                switch()
            except UpdateRefused as switch_exc:
                if not stash:
                    return UpdateReport(
                        False, False, str(switch_exc), {**switch_exc.data, "updated": False}
                    )
                # --stash asked for local work to be parked: do it *before*
                # retrying the switch, or a conflicting change would refuse
                # the switch and the remedy in the message would not exist.
                parked = self._park_for_switch(root, home, now)
                if parked.get("error"):
                    return UpdateReport(
                        False, False, str(parked["error"]), {**parked, "updated": False}
                    )
                try:
                    switch()
                except UpdateRefused as retry:
                    return UpdateReport(
                        False, False, str(retry), {**retry.data, **parked, "updated": False}
                    )
            try:
                target = plan_update(
                    root, self.deps.git, target_ref=target_ref,
                    channel=channel, offline=offline, allow_local_changes=stash,
                )
            except UpdateRefused as retry:
                return UpdateReport(
                    False, False, str(retry), {**retry.data, **parked, "updated": False}
                )

        if target.behind == 0:
            return UpdateReport(
                True, False,
                f"Already up to date on {target.label} ({target.head_short}).",
                {**target.as_data(), "updated": False,
                 **({"switched_from": switched_from} if switched_from else {})},
            )

        # -- space headroom --------------------------------------------------
        # The earliest point where both the volume set and the work are known:
        # the lock is held, the target is resolved, and nothing has been
        # parked, staged or merged yet. A checkout/database/venv write that
        # fills a disk mid-update is far worse than a refusal here.
        db_path = self.deps.db_path() if self.deps.db_path else None
        measurable = db_path is not None and space.database_footprint(db_path) is not None
        extra_writes: list[tuple[Path, str, int]] = []
        desktop = _desktop_commands(root, target.changed_files)
        if desktop:
            desktop_bytes = (
                space.DESKTOP_CI_ALLOWANCE_BYTES if desktop[0][0] == "ci"
                else space.DESKTOP_BUILD_ALLOWANCE_BYTES
            )
            extra_writes.append((root, "desktop rebuild (allowance)", desktop_bytes))
            if desktop[0][0] == "ci":
                extra_writes.extend(_cache_writes(
                    _npm_cache_dir(), root, "desktop cache (allowance)", desktop_bytes,
                ))
        if target.deps_moved:
            extra_writes.extend(_cache_writes(
                _uv_cache_dir(), root, "dependency cache (allowance)",
                space.DEPS_ALLOWANCE_BYTES,
            ))
        # A configured but missing/unreadable database is the snapshot layer's
        # refusal to make (its own precise reason and receipt); this plan still
        # covers the checkout/stash/park/deps writes that precede that refusal.
        if measurable or no_snapshot:
            plan = space.plan_update_space(
                root=root, home=home, db_path=db_path,
                snapshot=not no_snapshot, compress=snapshot_compress,
                git=self.deps.git, target_ref=target.target,
                tracked_changes=target.tracked_changes,
                untracked_collisions=target.untracked_collisions,
                deps_moved=target.deps_moved, extra_writes=extra_writes,
            )
        else:
            plan = space.plan_update_space(
                root=root, home=home, db_path=None,
                snapshot=False, compress=snapshot_compress,
                git=self.deps.git, target_ref=target.target,
                tracked_changes=target.tracked_changes,
                untracked_collisions=target.untracked_collisions,
                deps_moved=target.deps_moved, extra_writes=extra_writes,
            )
        if not plan.ok:
            if parked:
                where = parked.get("stash") or parked.get("parked_dir") or "park directory"
                remedy = (
                    f"Your local work was parked first ({where}); restore it "
                    "after freeing space."
                )
            else:
                remedy = "Nothing was changed; free space and retry."
            return UpdateReport(
                False, False,
                f"Update refused: not enough disk headroom. {plan.reason()}. {remedy}",
                {**target.as_data(), "updated": False,
                 **({"parked": parked} if parked else {}),
                 "space": {**plan.as_dict(),
                           "snapshots": inventory_snapshot_dir(home).as_dict()}},
            )

        if stash and not parked and (target.tracked_changes or target.untracked_collisions):
            parked = self._park_local_changes(root, home, target, now)
            if parked.get("error"):
                return UpdateReport(
                    False, False, str(parked["error"]),
                    {**parked, "updated": False},
                )
            try:
                # The ref was just fetched; judge the now-clean tree offline.
                target = plan_update(
                    root, self.deps.git, target_ref=target_ref,
                    channel=channel, offline=True,
                )
            except UpdateRefused as exc:
                return UpdateReport(
                    False, False, str(exc), {**exc.data, **parked, "updated": False}
                )

        receipt = store.create(
            branch=target.branch, from_commit=target.head,
            to_commit=target.target, now=now,
        )
        if target.channel:
            receipt.update(channel=target.channel, target_ref=target.remote_ref)
        receipt.step(
            "guard", "ok",
            f"{target.head_short} -> {target.target_short} "
            f"({target.behind} commit(s) from {target.remote_ref})",
            now=now,
        )
        if parked:
            receipt.update(parked=parked)
        if switched_from:
            receipt.update(switched_from=switched_from)
        base: dict[str, Any] = {
            "root": str(root), "branch": target.branch, "channel": target.channel,
            "ref": target.remote_ref, "behind": target.behind,
            "commits": list(target.commits), "head": target.target_short,
            "receipt": str(receipt.path), "receipt_id": receipt.id, "updated": False,
        }
        if parked:
            base["parked"] = parked
        if switched_from:
            base["switched_from"] = switched_from
        space_data = {
            **plan.as_dict(),
            "snapshots": inventory_snapshot_dir(home).as_dict(),
        }
        base["space"] = space_data
        receipt.update(
            space=space_data, snapshot_keep=snapshot_keep,
            snapshots_pruned=0, pruned_snapshot_names=[],
        )

        # -- snapshot --------------------------------------------------------
        snapshot_path: Path | None = None
        if no_snapshot:
            receipt.followup(
                "snapshot",
                "--no-snapshot was passed: there is no database copy for this update",
            )
            receipt.step("snapshot", "skipped", "explicit --no-snapshot", now=now)
        else:
            db_path = self.deps.db_path() if self.deps.db_path else None
            stage("snapshot")
            result = snapshot_database(
                db_path, home, target.head, now=now,
                keep=None, compress=snapshot_compress,
            )
            if not result.ok:
                receipt.step("snapshot", "failed", result.reason, now=now)
                receipt.finish("failed", now=now)
                return UpdateReport(
                    False, False,
                    f"Update stopped: could not snapshot the database ({result.reason}). "
                    "Nothing was changed. Re-run as '/update apply --no-snapshot' only if "
                    "you accept that a failed update cannot restore the database.",
                    {**base, "snapshot": None, "snapshot_error": result.reason},
                )
            snapshot_path = result.path
            receipt.update(rollback_name=snapshot_path.name, snapshot_keep=snapshot_keep,
                           snapshots_pruned=0, pruned_snapshot_names=[])
            receipt.step(
                "snapshot", "ok",
                f"{result.path.name} ({result.size} bytes, rotation deferred)",
                now=now,
            )
        base["snapshot"] = str(snapshot_path) if snapshot_path else None

        # -- move the code ---------------------------------------------------
        stage("merge")
        code, out = self.deps.git("merge", "--ff-only", target.remote_ref, cwd=root)
        if code != 0:
            first = out.splitlines()[0] if out else "history diverged"
            receipt.step("merge", "failed", first, now=now)
            receipt.finish("failed", now=now)
            lowered = out.lower()
            if "no space left" in lowered or "disk quota exceeded" in lowered:
                if snapshot_path:
                    kept = f"The database snapshot {snapshot_path.name} is intact and "
                else:
                    kept = "No database snapshot was taken, and "
                return UpdateReport(
                    False, False,
                    f"Update stopped: the disk filled while writing the new checkout "
                    f"({first}). {kept}LEO was NOT restarted. Free space, inspect "
                    f"'git status' in {root}, then retry or reset manually.",
                    base,
                )
            return UpdateReport(
                False, False,
                f"Update stopped: {target.label} cannot be fast-forwarded ({first}). "
                "Nothing was changed.",
                base,
            )
        receipt.step("merge", "ok", f"fast-forwarded to {target.target_short}", now=now)

        if parked.get("stash"):
            # Restore the operator's tracked work on top of the new code. Apply
            # (not pop) first so a conflict leaves the stash intact; a clean
            # apply is then dropped.
            code, out = self.deps.git("stash", "apply", cwd=root)
            if code == 0:
                self.deps.git("stash", "drop", cwd=root)
                receipt.step(
                    "restore", "ok", f"restored {parked['stash']}", now=now
                )
            else:
                # Undo the partial application and stop before any restart: the
                # merged code is on disk, but the operator's work must be
                # resolved by a human, not silently dropped into the tree.
                self.deps.git("checkout", "--", ".", cwd=root)
                receipt.step(
                    "restore", "failed",
                    f"{parked['stash']}: {out.splitlines()[0][:160] if out else 'conflict'}",
                    now=now,
                )
                receipt.finish("failed", now=now)
                return UpdateReport(
                    False, True,
                    f"Code moved to {target.target_short}, but your stashed changes "
                    f"could not be restored (stash '{parked['stash']}' is intact and "
                    f"LEO was NOT restarted). Resolve them in {root} with "
                    "'git stash pop'.",
                    {**base, "updated": True, "restored": False,
                     "stash": parked["stash"]},
                )

        # -- dependencies: failure means NO restart --------------------------
        deps_ok = True
        if target.deps_moved:
            stage("deps")
            deps_ok, deps_detail = (self.deps.install_deps or _install_deps_default)(root)
            receipt.update(deps_ok=deps_ok)
            receipt.step("deps", "ok" if deps_ok else "failed", deps_detail, now=now)
            if not deps_ok:
                receipt.finish("failed", now=now)
                units, _ = self._units()
                return UpdateReport(
                    False, True,
                    f"Code moved to {target.target_short}, but dependency install FAILED "
                    f"({deps_detail}). LEO was NOT restarted. Fix it manually: "
                    f"{_manual_deps_command(root, units)}",
                    {**base, "updated": True, "deps_ok": False, "restarted": False},
                )
        else:
            receipt.step("deps", "skipped", "dependencies unchanged", now=now)
        try:
            _rebuild_desktop(root, target.changed_files)
        except (OSError, subprocess.SubprocessError) as exc:
            receipt.step("deps", "failed", f"Desktop build failed: {exc}", now=now)
            receipt.finish("failed", now=now, deps_ok=False)
            detail = f"{getattr(exc, 'stderr', '') or ''} {exc}".lower()
            exhausted = space.is_disk_full(exc) or "no space left" in detail
            message = (
                "Code updated, but the desktop build ran out of disk space. Free space, "
                "then run npm ci and npm run build in leo/interfaces/desktop before "
                "restarting LEO."
                if exhausted else
                "Code updated, but the desktop build failed. Run npm ci and npm run build "
                "in leo/interfaces/desktop before restarting LEO."
            )
            return UpdateReport(
                False, True, message,
                {**base, "updated": True, "deps_ok": False, "restarted": False},
            )
        base["deps_ok"] = deps_ok

        # -- verify supervisor + restart ------------------------------------
        units, source = self._units()
        delay = self._delay()
        can_restart = bool(units) and self._can_restart()
        if not can_restart:
            reason = "no service units to restart" if not units else "no service manager available"
            receipt.step("restart", "skipped", reason, now=now)
            receipt.finish("success", now=now, verified=False)
            if snapshot_path is not None:
                removed = _prune(snapshot_path.parent, snapshot_keep, snapshot_path)
                receipt.update(snapshots_pruned=len(removed), pruned_snapshot_names=removed)
            return UpdateReport(
                True, True,
                f"Updated {target.label} by {target.behind} commit(s) → "
                f"{target.target_short}. New code is on disk but LEO was not restarted "
                f"({reason}). Send /restart to load it.",
                {**base, "updated": True, "restarted": False, "verified": False,
                 "units": units, "restart_source": source},
            )

        stage("verify")
        supervisor = verify.start_supervisor(
            home=home,
            receipt_id=receipt.id,
            receipt_path=receipt.path,
            latest_path=store.latest_path,
            install_root=root,
            pre_commit=target.head,
            units=list(units),
            deps_moved=target.deps_moved,
            python=str(_venv_python(root)),
            restart_delay=delay,
            popen=self.deps.popen,
        )
        if supervisor.started:
            receipt.update(supervisor_pid=supervisor.pid)
            receipt.step(
                "verify", "watching",
                f"{supervisor.health_url} for {int(supervisor.timeout)}s "
                f"({supervisor.script.name})",
                now=now,
            )
        else:
            receipt.followup(
                "verify", f"verification supervisor could not be spawned ({supervisor.script})",
            )
            receipt.step("verify", "failed", "supervisor spawn failed", now=now)

        stage("restart")
        restarted = bool((self.deps.spawn_restart or (lambda _u, _d: False))(
            list(units), delay,
        ))
        receipt.update(restarted=restarted)
        receipt.step(
            "restart", "scheduled" if restarted else "failed",
            f"{source} in {delay}s" if restarted else f"could not schedule restart ({source})",
            now=now,
        )
        common = {
            **base, "updated": True, "restarted": restarted,
            "verified": False, "units": units, "restart_source": source,
            "restart_delay": delay,
        }
        if restarted and supervisor.started:
            # The receipt stays ``running`` on purpose: only the detached
            # supervisor knows whether the new process became healthy.
            return UpdateReport(
                True, True,
                f"Updated {target.label} by {target.behind} commit(s) → "
                f"{target.target_short}. ♻️ Restarting LEO and verifying: /health must "
                f"recover within {int(supervisor.timeout)}s or the update rolls back to "
                f"{target.head_short}. Receipt {receipt.id}.",
                {**common, "supervisor_pid": supervisor.pid,
                 "health_url": supervisor.health_url,
                 "verify_timeout": supervisor.timeout},
            )
        if restarted:
            receipt.finish("success", now=now, verified=False)
            return UpdateReport(
                True, True,
                f"Updated {target.label} by {target.behind} commit(s) → "
                f"{target.target_short}. ♻️ Restarting LEO. The verification supervisor "
                "was unavailable, so this update is NOT verified.",
                common,
            )

        # Restart could not be scheduled: stop the now-pointless supervisor
        # (it would otherwise roll back code that is not even loaded yet).
        if supervisor.started:
            _terminate(supervisor.pid)
            receipt.update(supervisor_pid=None)
            receipt.step("verify", "cancelled", "no restart was scheduled", now=now)
        receipt.finish("success", now=now, verified=False)
        return UpdateReport(
            True, True,
            f"Updated {target.label} by {target.behind} commit(s) → "
            f"{target.target_short}. New code is on disk but the restart could not "
            f"be scheduled ({source}). Send /restart to load it.",
            common,
        )

    # -- status / history ----------------------------------------------------
    def status(self) -> UpdateReport:
        store = ReceiptStore(self.home)
        receipt = store.latest()
        if receipt is None:
            return UpdateReport(
                True, False,
                "No update receipts yet. /update apply creates one.",
                {"receipt": None},
            )
        shown = receipt.display()
        return UpdateReport(
            True, bool(shown.get("verified")),
            receipt.detail_text(),
            {"receipt": shown, "receipt_id": receipt.id, "path": str(receipt.path)},
        )

    def history(self, limit: int = 10) -> UpdateReport:
        receipts = ReceiptStore(self.home).recent(limit=max(1, min(int(limit), 100)))
        if not receipts:
            return UpdateReport(True, False, "No update receipts yet.", {"receipts": []})
        lines = [f"Recent updates ({len(receipts)}):"]
        lines.extend(f"  {receipt.summary_line()}" for receipt in receipts)
        return UpdateReport(
            True, any(r.outcome == "success" for r in receipts),
            "\n".join(lines), {"receipts": [r.display() for r in receipts]},
        )

    # -- manual rollback -----------------------------------------------------
    def rollback(self, *, confirmed: bool) -> UpdateReport:
        """Reset to the pre-update commit of the latest successful receipt.

        Explicit confirmation is required because this discards whatever is in
        the working tree and moves the branch backwards - exactly the operation
        the automatic guard refuses to perform silently.
        """
        if not confirmed:
            return UpdateReport(
                False, False,
                "Rollback rewrites the checkout to the pre-update commit. "
                "Re-send '/update rollback yes' to confirm.",
                {"updated": False, "confirmed": False},
            )
        lock = self._lock()
        try:
            lock.acquire()
        except LockHeld as exc:
            return UpdateReport(
                False, False, f"Rollback refused: {exc}.",
                {"updated": False, "locked": True, "holder": exc.holder},
            )
        try:
            return self._rollback_locked()
        finally:
            lock.release()

    def _rollback_locked(self) -> UpdateReport:
        root = self.root
        store = ReceiptStore(self.home)
        latest = store.latest()
        if latest is not None and latest.display().get("outcome") == "running":
            return UpdateReport(
                False, False,
                f"Rollback refused: update {latest.id} is still running "
                f"({latest.path}). Wait for it to finish.",
                {"updated": False, "receipt_id": latest.id},
            )

        chosen = next(
            (r for r in store.recent(limit=100)
             if r.outcome == "success" and r.data.get("from_commit")),
            None,
        )
        if chosen is None:
            return UpdateReport(
                False, False,
                "Rollback refused: no successful update receipt records a "
                "pre-update commit.",
                {"updated": False},
            )
        target_commit = str(chosen.data["from_commit"])

        code, dirty = self.deps.git("status", "--porcelain", cwd=root)
        if code != 0:
            return UpdateReport(
                False, False, f"Cannot read the working tree: {dirty[:160]}",
                {"updated": False},
            )
        if dirty:
            return UpdateReport(
                False, False,
                f"{len(dirty.splitlines())} uncommitted change(s) in {root}. Commit or "
                "stash them before rolling back.",
                {"updated": False, "dirty_files": len(dirty.splitlines())},
            )
        code, _ = self.deps.git("cat-file", "-e", f"{target_commit}^{{commit}}", cwd=root)
        if code != 0:
            return UpdateReport(
                False, False,
                f"Rollback refused: commit {target_commit[:7]} is no longer in this "
                "repository (garbage-collected or another clone?).",
                {"updated": False},
            )
        code, current = self.deps.git("rev-parse", "HEAD", cwd=root)
        current = current.strip()
        code, changed = self.deps.git(
            "diff", "--name-only", f"{target_commit}..{current}", cwd=root,
        )
        deps_hint = ""
        if any(name in changed.splitlines() for name in (
            "pyproject.toml", "uv.lock", "requirements.txt", "install.sh",
        )):
            deps_hint = (
                " Dependencies changed between the two commits: reinstall with "
                f"`cd {root} && uv pip install --python .venv/bin/python -e .`."
            )

        stage("rollback")
        code, out = self.deps.git("reset", "--hard", target_commit, cwd=root)
        if code != 0:
            first = out.splitlines()[0] if out else "git reset failed"
            return UpdateReport(
                False, False, f"Rollback FAILED: {first}",
                {"updated": False, "target": target_commit[:7]},
            )
        return UpdateReport(
            True, True,
            f"Rolled back to {target_commit[:7]} (pre-update commit of receipt "
            f"{chosen.id}).{deps_hint} Send /restart to load the old code.",
            {"updated": True, "from": current[:7], "to": target_commit[:7],
             "receipt_id": chosen.id},
        )
