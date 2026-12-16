#!/usr/bin/env python3
"""Clean-host restore drill for LEO's durable state.

This is a rehearsal, not a recovery: it builds a synthetic LEO home in a
temporary directory, takes a verified update snapshot of its SQLite database,
and stages that snapshot into a *new* temporary home through the same
``leo.update.snapshot.restore_snapshot`` function the maintenance CLI uses
(``leo maintenance restore-snapshot``).  It then compares the recovery point
with what came back:

* per-table row counts (snapshot vs restored vs the original fixture),
* ``PRAGMA integrity_check`` and ``PRAGMA foreign_key_check``,
* SHA-256 for authored skill documents, chat attachments and workspace files,
* the paused schedule, which must stay paused and must not create a task.

It also proves the two refusals an operator depends on: an existing
destination is never overwritten, and an altered archive is rejected without
publishing a partial database.

Safety properties of the drill itself:

* every path it touches lives under one fresh temporary directory (or the
  ``workdir`` a caller supplies); the operator's real LEO home, database,
  settings and credentials are never read;
* outbound actions are blocked and counted while the drill runs (socket
  connects, subprocesses, ``os.system``), and the real scheduler's entry
  points are patched to fail if anything tried to start it;
* missing optional dependencies are inventoried in the report, never
  installed.

Run it with ``python scripts/rehearse_restore.py`` (``--json`` for machine
output, ``--keep`` to keep the temporary tree).  ``docs/RECOVERY_DRILL.md``
documents what is proven, what is deliberately skipped and the remaining
risks.
"""

from __future__ import annotations

import argparse
import ast
import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from leo.update.snapshot import restore_snapshot, snapshot_database  # noqa: E402

DRILL_VERSION = 1
WORKSPACE_MANIFEST_PREFIX = "drill:workspace:"
PAUSED_SCHEDULE_ID = "sch-drill-paused"
RECOVERY_POINT_AGE = timedelta(hours=2)


class DrillError(RuntimeError):
    """A drill check failed.  The message names the check and the evidence."""


# ---------------------------------------------------------------------------
# Small filesystem / SQLite helpers
# ---------------------------------------------------------------------------
def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])
        for table in tables
    }


def _integrity(conn: sqlite3.Connection) -> str:
    rows = [str(row[0]) for row in conn.execute("PRAGMA integrity_check")]
    return "ok" if rows == ["ok"] else "; ".join(rows)


def _foreign_key_violations(conn: sqlite3.Connection) -> list[list[Any]]:
    return [list(row) for row in conn.execute("PRAGMA foreign_key_check")]


def _count_optional(conn: sqlite3.Connection, table: str) -> int | None:
    """Row count for a lazily-created table, or None when the fixture omits it."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return None
    return int(conn.execute(f"SELECT COUNT(*) FROM {_quote(table)}").fetchone()[0])


def _row_digest(conn: sqlite3.Connection, sql: str) -> str:
    rows = conn.execute(sql).fetchall()
    return _sha256_bytes(repr([tuple(row) for row in rows]).encode("utf-8"))


def _shipped_schema() -> str:
    """Read ``SCHEMA`` from leo/db.py without importing the runtime.

    The drill must work on a clean host where the optional runtime packages
    (aiosqlite, pydantic, ...) are absent.  Parsing the source keeps the
    fixture on the real shipped schema instead of a hand-copied subset.
    """
    source = (REPO_ROOT / "leo" / "db.py").read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:  # pragma: no cover - a broken checkout
        raise DrillError(f"cannot parse leo/db.py: {exc}") from exc
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (
                isinstance(target, ast.Name)
                and target.id == "SCHEMA"
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
            ):
                return node.value.value
    raise DrillError("could not read SCHEMA from leo/db.py")


def _human_age(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} {int(seconds % size)}s"
    return f"{seconds:.1f}s"


def _snapshot_moment(path: Path) -> datetime:
    stamp = path.name.split("_", 1)[0]
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Guards: no outbound actions, no scheduler
# ---------------------------------------------------------------------------
class OutboundGuard:
    """Block and record every outbound action attempted inside the block."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._patchers: list[Any] = []

    def _blocked(self, label: str):
        def blocked(*_args: Any, **_kwargs: Any):
            self.attempts.append(label)
            raise DrillError(f"outbound action attempted during the drill: {label}")

        return blocked

    def __enter__(self) -> "OutboundGuard":
        targets = (
            (socket.socket, "connect"),
            (socket.socket, "send"),
            (socket.socket, "sendto"),
            (socket, "create_connection"),
            (subprocess, "Popen"),
            (os, "system"),
        )
        for owner, name in targets:
            label = f"{getattr(owner, '__name__', owner)}.{name}"
            patcher = mock.patch.object(owner, name, self._blocked(label))
            patcher.start()
            self._patchers.append(patcher)
        return self

    def __exit__(self, *_exc: Any) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()


