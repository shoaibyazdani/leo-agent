"""Backup and restore: the drill STATUS.md would not claim.

Every test runs the real SQLite backup API against a real database file and
then restores over it, so the assertions cover the failure modes that matter:
a restore that would clobber a live database, a source that is not a LEO
database, a corrupt snapshot, retention pruning, and the row counts an operator
is shown after a successful restore.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from leo import db
from leo.core.backup import (
    DEFAULT_KEEP,
    BackupError,
    backup_dir,
    create_backup,
    list_backups,
    restore_backup,
)


async def _seed(tmp_path: Path, *, rows: int = 3) -> Path:
    path = tmp_path / "leo.db"
    db.set_db_path(path)
    await db.initialize()
    for index in range(rows):
        await db.execute(
            "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
            "VALUES(?,?,?,?,?)",
            (f"c{index}", "cli", f"conv {index}", "2026-12-05T00:00:00+00:00",
             "2026-12-05T00:00:00+00:00"),
        )
    return path


async def test_backup_creates_verified_snapshot(tmp_path) -> None:
    path = await _seed(tmp_path)
    result = create_backup(path)
    backup = Path(str(result["path"]))
    assert backup.exists() and backup.parent == backup_dir(path)
    assert result["integrity"] == "ok"
    assert result["bytes"] > 0


async def test_restore_returns_the_counts_an_operator_needs(tmp_path) -> None:
    path = await _seed(tmp_path)
    created = create_backup(path)
    # Grow the live database past the snapshot, then restore.
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES('c-extra','cli','extra','2026-12-05T00:00:00+00:00',"
        "'2026-12-05T00:00:00+00:00')"
    )
    con.commit()
    con.close()
    # A restore replaces the database file, so no connection may still hold it
    # open. Production restores happen with LEO stopped; in this test the
    # seeded pool is the only holder, so release it first.
    await db.close_pool()
    result = restore_backup(path, str(created["path"]), force=True)
    assert result["integrity"] == "ok"
    assert result["counts"]["conversations"] == 3
    assert result["forced"] is True


async def test_restore_refuses_to_overwrite_without_force(tmp_path) -> None:
    path = await _seed(tmp_path)
    created = create_backup(path)
    with pytest.raises(BackupError, match="--force"):
        restore_backup(path, str(created["path"]))


async def test_restore_refuses_a_wal_sidecar_without_force(tmp_path) -> None:
    path = await _seed(tmp_path)
    created = create_backup(path)
    Path(str(path) + "-wal").write_bytes(b"")  # simulate a live holder
    with pytest.raises(BackupError, match="WAL sidecar"):
        restore_backup(path, str(created["path"]), force=False)
    # force overrides the heuristic, which is exactly what the flag is for
    assert restore_backup(path, str(created["path"]), force=True)["integrity"] == "ok"


async def test_restore_refuses_a_file_that_is_not_leo(tmp_path) -> None:
    path = await _seed(tmp_path)
    foreign = tmp_path / "not-leo.db"
    con = sqlite3.connect(foreign)
    con.execute("CREATE TABLE other(x INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(BackupError, match="not a LEO database"):
        restore_backup(path, foreign)


async def test_restore_refuses_a_corrupt_snapshot(tmp_path) -> None:
    path = await _seed(tmp_path)
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"this is not sqlite at all")
    with pytest.raises(BackupError, match="not a LEO database|integrity"):
        restore_backup(path, corrupt)


async def test_retention_prunes_oldest_and_keeps_the_newest(tmp_path) -> None:
    path = await _seed(tmp_path)
    for _ in range(DEFAULT_KEEP + 2):
        create_backup(path, keep=DEFAULT_KEEP)
    names = [Path(str(row["path"])).name for row in list_backups(path)]
    assert len(names) == DEFAULT_KEEP
    # <utc>.db names sort chronologically, so the survivors are the newest.
    assert names == sorted(names, reverse=True)


async def test_backup_requires_an_existing_database(tmp_path) -> None:
    with pytest.raises(BackupError, match="no database"):
        create_backup(tmp_path / "missing.db")


async def test_list_backups_empty_when_never_backed_up(tmp_path) -> None:
    assert list_backups(tmp_path / "leo.db") == []


def test_db_path_follows_the_configured_data_dir(tmp_path, monkeypatch) -> None:
    """Backup/restore must resolve the live database, not a cwd guess.

    ``Settings()`` ignores the config file and env overrides, so with
    ``paths.data`` configured the helper answered ``<cwd>/.leo/data/leo.db``
    while the app ran on the configured directory — backing up the wrong
    database and reporting success. ``Settings.load()`` is the resolver the
    app itself uses, and the helper must agree with it.
    """
    from leo.interfaces.cli import _db_path_for_backup

    configured_root = tmp_path / "configured"
    monkeypatch.chdir(tmp_path)
    (tmp_path / "leo.yaml").write_text(
        "paths:\n"
        f"  data: {configured_root / 'data'}\n"
    )
    # The db-module fast path is a live-session pin, not the config path; a
    # bare test process must not trip it.
    import leo.db as db_module

    monkeypatch.setattr(db_module, "_db_path", None)
    assert _db_path_for_backup() == configured_root / "data" / "leo.db"
    assert _db_path_for_backup() != tmp_path / ".leo" / "data" / "leo.db"
