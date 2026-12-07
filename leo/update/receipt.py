"""Durable, human-auditable records of every update attempt.

An update mutates the checkout and then restarts the process that would
otherwise report what happened. If the outcome only lived in memory or in the
chat reply, a failed restart would erase the evidence exactly when it is needed
most. Receipts are therefore plain JSON files on disk:

* ``<LEO_HOME>/update-receipts/<UTC timestamp>-<short id>.json`` - one per
  attempt, append-only in spirit (steps are added, never rewritten away);
* ``latest.json`` - a copy of the newest attempt, so ``/update status`` is one
  read and never has to sort the directory.

Writes are atomic (tmp file + ``os.replace``) and exception-swallowing: a
receipt is observability, and observability must never be able to fail the
mutation it observes. A ``running`` receipt whose owning processes are gone is
reported as ``interrupted`` - the update died without saying goodbye, which is
different from still being in progress.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_log = logging.getLogger("leo.update.receipt")

OUTCOMES = ("running", "success", "failed", "interrupted")
LATEST_NAME = "latest.json"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(moment: datetime | None = None) -> str:
    """Sortable, filename-safe UTC stamp (``20261207T213045Z``)."""
    value = moment or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def iso(moment: datetime | None) -> str:
    return (moment or utcnow()).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def _pid_alive(pid: Any) -> bool:
    """Best-effort liveness check; a receipt must never raise on a bad pid."""
    try:
        value = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if value == os.getpid():
        return True
    if os.name == "nt":  # pragma: no cover - Windows only
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x00100000, False, value)
        if not handle:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON through a sibling tmp file so readers never see half a file."""
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