def outbound_guard() -> OutboundGuard:
    """Public constructor used by the drill and its tests."""
    return OutboundGuard()


class _SchedulerGuard:
    """Make the real scheduler's entry points unusable while the drill runs."""

    def __init__(self) -> None:
        self.available = False
        self.started: list[str] = []
        self.reason: str | None = None
        self._patchers: list[Any] = []

    def __enter__(self) -> "_SchedulerGuard":
        try:
            from leo.tasks.scheduler import Scheduler
        except Exception as exc:  # missing optional runtime on a clean host
            self.reason = f"{type(exc).__name__}: {exc}"
            return self
        self.available = True
        for name in ("start_lease", "tick", "trigger", "drain"):
            patcher = mock.patch.object(Scheduler, name, self._blocked(name))
            patcher.start()
            self._patchers.append(patcher)
        return self

    def _blocked(self, name: str):
        def blocked(*_args: Any, **_kwargs: Any):
            self.started.append(name)
            raise DrillError(f"scheduler entry point called during the drill: {name}")

        return blocked

    def __exit__(self, *_exc: Any) -> None:
        for patcher in reversed(self._patchers):
            patcher.stop()


def scheduler_guard() -> _SchedulerGuard:
    return _SchedulerGuard()


# ---------------------------------------------------------------------------
# Fixture home: synthetic data, settings references, paused schedule
# ---------------------------------------------------------------------------
SETTINGS_FIXTURE = """\
# Drill-only settings. Every credential is an environment-variable REFERENCE;
# no secret value is written here and the drill never resolves one.
paths:
  data: ./data
  logs: ./logs
  workspaces: ./workspaces
  exports: ./exports
  outbound_media: ./media/outbound
models:
  default: drill-mock
  allow_mock_fallback: true
  providers:
    drill-mock:
      kind: mock
      model: drill-mock-1
      api_key_env: LEO_DRILL_MODEL_API_KEY
security:
  notify:
    enabled: false
storage:
  snapshot_keep: 2
  snapshot_compress: true
"""

_ENV_REFERENCE = re.compile(
    r"^\s*[A-Za-z0-9_.-]*_env\s*:\s*([A-Za-z_][A-Za-z0-9_]*)\s*$", re.MULTILINE
)
_LITERAL_SECRET = re.compile(
    r"^\s*(api_key|token|password|secret)\s*:\s*(\S.*)$", re.MULTILINE
)


def scan_settings_references(text: str) -> dict[str, Any]:
    """Inventory env-var references without ever resolving their values."""
    names = sorted(set(_ENV_REFERENCE.findall(text)))
    literals = [match[0] for match in _LITERAL_SECRET.findall(text)]
    return {
        "env_names": names,
        "resolved": False,
        "literal_secret_fields": literals,
        "note": (
            "references only: the drill never reads credential values, and "
            "no production environment is consulted"
        ),
    }


@dataclass
class _Fixture:
    home: Path
    db_path: Path
    workspace_hashes: dict[str, str]


