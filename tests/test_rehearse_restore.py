"""Isolated checks for the clean-host restore drill (DEV09 / M12).

Every test runs on synthetic state under pytest's own ``tmp_path``: no
operator home, credential, network or scheduler is involved. These assert the
drill's report contract and its guards, not a live recovery.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from scripts import rehearse_restore as drill


def test_clean_host_restore_drill_passes(tmp_path: Path) -> None:
    report = drill.run_drill(workdir=tmp_path / "drill")

    assert report["ok"] is True
    checks = report["checks"]

    # The recovery point and the restored copy agree, and both are sound.
    assert checks["snapshot_verified"] is True
    assert checks["integrity"] == {"snapshot": "ok", "restored": "ok"}
    assert checks["foreign_keys"] == {
        "snapshot_violations": 0,
        "restored_violations": 0,
    }
    assert checks["counts"]["snapshot_matches_restored"] is True
    assert checks["counts"]["fixture_matches_restored"] is True

    # Skill documents, attachments and workspace files survive with their hashes.
    assert checks["skill_hashes"]["checked"] >= 2
    assert checks["skill_hashes"]["mismatched"] == 0
    assert checks["attachment_hashes"]["checked"] >= 2
    assert checks["attachment_hashes"]["mismatched"] == 0
    assert checks["workspace_hashes"]["checked"] >= 2
    assert checks["workspace_hashes"]["mismatched"] == 0

    # The schedule stays inert and nothing left the process.
    assert checks["schedule"]["status"] == "paused"
    assert checks["schedule"]["enabled"] == 0
    assert checks["schedule"]["claimed_count"] == 0
    assert checks["outbound_actions"] == 0
    assert checks["scheduler_started"] is False
    assert checks["scheduler_threads"] == []

    # Both refusals are exercised: existing destination, altered archives.
    assert checks["existing_destination_refused"] is True
    assert len(checks["altered_archives_rejected"]) == 3

    # Timing and recovery-point age are reported, not inferred.
    assert report["elapsed_seconds"] >= 0
    assert report["recovery_point"]["age_seconds"] >= 2 * 3600 - 300

    # Settings carry references only, and the restore landed in a new home.
    references = report["settings_references"]
    assert references["resolved"] is False
    assert references["env_names"] == ["LEO_DRILL_MODEL_API_KEY"]
    assert references["literal_secret_fields"] == []
    restored = Path(report["workdir"]) / "recovered-home" / "data" / "leo.db"
    assert restored.is_file()
    assert not list(restored.parent.glob("leo.db-*")), "no WAL/SHM sidecars"


def test_outbound_guard_blocks_and_records_the_attempt() -> None:
    with pytest.raises(drill.DrillError, match="outbound"):
        with drill.outbound_guard() as guard:
            socket.create_connection(("example.invalid", 80), timeout=1)
    assert guard.attempts == ["socket.create_connection"]


def test_settings_fixture_is_a_valid_leo_config(tmp_path: Path, monkeypatch) -> None:
    """The fixture must be real settings with references, never invented keys."""
    from leo.config import Settings

    fixture = drill.build_fixture(tmp_path / "home")
    text = (fixture.home / "leo.yaml").read_text(encoding="utf-8")
    references = drill.scan_settings_references(text)
    assert references["env_names"] == ["LEO_DRILL_MODEL_API_KEY"]
    assert references["literal_secret_fields"] == []

    monkeypatch.chdir(fixture.home)
    settings = Settings.load(fixture.home / "leo.yaml")
    assert settings.security.notify.enabled is False
    assert settings.storage.snapshot_compress is True
    provider = settings.models.providers["drill-mock"]
    assert provider.api_key_env == "LEO_DRILL_MODEL_API_KEY"
