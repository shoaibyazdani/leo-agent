"""``leo maintenance status|retention`` on the CLI.

Mirrors the ``/maintenance`` slash command: ``status`` is read-only and
``retention`` runs the same pruning pass the nightly schedule runs.
"""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from leo import db
from leo.interfaces import cli as cli_mod
from leo.maintenance import RetentionReport


@pytest.fixture
async def database(tmp_path: Any) -> Any:
    db.set_db_path(tmp_path / "cli.db")
    await db.initialize()
    yield


def test_maintenance_group_is_registered() -> None:
    result = CliRunner().invoke(cli_mod.cli, ["maintenance", "--help"])
    assert result.exit_code == 0, result.output
    assert "status" in result.output and "retention" in result.output


async def test_status_is_read_only(database: Any) -> None:
    await db.execute(
        "INSERT INTO events(id, topic, source, payload, created_at) VALUES(?,?,?,?,?)",
        ("ev-1", "test", "cli-test", "{}", "2026-12-10T00:00:00+00:00"),
    )
    result = CliRunner().invoke(cli_mod.cli, ["maintenance", "status"])
    assert result.exit_code == 0, result.output
    assert '"rows"' in result.output and '"policy"' in result.output
    # Nothing was pruned by inspecting.
    row = await db.fetchone("SELECT COUNT(*) AS n FROM events")
    assert row["n"] >= 1


async def test_retention_runs_the_pass_and_prints_counts(
    database: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def fake_run_retention(settings: Any) -> RetentionReport:
        seen.append(settings)
        return RetentionReport(counts={"events": 3, "messages": 1}, reclaimed_bytes=4096)

    monkeypatch.setattr("leo.maintenance.run_retention", fake_run_retention)

    result = CliRunner().invoke(cli_mod.cli, ["maintenance", "retention"])

    assert result.exit_code == 0, result.output
    assert len(seen) == 1  # the real pass was invoked once with settings
    assert '"events": 3' in result.output
    assert '"messages": 1' in result.output
    assert '"reclaimed_bytes": 4096' in result.output


async def test_payloads_reports_sizes_without_content(database):
    await db.execute(
        "INSERT INTO events(id,topic,source,payload,created_at) VALUES(?,?,?,?,?)",
        ("one", "task.progress", "test", "private-output", "2026-12-01"),
    )
    result = CliRunner().invoke(cli_mod.cli, ["maintenance", "payloads"])
    assert result.exit_code == 0, result.output
    assert "task.progress" in result.output and "private-output" not in result.output


async def test_fresh_process_maintenance_commands(database):
    import os
    import subprocess
    import sys
    from leo.events_outbox import EventOutbox

    await EventOutbox().ensure_schema()
    for args in (["payloads"], ["status"], ["retention", "--dry-run"]):
        result = subprocess.run(
            [sys.executable, "-c", "from leo.interfaces.cli import cli; cli()", "maintenance", *args],
            env={**os.environ, "LEO_DB_PATH": str(db.get_db_path())},
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        assert "tasks" in result.stdout
    assert not await db.fetchall("SELECT * FROM storage_samples")