def build_fixture(home: Path) -> _Fixture:
    """Create a synthetic LEO home and return the facts the drill checks.

    The rows are deliberately representative: a conversation with messages, a
    completed task with a checkpoint, an authored skill with two documents, two
    stored attachments, workspace files, one paused schedule and a small kv/event
    trail.  Nothing here is copied from a real installation.
    """
    home = Path(home)
    if (home / "data" / "leo.db").exists():
        raise DrillError(f"fixture home already contains a database: {home}")
    home.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC).replace(microsecond=0)
    stamp = now.isoformat()
    earlier = (now - timedelta(hours=1)).isoformat()

    # Workspace payload (including the attachment tree) and its manifest.
    workspace_files = {
        "demo/notes.md": b"# Restore drill\n\nSynthetic workspace notes.\n",
        "demo/data.csv": b"id,value\n1,alpha\n2,beta\n",
    }
    workspace_hashes: dict[str, str] = {}
    for relative, payload in workspace_files.items():
        path = home / "workspaces" / relative
        _write_bytes(path, payload)
        workspace_hashes[relative] = _sha256_bytes(payload)

    attachment_payloads = {
        "note.txt": ("text/plain", b"restore drill attachment\n"),
        "config.json": ("application/json", b'{"drill": true, "outbound": false}\n'),
    }
    attachments: list[dict[str, Any]] = []
    for index, (name, (mime, payload)) in enumerate(attachment_payloads.items()):
        digest = _sha256_bytes(payload)
        path = (
            home / "workspaces" / "attachments" / "conv-drill"
            / f"{digest[:16]}_{name}"
        )
        _write_bytes(path, payload)
        attachments.append(
            {
                "id": f"att-drill-{index}",
                "name": name,
                "mime": mime,
                "size": len(payload),
                "sha256": digest,
                "path": str(path),
                "preview": payload.decode("utf-8")[:200],
            }
        )

    fixture_db = home / "data" / "leo.db"
    fixture_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(fixture_db)
    try:
        conn.executescript(_shipped_schema())
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            ("conv-drill", "cli", "clean-host restore drill", stamp, stamp),
        )
        for role, content in (("user", "synthetic question"), ("assistant", "synthetic answer")):
            conn.execute(
                "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
                "VALUES(?,?,?,?,?)",
                ("conv-drill", role, content, "{}", stamp),
            )
        conn.execute(
            "INSERT INTO tasks(id,objective,status,owner_agent,created_at,updated_at,"
            "completed_at) VALUES(?,?,?,?,?,?,?)",
            ("task-drill", "synthetic completed task", "completed", "drill",
             stamp, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO task_checkpoints(task_id,seq,state,created_at) VALUES(?,?,?,?)",
            ("task-drill", 1, '{"step": "done"}', stamp),
        )
        conn.execute(
            "INSERT INTO skills(name,description,version,status,source,created_by,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            ("drill-skill", "synthetic authored skill", "1.0.0", "registered",
             "authored", "drill", stamp, stamp),
        )
        skill_documents = {
            "references/runbook.md": "# Drill runbook\n\nRestore, verify, report.\n",
            "templates/note.md": "Synthetic template: {{note}}\n",
        }
        for relative, content in skill_documents.items():
            raw = content.encode("utf-8")
            conn.execute(
                "INSERT INTO skill_files(skill_name,path,content,sha256,bytes,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                ("drill-skill", relative, content, _sha256_bytes(raw), len(raw), stamp),
            )
        conn.execute(
            "INSERT INTO skill_usage(skill_name,created_by,state,updated_at) "
            "VALUES(?,?,?,?)",
            ("drill-skill", "authored", "active", stamp),
        )
        for record in attachments:
            conn.execute(
                "INSERT INTO attachments(id,conversation_id,name,mime,size,sha256,path,"
                "text_preview,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (record["id"], "conv-drill", record["name"], record["mime"],
                 record["size"], record["sha256"], record["path"],
                 record["preview"], stamp),
            )
        conn.execute(
            "INSERT INTO schedules(id,name,kind,expression,payload,enabled,"
            "next_run_at,created_at,status,created_by,origin,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (PAUSED_SCHEDULE_ID, "drill-paused", "cron", "0 9 * * *",
             '{"prompt": "synthetic paused schedule"}', 0, earlier, stamp,
             "paused", "drill", "fixture", stamp),
        )
        conn.execute(
            "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
            ("evt-drill", "drill.synthetic", "rehearse_restore", "{}", stamp),
        )
        conn.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
            ("drill:marker", "clean-host", stamp),
        )
        for relative, digest in workspace_hashes.items():
            conn.execute(
                "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?)",
                (WORKSPACE_MANIFEST_PREFIX + relative, digest, stamp),
            )
        conn.commit()
    finally:
        conn.close()

    (home / "leo.yaml").write_text(SETTINGS_FIXTURE, encoding="utf-8")
    return _Fixture(
        home=home, db_path=fixture_db, workspace_hashes=workspace_hashes
    )


