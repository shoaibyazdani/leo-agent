"""One cross-process lock for every operation that rewrites the checkout.

Two updaters racing over the same install can interleave ``git merge``/``reset``
and dependency installs and leave the tree in a state neither of them planned.
The lock is advisory and kernel-backed (``flock`` on POSIX, ``msvcrt`` on
Windows), so it disappears when its holder dies - a crashed update never
wedges the next one. The pid/started_at payload in the file is not what makes
the lock safe; it only lets a refusal say *who* holds it and lets a waiting
caller distinguish "still running" from "stale file".
"""

from __future__ import annotations

import errno
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOCK_NAME = "leo-update.lock"

# flock/msvcrt report "someone else holds it" with these; anything else
# (EBADF, EIO) is a real error and must not be disguised as a busy lock.
_BUSY_ERRNOS = {
    errno.EACCES,
    errno.EAGAIN,
    getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
    errno.EDEADLK,
}


class LockHeld(RuntimeError):
    """Another process (or another handle in this one) owns the update lock."""

    def __init__(self, path: Path, holder: dict[str, Any] | None = None) -> None:
        self.path = Path(path)
        self.holder = dict(holder or {})
        pid = self.holder.get("pid")
        started = self.holder.get("started_at")
        if pid:
            owner = f"pid {pid}" + (f" since {started}" if started else "")
        else:
            owner = "another process"
        super().__init__(
            f"another update is already running ({owner}) holding {self.path}"
        )


def lock_path(install_root: Path, home: Path) -> Path:
    """Where the update lock lives for this install.

    A normal checkout keeps it inside ``.git`` so it travels with the
    repository and never shows up as a working-tree change. Worktrees have a
    ``.git`` *file* instead of a directory, and a source export has no ``.git``
    at all; both fall back to the LEO home so the lock still exists.
    """
    git_dir = Path(install_root) / ".git"
    if git_dir.is_dir():
        return git_dir / LOCK_NAME
    return Path(home) / LOCK_NAME


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pid_alive(pid: int | None) -> bool:
    """True when ``pid`` names a live process (best effort, never raises)."""
    try:
        value = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if value == os.getpid():
        return True
    if os.name == "nt":  # pragma: no cover - exercised on Windows only
        import ctypes

        synchronize = 0x00100000
        handle = ctypes.windll.kernel32.OpenProcess(synchronize, False, value)
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT means the process object is still running.
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # It exists; we simply may not signal it.
        return True
    except OSError:
        return False
    return True


class UpdateLock:
    """Exclusive, non-blocking lock held for the whole apply/rollback.

    Deliberately non-blocking: an update that silently waits behind another one
    hides a second operator's intent. A refusal with the holder's pid is the
    honest answer.
    """

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None
        self.holder: dict[str, Any] = {}

    # -- kernel primitives ---------------------------------------------------
    def _try_lock(self, fd: int) -> None:
        if os.name == "nt":  # pragma: no cover - exercised on Windows only
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(self, fd: int) -> None:
        try:
            if os.name == "nt":  # pragma: no cover - Windows only
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass

    # -- holder payload ------------------------------------------------------
    def _read_holder(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _write_holder(self, fd: int) -> None:
        payload = {"pid": os.getpid(), "started_at": _utcnow()}
        data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        self.holder = payload
        os.lseek(fd, 0, os.SEEK_SET)
        os.truncate(fd, 0)
        os.write(fd, data)
        try:
            os.fsync(fd)
        except OSError:
            pass

    # -- public API ----------------------------------------------------------
    def acquire(self) -> "UpdateLock":
        """Take the lock or raise :class:`LockHeld`; never waits."""
        if self._fd is not None:
            raise RuntimeError("update lock is already held by this object")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            # Three attempts: if the recorded holder is dead but the kernel
            # still reports the lock busy, the file content raced with a new
            # owner. Re-reading once or twice resolves that without ever
            # waiting on the lock itself.
            for _ in range(3):
                try:
                    self._try_lock(fd)
                except OSError as exc:
                    if os.name != "nt" and exc.errno not in _BUSY_ERRNOS:
                        raise
                    holder = self._read_holder()
                    if holder and not _pid_alive(holder.get("pid")):
                        # Stale payload from a dead process: the kernel lock
                        # (if any) belongs to someone else or is already gone.
                        continue
                    raise LockHeld(self.path, holder) from None
                self._fd = fd
                self._write_holder(fd)
                return self
            raise LockHeld(self.path, self._read_holder())
        except BaseException:
            if self._fd is not None:
                self.release()
            else:
                os.close(fd)
            raise

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        self._unlock(fd)
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "UpdateLock":
        return self.acquire()

    def __exit__(self, *exc_info: Any) -> None:
        self.release()
