"""The backup drill: prove restore actually recovers, end to end.

The existing suite covers each mechanism in isolation (verified snapshot,
retention, refusals). This is the drill an operator would run after a bad
day: take a backup against a database with real rows, keep writing, lose the
live database, restore, and assert exactly what came back — pre-backup rows
present, post-backup rows absent, integrity verified, and the restored file
usable by a fresh connection.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from leo.core.backup import BackupError, create_backup, restore_backup
from leo.db import SCHEMA


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def _row_count(conn: sqlite3.Connection, table: str = "messages") -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


async def test_the_drill_lose_the_live_database_restore_from_backup(tmp_path) -> None:
    live = tmp_path / "leo.db"
    conn = _open(live)
    # Pre-backup lifetime: rows the operator expects to survive the incident.
    for index in range(5):
        conn.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (f"conv-{index}", "cli", f"subject {index}", "2026-01-01T00:00:00+00:00",
             "2026-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
            "VALUES(?,?,?,?,?)",
            (f"conv-{index}", "user", f"message {index}", "{}",
             "2026-01-01T00:00:00+00:00"),
        )
    conn.commit()

    result = create_backup(live)
    snapshot = Path(str(result["path"]))
    assert result["integrity"] == "ok"

    # Post-backup writes: the work done after the snapshot that the incident
    # destroys. A restore that preserves these did not actually restore.
    conn.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('conv-post','cli','after backup','2026-01-02T00:00:00+00:00',"
        "'2026-01-02T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()

    # The bad day: the live database is gone.
    live.unlink()
    assert not live.exists()

    restored = restore_backup(live, snapshot, force=True)
    assert restored["integrity"] == "ok"
    assert restored["restored_from"] == str(snapshot)

    fresh = sqlite3.connect(live)
    assert _row_count(fresh) == 5, "pre-backup rows must come back exactly"
    assert _row_count(fresh, "conversations") == 5
    assert fresh.execute(
        "SELECT COUNT(*) FROM conversations WHERE id='conv-post'"
    ).fetchone()[0] == 0, "post-backup writes must not survive the restore"
    # The restored file is a usable LEO database, not just a readable file.
    assert fresh.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='tool_calls'"
    ).fetchone() is not None
    fresh.close()


async def test_the_drill_against_a_truncated_live_database(tmp_path) -> None:
    """The other common failure: the file exists but is garbage."""
    live = tmp_path / "leo.db"
    conn = _open(live)
    conn.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('conv-1','cli','s','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    create_backup(live)

    live.write_bytes(b"not a database at all")
    snapshot = Path(str(list_backups_latest(live)))
    restore_backup(live, snapshot, force=True)

    fresh = sqlite3.connect(live)
    assert _row_count(fresh, "conversations") == 1
    fresh.close()


def list_backups_latest(db_path: Path) -> str:
    from leo.core.backup import list_backups

    rows = list_backups(db_path)
    assert rows, "the drill requires a snapshot to exist"
    return rows[-1]["path"]


async def test_restored_database_passes_a_write_roundtrip(tmp_path) -> None:
    """After restore, the database accepts new writes — it is live again."""
    live = tmp_path / "leo.db"
    conn = _open(live)
    conn.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('conv-1','cli','s','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    create_backup(live)
    live.unlink()
    restore_backup(live, Path(list_backups_latest(live)), force=True)

    fresh = sqlite3.connect(live)
    fresh.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('conv-2','cli','post-restore','2026-01-03T00:00:00+00:00',"
        "'2026-01-03T00:00:00+00:00')"
    )
    fresh.commit()
    assert _row_count(fresh, "conversations") == 2
    fresh.close()

async def test_a_failed_copy_never_destroys_the_live_database(
    tmp_path, monkeypatch,
) -> None:
    """Fault injection: if the copy raises, the operator still has a database.

    The original fix unlinked the live file before the copy, so a failed copy
    (disk full, I/O error) left NO database at all — the one failure mode a
    restore command must not have. The copy now goes to a temp file and the
    live file is atomically replaced only after the copy passes its integrity
    check.
    """
    live = tmp_path / "leo.db"
    conn = _open(live)
    conn.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('conv-1','cli','s','2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    conn.commit()
    conn.close()
    create_backup(live)
    snapshot = Path(list_backups_latest(live))
    before = live.read_bytes()

    import sqlite3 as _sqlite3

    from leo.core import backup as backup_module

    real_connect = _sqlite3.connect

    class _FailingConn:
        """Delegates everywhere except backup, which fails like a full disk."""

        def __init__(self, real):
            self._real = real

        def __getattr__(self, name):
            return getattr(self._real, name)

        def backup(self, dest, **kwargs):
            raise OSError("disk full (injected)")

    def failing_connect(*args, **kwargs):
        return _FailingConn(real_connect(*args, **kwargs))

    monkeypatch.setattr(backup_module.sqlite3, "connect", failing_connect)
    with pytest.raises(OSError):
        restore_backup(live, snapshot, force=True)
    monkeypatch.undo()

    assert live.exists(), "a failed restore must not delete the live database"
    assert live.read_bytes() == before, "the live file must be byte-identical"
    fresh = sqlite3.connect(live)
    assert _row_count(fresh, "conversations") == 1
    fresh.close()

    # And the same restore succeeds once the fault is gone.
    restore_backup(live, snapshot, force=True)
    fresh = sqlite3.connect(live)
    assert _row_count(fresh, "conversations") == 1
    fresh.close()