class Receipt:
    """One update attempt, backed by a JSON file.

    Mutators return ``False`` instead of raising when the write fails. Callers
    keep going: the update itself is more important than its diary.
    """

    def __init__(self, store: "ReceiptStore", path: Path, data: dict[str, Any]) -> None:
        self.store = store
        self.path = Path(path)
        self.data = data

    # -- reads ---------------------------------------------------------------
    @property
    def id(self) -> str:
        return str(self.data.get("id") or "")

    @property
    def outcome(self) -> str:
        return str(self.data.get("outcome") or "")

    def owners(self) -> list[int]:
        """Pids that keep this receipt legitimately ``running``."""
        result: list[int] = []
        for key in ("pid", "supervisor_pid"):
            try:
                value = int(self.data.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                result.append(value)
        return result

    def display(self) -> dict[str, Any]:
        """A copy with a dead ``running`` attempt shown as ``interrupted``.

        The file is not rewritten: only its owner may change it, and the owner
        is gone. Every reader (status, history) gets the same honest answer.
        """
        shown = dict(self.data)
        if self.outcome == "running" and not any(_pid_alive(pid) for pid in self.owners()):
            shown["outcome"] = "interrupted"
            shown["interrupted"] = True
        return shown

    def summary_line(self) -> str:
        shown = self.display()
        pairs = f"{_short(shown.get('from_commit'))}→{_short(shown.get('to_commit'))}"
        flags = []
        if shown.get("verified"):
            flags.append("verified")
        if shown.get("rolled_back"):
            flags.append("rolled back")
        if shown.get("restarted"):
            flags.append("restarted")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        return (
            f"{shown.get('started_at', '?')}  {shown.get('id', '?')}  "
            f"{shown.get('outcome', '?'):<11} {shown.get('branch', '?')} {pairs}{suffix}"
        )

    def detail_text(self) -> str:
        shown = self.display()
        deps = shown.get("deps_ok")
        deps_text = "ok" if deps else ("skipped" if deps is None else "FAILED")
        lines = [
            f"Update {shown.get('id', '?')} · {shown.get('outcome', '?')}",
            f"  branch   {shown.get('branch', '?')}  "
            f"{_short(shown.get('from_commit'))} → {_short(shown.get('to_commit'))}",
            f"  started  {shown.get('started_at', '?')}"
            + (f"  finished {shown.get('finished_at')}" if shown.get("finished_at") else ""),
            f"  verified {'yes' if shown.get('verified') else 'no'}"
            f" · restarted {'yes' if shown.get('restarted') else 'no'}"
            f" · rolled back {'yes' if shown.get('rolled_back') else 'no'}"
            f" · deps {deps_text}",
        ]
        steps = shown.get("steps") or []
        if steps:
            lines.append("  steps    " + "; ".join(
                f"{step.get('name')}={step.get('status')}" for step in steps[-8:]
            ))
        for followup in shown.get("followups") or []:
            lines.append(f"  followup {followup.get('step')}: {followup.get('reason')}")
        if shown.get("interrupted"):
            lines.append("  note     the process that started this update is gone; it never finished")
        lines.append(f"  receipt  {self.path}")
        return "\n".join(lines)

    # -- writes --------------------------------------------------------------
    def _save(self) -> bool:
        return self.store._save(self)

    def step(self, name: str, status: str, detail: str = "", *,
             now: datetime | None = None) -> bool:
        self.data.setdefault("steps", []).append({
            "name": name, "status": status, "detail": detail, "at": iso(now),
        })
        return self._save()

    def followup(self, step: str, reason: str) -> bool:
        self.data.setdefault("followups", []).append({"step": step, "reason": reason})
        return self._save()

    def update(self, **fields: Any) -> bool:
        self.data.update(fields)
        return self._save()

    def finish(self, outcome: str, *, now: datetime | None = None, **fields: Any) -> bool:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown receipt outcome: {outcome!r}")
        self.data.update(fields)
        self.data["outcome"] = outcome
        self.data["finished_at"] = iso(now)
        return self._save()


def _short(commit: Any) -> str:
    text = str(commit or "")
    return text[:7] if text else "?"


class ReceiptStore:
    """Directory of receipts plus the ``latest.json`` pointer."""

    def __init__(self, home: Path) -> None:
        self.home = Path(home)
        self.directory = self.home / "update-receipts"

    # -- paths ---------------------------------------------------------------
    @property
    def latest_path(self) -> Path:
        return self.directory / LATEST_NAME

    def path_for(self, receipt_id: str) -> Path | None:
        for path in self.directory.glob(f"*-{receipt_id}.json"):
            if path.name != LATEST_NAME:
                return path
        return None

    # -- reads ---------------------------------------------------------------
    def load(self, path: Path) -> Receipt | None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("id"):
            return None
        return Receipt(self, Path(path), data)

    def latest(self) -> Receipt | None:
        receipt = self.load(self.latest_path)
        if receipt is not None:
            return receipt
        recent = self.recent(limit=1)
        return recent[0] if recent else None

    def recent(self, limit: int = 10) -> list[Receipt]:
        try:
            paths = sorted(
                (p for p in self.directory.glob("*.json") if p.name != LATEST_NAME),
                key=lambda p: p.name,
                reverse=True,
            )
        except OSError:
            return []
        result: list[Receipt] = []
        for path in paths[: max(1, int(limit))]:
            receipt = self.load(path)
            if receipt is not None:
                result.append(receipt)
        return result

    # -- writes --------------------------------------------------------------
    def create(
        self,
        *,
        branch: str,
        from_commit: str,
        to_commit: str,
        pid: int | None = None,
        now: datetime | None = None,
    ) -> Receipt:
        moment = now or utcnow()
        receipt_id = new_id()
        data: dict[str, Any] = {
            "id": receipt_id,
            "started_at": iso(moment),
            "finished_at": None,
            "from_commit": from_commit,
            "to_commit": to_commit,
            "branch": branch,
            "outcome": "running",
            "steps": [],
            "followups": [],
            "deps_ok": None,
            "restarted": False,
            "verified": False,
            "rolled_back": False,
            # Extra bookkeeping fields: a running receipt is only
            # "interrupted" when every process that could still finish it is
            # gone, and that needs the pids on disk.
            "pid": os.getpid() if pid is None else int(pid),
            "supervisor_pid": None,
        }
        path = self.directory / f"{utc_stamp(moment)}-{receipt_id}.json"
        receipt = Receipt(self, path, data)
        self._write(receipt, update_latest=True)
        return receipt

    def _save(self, receipt: Receipt) -> bool:
        return self._write(receipt, update_latest=False)

    def _write(self, receipt: Receipt, *, update_latest: bool) -> bool:
        """Persist a receipt; failures are logged, never raised."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            _atomic_write(receipt.path, receipt.data)
            if update_latest or self._is_latest(receipt):
                _atomic_write(self.latest_path, receipt.data)
            return True
        except Exception as exc:  # noqa: BLE001 - a receipt never breaks an update
            _log.warning("could not persist update receipt %s: %s", receipt.path, exc)
            return False

    def _is_latest(self, receipt: Receipt) -> bool:
        current = self.load(self.latest_path)
        if current is None:
            return True
        try:
            return str(receipt.data.get("started_at") or "") >= str(current.data.get("started_at") or "")
        except (TypeError, ValueError):
            return False


def load_receipts(home: Path, limit: int = 10) -> list[Receipt]:
    """Small convenience for callers that only have a home directory."""
    return ReceiptStore(home).recent(limit=limit)


def iter_steps(receipt: Receipt) -> Iterable[dict[str, Any]]:
    for step in receipt.data.get("steps") or []:
        if isinstance(step, dict):
            yield step
