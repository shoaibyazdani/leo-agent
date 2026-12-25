"""Isolated recovery, deployment and disk-pressure regressions."""
from contextlib import closing
from datetime import UTC, datetime
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import typer
from typer.testing import CliRunner

from leo import storage_monitor
from leo.config import Settings
from leo.interfaces.cli import _service_slot, cli
from leo.update import snapshot


def test_wal_compressed_round_trip_and_safe_rotation(tmp_path):
    source = tmp_path / "active.db"
    folder = snapshot.snapshot_dir(tmp_path)
    folder.mkdir()
    protected = ["deploy-20261213T124224Z_69e5e22.db", "cleanup-before.db",
                 "old.db.gz", "20261013T124224Z_abcd1234.db"]
    for name in protected + [protected[-1] + "-wal"]:
        (folder / name).write_bytes(b"preserve")
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE history (msg TEXT)")
        conn.execute("INSERT INTO history VALUES ('from WAL')")
        conn.commit()
        copies = [snapshot.snapshot_database(
            source, tmp_path, "abc1234", compress=i != 1, keep=2,
            now=datetime(2026, 12, 14, 1, 1, i, tzinfo=UTC)
        ) for i in range(3)]
    first, second, last = copies
    assert all(c.ok for c in copies)
    assert last.pruned == 1 and not first.path.exists()
    assert second.path.exists() and last.path.name.endswith(".db.gz")
    for name in protected:
        assert (folder / name).read_bytes() == b"preserve"
    for i, copy in enumerate((second, last)):
        dest = tmp_path / f"staged-{i}.db"
        args = ["maintenance", "restore-snapshot", str(copy.path), str(dest)]
        run = CliRunner().invoke(cli, args)
        assert run.exit_code == 0, run.output
        assert CliRunner().invoke(cli, args).exit_code != 0
        with closing(sqlite3.connect(dest)) as check:
            assert check.execute("SELECT * FROM history").fetchall() == [("from WAL",)]


def test_corruption_and_failed_publication_do_not_prune(tmp_path, monkeypatch):
    src = tmp_path / "example.db"
    with closing(sqlite3.connect(src)) as conn:
        conn.execute("CREATE TABLE sample (n INTEGER)")
    good = snapshot.snapshot_database(src, tmp_path, "a123456", compress=True)
    assert good.ok
    broken = tmp_path / "broken.db.gz"
    broken.write_bytes(good.path.read_bytes()[:-5])
    target = tmp_path / "restored.db"
    with pytest.raises(EOFError):
        snapshot.restore_snapshot(broken, target)
    assert not target.exists()
    def full(*args):
        raise OSError("disk full")
    monkeypatch.setattr(snapshot, "_publish", full)
    assert not snapshot.snapshot_database(src, tmp_path, "b123456", keep=1).ok
    assert list(good.path.parent.glob("*.db*gz")) == [good.path]
    assert snapshot._managed(good.path)


def test_systemd_lock_conflict_is_not_retried(monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "service")
    with _service_slot("worker"), pytest.raises(typer.Exit) as error:
        with _service_slot("worker"):
            pytest.fail("duplicate worker")
    assert error.value.exit_code == 78


async def test_alerts_escalate_and_rearm_without_real_messages(monkeypatch):
    monkeypatch.delenv("LEO_NO_NOTIFY", raising=False)
    settings = Settings()
    notify = settings.security.notify
    notify.enabled, notify.channel, notify.target = True, "telegram", "operator"
    send = AsyncMock(return_value={"success": True})
    app = SimpleNamespace(settings=settings, gateway=SimpleNamespace(send=send))
    level = 0
    for used in [84, 85, 85, 84, 85, 90, 95, 95, 80, 86]:
        monkeypatch.setattr(storage_monitor.shutil, "disk_usage", lambda _: (105, used, 100-used))
        level = await storage_monitor.check_disk(app, level)
    assert send.await_count == 4
    assert all(c.args[:2] == ("telegram", "operator") for c in send.await_args_list)
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    await storage_monitor.check_disk(app, 0)
    assert send.await_count == 4


def test_upgrade_defaults_and_explicit_shrink(tmp_path, monkeypatch):
    cfg = Settings().storage
    assert cfg.snapshot_keep == 2 and not cfg.snapshot_compress and not cfg.disk_alerts
    folder = snapshot.snapshot_dir(tmp_path)
    folder.mkdir()
    legacy = [folder / f"20261101T00000{i}Z_1234567.db" for i in range(5)]
    for path in legacy:
        path.write_bytes(b"existing")
    source = tmp_path / "db"
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE sample (n INTEGER)")
    def create(i, **kwargs):
        result = snapshot.snapshot_database(source, tmp_path, "a123456",
            now=datetime(2026, 12, 1, 0, 0, i, tzinfo=UTC), **kwargs)
        assert result.ok, result.reason
        return result
    copies = [create(i, keep=5) for i in range(5)]
    assert all(c.path.exists() and c.path.suffix == ".db" for c in copies)
    assert create(5, keep=2).pruned == 4
    assert all(path.read_bytes() == b"existing" for path in legacy)
    protected = copies[-1].path
    protected.with_name(protected.name + "-wal").touch()
    assert create(6, keep=1).pruned == 1
    status = snapshot.snapshot_status(tmp_path, cfg)
    assert status["sidecars"] == [protected.name]
    assert status["unmanaged"] == [p.name for p in legacy]
    monkeypatch.setenv("LEO_HOME", str(tmp_path))
    result = CliRunner().invoke(cli, ["maintenance", "status"])
    assert result.exit_code == 0 and protected.name in result.output
    monkeypatch.setattr(snapshot.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    failure = snapshot.snapshot_database(source, tmp_path, "a123456", compress=True)
    assert not failure.ok and "temporary gzip space" in failure.reason


def test_service_templates_bound_duplicate_retries():
    from pathlib import Path
    from leo.onboarding_wizard import _UNIT
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    for template in [_UNIT, *(p.read_text() for p in
                            (deploy / "leo-agent@.service", deploy / "leo-gateway@.service"))]:
        unit, service = template.split("[Service]")
        assert "StartLimitIntervalSec=120" in unit and "StartLimitBurst=5" in unit
        assert "RestartPreventExitStatus=78" in service