# ---------------------------------------------------------------------------
# Dependency inventory (report, never install)
# ---------------------------------------------------------------------------
_PYTHON_DEPENDENCIES = (
    "aiosqlite", "cryptography", "httpx", "playwright", "pydantic", "yaml", "zstandard",
)
_EXECUTABLE_DEPENDENCIES = ("git", "gh", "sqlite3")


def inventory_dependencies() -> dict[str, Any]:
    modules: dict[str, list[str]] = {"present": [], "missing": []}
    for name in _PYTHON_DEPENDENCIES:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            found = False
        modules["present" if found else "missing"].append(name)
    executables: dict[str, list[str]] = {"present": [], "missing": []}
    for name in _EXECUTABLE_DEPENDENCIES:
        executables["present" if shutil.which(name) else "missing"].append(name)
    return {"python_modules": modules, "executables": executables}


# ---------------------------------------------------------------------------
# The drill
# ---------------------------------------------------------------------------
def _materialize_snapshot(snapshot: Path, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(snapshot, "rb") as source, target.open("xb") as destination:
        shutil.copyfileobj(source, destination)
    return target


def _restore_refusals(snapshot: Path, root: Path) -> dict[str, Any]:
    """Existing destinations and altered archives must both be refused."""
    existing = root / "refusals" / "existing.db"
    existing.parent.mkdir(parents=True, exist_ok=True)
    restore_snapshot(snapshot, existing)
    refused_existing = False
    try:
        restore_snapshot(snapshot, existing)
    except ValueError:
        refused_existing = True
    if not refused_existing:
        raise DrillError("restore overwrote an existing destination")

    raw = snapshot.read_bytes()
    flipped = bytearray(raw)
    if len(flipped) > 4:
        index = len(flipped) // 2
        flipped[index] ^= 0xFF
    altered = {
        "truncated": raw[:-16],
        "bitflip": bytes(flipped),
        "gzip-of-non-sqlite": gzip.compress(b"this is not a sqlite database"),
    }
    rejected: list[str] = []
    for name, payload in altered.items():
        archive = root / "refusals" / f"altered-{name}.db.gz"
        destination = root / "refusals" / f"altered-{name}.db"
        _write_bytes(archive, payload)
        try:
            restore_snapshot(archive, destination)
        except (ValueError, OSError, sqlite3.Error, EOFError, zlib.error) as exc:
            rejected.append(f"{name}:{type(exc).__name__}")
        else:
            raise DrillError(f"altered archive was accepted: {name}")
        if destination.exists():
            raise DrillError(f"altered archive published a destination: {name}")
    return {"existing_destination_refused": True, "altered_archives_rejected": rejected}


def _compare_counts(
    fixture_counts: dict[str, int],
    snapshot_counts: dict[str, int],
    restored_counts: dict[str, int],
) -> dict[str, Any]:
    if snapshot_counts != restored_counts:
        differing = {
            table: [snapshot_counts.get(table), restored_counts.get(table)]
            for table in sorted(set(snapshot_counts) | set(restored_counts))
            if snapshot_counts.get(table) != restored_counts.get(table)
        }
        raise DrillError(f"snapshot and restored counts differ: {differing}")
    if fixture_counts != restored_counts:
        differing = {
            table: [fixture_counts.get(table), restored_counts.get(table)]
            for table in sorted(set(fixture_counts) | set(restored_counts))
            if fixture_counts.get(table) != restored_counts.get(table)
        }
        raise DrillError(f"fixture and restored counts differ: {differing}")
    return {
        "snapshot_matches_restored": True,
        "fixture_matches_restored": True,
        "tables": {table: count for table, count in restored_counts.items() if count},
        "total_rows": sum(restored_counts.values()),
    }


def _skill_hashes(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT skill_name,path,content,sha256 FROM skill_files ORDER BY skill_name,path"
    ).fetchall()
    if not rows:
        raise DrillError("no skill documents in the restored database")
    mismatched = []
    for skill_name, path, content, stored in rows:
        actual = _sha256_bytes(str(content).encode("utf-8"))
        if actual != stored:
            mismatched.append(f"{skill_name}:{path}")
    if mismatched:
        raise DrillError(f"skill document hashes do not match: {mismatched}")
    return {"checked": len(rows), "mismatched": 0}


def _attachment_hashes(
    conn: sqlite3.Connection, fixture_home: Path, recovered_home: Path
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT id,path,sha256,size FROM attachments ORDER BY id"
    ).fetchall()
    if not rows:
        raise DrillError("no attachments in the restored database")
    mismatched: list[str] = []
    for attachment_id, raw_path, stored, size in rows:
        try:
            relative = Path(raw_path).relative_to(fixture_home)
        except ValueError:
            mismatched.append(f"{attachment_id}: path is outside the fixture home")
            continue
        target = recovered_home / relative
        if not target.is_file():
            mismatched.append(f"{attachment_id}: missing {relative}")
            continue
        if target.stat().st_size != int(size) or _sha256_file(target) != stored:
            mismatched.append(f"{attachment_id}: content hash or size differs")
    if mismatched:
        raise DrillError(f"attachment hashes do not match: {mismatched}")
    return {
        "checked": len(rows),
        "mismatched": 0,
        # Attachment rows keep absolute host paths. A real clean-host restore
        # must move the payload tree and remap those paths; the drill verifies
        # the mapping instead of rewriting the restored database.
        "path_relocation_mapped": True,
    }


def _workspace_hashes(
    conn: sqlite3.Connection, recovered_home: Path
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT key,value FROM kv WHERE key LIKE ? ORDER BY key",
        (WORKSPACE_MANIFEST_PREFIX + "%",),
    ).fetchall()
    if not rows:
        raise DrillError("no workspace manifest in the restored database")
    mismatched: list[str] = []
    for key, expected in rows:
        relative = str(key)[len(WORKSPACE_MANIFEST_PREFIX):]
        target = recovered_home / "workspaces" / relative
        if not target.is_file():
            mismatched.append(f"{relative}: missing")
            continue
        actual = _sha256_file(target)
        if actual != expected:
            mismatched.append(f"{relative}: {actual} != {expected}")
    if mismatched:
        raise DrillError(f"workspace hashes do not match: {mismatched}")
    return {"checked": len(rows), "mismatched": 0}


def _schedule_is_inert(conn: sqlite3.Connection) -> dict[str, Any]:
    row = conn.execute(
        "SELECT status,enabled,claimed_count,completed_count,next_run_at "
        "FROM schedules WHERE id=?",
        (PAUSED_SCHEDULE_ID,),
    ).fetchone()
    if row is None:
        raise DrillError("the paused schedule did not survive the restore")
    status, enabled, claimed, completed, next_run_at = row
    if status != "paused" or int(enabled) != 0:
        raise DrillError(f"schedule is no longer paused: status={status} enabled={enabled}")
    if int(claimed) != 0 or int(completed) != 0:
        raise DrillError(
            f"paused schedule was claimed or completed: claimed={claimed} completed={completed}"
        )
    return {
        "id": PAUSED_SCHEDULE_ID,
        "status": status,
        "enabled": int(enabled),
        "claimed_count": int(claimed),
        "completed_count": int(completed),
        "next_run_at": next_run_at,
    }


def _drill_steps(
    root: Path, fixture: _Fixture, recovered_home: Path
) -> dict[str, Any]:
    now = datetime.now(UTC)
    snapshot_moment = now - RECOVERY_POINT_AGE

    outbound = outbound_guard()
    scheduler = scheduler_guard()
    with outbound, scheduler:
        result = snapshot_database(
            fixture.db_path,
            fixture.home,
            from_commit="rehearsal",
            keep=2,
            compress=True,
            now=snapshot_moment,
        )
        if not result.ok or result.path is None:
            raise DrillError(f"snapshot failed: {result.reason}")
        snapshot = Path(result.path)

        inspected = _materialize_snapshot(snapshot, root / "inspect" / "snapshot.db")
        with _connect_ro(inspected) as snapshot_conn, _connect_ro(fixture.db_path) as fixture_conn:
            snapshot_integrity = _integrity(snapshot_conn)
            if snapshot_integrity != "ok":
                raise DrillError(f"snapshot integrity check failed: {snapshot_integrity}")
            snapshot_counts = _table_counts(snapshot_conn)
            snapshot_fk = _foreign_key_violations(snapshot_conn)
            if snapshot_fk:
                raise DrillError(f"snapshot has foreign-key violations: {snapshot_fk[:5]}")
            fixture_counts = _table_counts(fixture_conn)
            snapshot_skill_digest = _row_digest(
                snapshot_conn,
                "SELECT skill_name,path,sha256 FROM skill_files ORDER BY skill_name,path",
            )
            snapshot_attachment_digest = _row_digest(
                snapshot_conn,
                "SELECT id,sha256,size FROM attachments ORDER BY id",
            )

        recovered_home.mkdir(parents=True, exist_ok=True)
        restored_db = recovered_home / "data" / "leo.db"
        restored_db.parent.mkdir(parents=True, exist_ok=True)
        restore_snapshot(snapshot, restored_db)

        refusals = _restore_refusals(snapshot, root)

        # Move the payload tree the way a clean host would: same relative
        # layout, new home. Settings references and the workspace travel with it.
        shutil.copytree(
            fixture.home / "workspaces", recovered_home / "workspaces", dirs_exist_ok=True
        )
        shutil.copy2(fixture.home / "leo.yaml", recovered_home / "leo.yaml")
        recovered_references = scan_settings_references(
            (recovered_home / "leo.yaml").read_text(encoding="utf-8")
        )
        if (
            recovered_references["env_names"]
            != scan_settings_references(SETTINGS_FIXTURE)["env_names"]
            or recovered_references["literal_secret_fields"]
        ):
            raise DrillError("settings references changed in the recovered home")

        with _connect_ro(restored_db) as restored_conn:
            restored_integrity = _integrity(restored_conn)
            if restored_integrity != "ok":
                raise DrillError(
                    f"restored database integrity check failed: {restored_integrity}"
                )
            restored_fk = _foreign_key_violations(restored_conn)
            if restored_fk:
                raise DrillError(
                    f"restored database has foreign-key violations: {restored_fk[:5]}"
                )
            counts = _compare_counts(
                fixture_counts, snapshot_counts, _table_counts(restored_conn)
            )
            skills = _skill_hashes(restored_conn)
            attachments = _attachment_hashes(
                restored_conn, fixture.home, recovered_home
            )
            workspaces = _workspace_hashes(restored_conn, recovered_home)
            schedule = _schedule_is_inert(restored_conn)
            # event_outbox is created lazily by the runtime, so the synthetic
            # fixture may not have it. When it exists it must be empty; the
            # zero-outbound proof does not depend on it either way.
            outbox = _count_optional(restored_conn, "event_outbox")
            if outbox:
                raise DrillError(f"restored outbox is not empty: {outbox} rows")
            restored_skill_digest = _row_digest(
                restored_conn,
                "SELECT skill_name,path,sha256 FROM skill_files ORDER BY skill_name,path",
            )
            restored_attachment_digest = _row_digest(
                restored_conn,
                "SELECT id,sha256,size FROM attachments ORDER BY id",
            )
            if restored_skill_digest != snapshot_skill_digest:
                raise DrillError("skill rows changed between snapshot and restore")
            if restored_attachment_digest != snapshot_attachment_digest:
                raise DrillError("attachment rows changed between snapshot and restore")

    if outbound.attempts:
        raise DrillError(f"outbound actions were attempted: {outbound.attempts}")
    if scheduler.started:
        raise DrillError(f"scheduler entry points were called: {scheduler.started}")
    scheduler_threads = [
        thread.name
        for thread in threading.enumerate()
        if "schedul" in thread.name.lower()
    ]
    if scheduler_threads:
        raise DrillError(f"scheduler threads are running: {scheduler_threads}")

    return {
        "snapshot": snapshot,
        "snapshot_integrity": snapshot_integrity,
        "restored_db": restored_db,
        "restored_integrity": restored_integrity,
        "snapshot_fk_violations": len(snapshot_fk),
        "restored_fk_violations": len(restored_fk),
        "counts": counts,
        "skills": skills,
        "attachments": attachments,
        "workspaces": workspaces,
        "schedule": schedule,
        "refusals": refusals,
        "outbound_attempts": list(outbound.attempts),
        "scheduler": {
            "available": scheduler.available,
            "started": list(scheduler.started),
            "reason": scheduler.reason,
            "threads": scheduler_threads,
        },
        "outbox_rows": outbox,
    }


def run_drill(workdir: str | Path | None = None, *, keep: bool = False) -> dict[str, Any]:
    """Run the whole drill and return its report.

    ``workdir`` lets a caller (or a test) choose where the synthetic homes are
    built; when omitted a fresh temporary directory is used and removed unless
    ``keep`` is true.  The report is JSON-serializable.
    """
    started_wall = datetime.now(UTC)
    started = time.monotonic()
    owned = workdir is None
    root = Path(
        tempfile.mkdtemp(prefix="leo-restore-drill-") if owned else workdir
    ).resolve()
    if not owned:
        root.mkdir(parents=True, exist_ok=True)
    try:
        fixture_home = root / "fixture-home"
        recovered_home = root / "recovered-home"
        fixture = build_fixture(fixture_home)
        steps = _drill_steps(root, fixture, recovered_home)

        moment = _snapshot_moment(steps["snapshot"])
        age_seconds = (datetime.now(UTC) - moment).total_seconds()
        if age_seconds < (RECOVERY_POINT_AGE - timedelta(minutes=5)).total_seconds():
            raise DrillError(
                f"recovery point age is implausible: {age_seconds:.1f}s "
                f"(expected about {RECOVERY_POINT_AGE})"
            )
        settings_text = (fixture_home / "leo.yaml").read_text(encoding="utf-8")
        references = scan_settings_references(settings_text)
        if references["literal_secret_fields"]:
            raise DrillError(
                "settings fixture contains literal secret fields: "
                f"{references['literal_secret_fields']}"
            )
        if not references["env_names"]:
            raise DrillError("settings fixture has no environment references to inventory")

        elapsed = time.monotonic() - started
        report: dict[str, Any] = {
            "drill": "clean-host-restore",
            "drill_version": DRILL_VERSION,
            "ok": True,
            "started_at": started_wall.isoformat(timespec="seconds"),
            "elapsed_seconds": round(elapsed, 3),
            "recovery_point": {
                "snapshot": steps["snapshot"].name,
                "created_at": moment.isoformat(timespec="seconds"),
                "age_seconds": round(age_seconds, 1),
                "age": _human_age(age_seconds),
            },
            "restore": {
                "implementation": "leo.update.snapshot.restore_snapshot",
                "staged_restore": True,
                "source_home": "fixture-home",
                "destination_home": "recovered-home",
                "destination": "recovered-home/data/leo.db",
            },
            "checks": {
                "snapshot_verified": True,
                "integrity": {
                    "snapshot": steps["snapshot_integrity"],
                    "restored": steps["restored_integrity"],
                },
                "foreign_keys": {
                    "snapshot_violations": steps["snapshot_fk_violations"],
                    "restored_violations": steps["restored_fk_violations"],
                },
                "counts": steps["counts"],
                "skill_hashes": steps["skills"],
                "attachment_hashes": steps["attachments"],
                "workspace_hashes": steps["workspaces"],
                "schedule": steps["schedule"],
                "existing_destination_refused": steps["refusals"][
                    "existing_destination_refused"
                ],
                "altered_archives_rejected": steps["refusals"][
                    "altered_archives_rejected"
                ],
                "outbound_actions": len(steps["outbound_attempts"]),
                "scheduler_started": bool(steps["scheduler"]["started"]),
                "scheduler_guard_available": steps["scheduler"]["available"],
                "scheduler_threads": steps["scheduler"]["threads"],
                "outbox_rows": steps["outbox_rows"],
                "outbox_table_present": steps["outbox_rows"] is not None,
            },
            "dependencies": inventory_dependencies(),
            "settings_references": references,
            "skipped_checks": [
                "live scheduler tick: the drill is inert by design and patches "
                "start_lease/tick/trigger/drain to fail",
                "production database migration: the fixture is built from the "
                "shipped SCHEMA, not a production copy",
                "multi-file WAL archive restore: the drill uses one standalone "
                "verified snapshot",
                "real provider or credential connectivity: settings hold "
                "environment-variable references only",
                "PTY/TUI and browser surfaces",
            ],
            "risks": [
                "attachment rows store absolute host paths; a real clean-host "
                "restore must move the payload tree and remap or rewrite them",
                "the snapshot covers SQLite only; workspace, media and the "
                "private env file remain separate operator responsibilities",
                "synthetic rows are representative, not production data",
                "outbound suppression is in-process (socket/subprocess hooks), "
                "not an OS-level network sandbox",
                "recovery point age comes from the snapshot filename stamp; a "
                "renamed snapshot would misreport it",
            ],
        }
        if not owned or keep:
            report["workdir"] = str(root)
        return report
    finally:
        if owned and not keep:
            shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_summary(report: dict[str, Any]) -> None:
    checks = report["checks"]
    point = report["recovery_point"]
    print(f"clean-host restore drill: {'PASS' if report['ok'] else 'FAIL'}")
    print(
        f"  elapsed {report['elapsed_seconds']}s | recovery point "
        f"{point['created_at']} ({point['age']} old)"
    )
    print(
        f"  restored {report['restore']['destination']} via "
        f"{report['restore']['implementation']}"
    )
    print(
        f"  integrity {checks['integrity']['restored']} | foreign keys "
        f"{checks['foreign_keys']['restored_violations']} violations | "
        f"{checks['counts']['total_rows']} rows in "
        f"{len(checks['counts']['tables'])} non-empty tables"
    )
    print(
        f"  hashes: skills {checks['skill_hashes']['checked']}, attachments "
        f"{checks['attachment_hashes']['checked']}, workspaces "
        f"{checks['workspace_hashes']['checked']} (all matched)"
    )
    print(
        f"  refusals: existing destination "
        f"{checks['existing_destination_refused']}, altered archives "
        f"{len(checks['altered_archives_rejected'])} rejected"
    )
    print(
        f"  schedule {checks['schedule']['id']} {checks['schedule']['status']} "
        f"(enabled={checks['schedule']['enabled']}) | outbound actions "
        f"{checks['outbound_actions']} | scheduler started "
        f"{checks['scheduler_started']}"
    )
    missing = report["dependencies"]["python_modules"]["missing"]
    if missing:
        print(f"  missing optional python modules (not installed): {', '.join(missing)}")
    if report.get("workdir"):
        print(f"  workdir kept at {report['workdir']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rehearse a clean-host LEO restore from a verified snapshot."
    )
    parser.add_argument("--json", action="store_true", help="Print the full report as JSON.")
    parser.add_argument(
        "--keep", action="store_true", help="Keep the temporary drill directory."
    )
    args = parser.parse_args(argv)
    try:
        report = run_drill(keep=args.keep)
    except DrillError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"clean-host restore drill: FAIL\n  {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
