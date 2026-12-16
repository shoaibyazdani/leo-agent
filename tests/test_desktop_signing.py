"""Static and fixture tests for the signed desktop release lane."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "desktop-signed-release.yml"
SCRIPTS = ROOT / "scripts" / "desktop-release"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_signed_workflow_targets_three_native_platforms_from_one_commit() -> None:
    data = _workflow()
    build = data["jobs"]["build"]
    entries = {m["name"]: m for m in build["strategy"]["matrix"]["include"]}
    assert set(entries) == {"windows-x64", "macos-arm64", "macos-x64"}
    assert entries["windows-x64"]["os"] == "windows-latest"
    assert entries["macos-arm64"]["os"] == "macos-15"
    assert entries["macos-x64"]["os"] == "macos-15-intel"
    assert entries["windows-x64"]["arch"] == "x64"
    assert entries["macos-arm64"]["arch"] == "arm64"
    assert entries["macos-x64"]["arch"] == "x64"
    assert data["on"]["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in data["on"]
    # The draft release job depends on all three native builds, the preflight
    # and the credential gate.
    draft = data["jobs"]["draft-release"]
    assert set(draft["needs"]) == {"preflight", "signing-gate", "build"}


def test_signed_workflow_skips_cleanly_when_credentials_are_absent() -> None:
    data = _workflow()
    gate = data["jobs"]["signing-gate"]
    assert gate["environment"] == "release-signing"
    assert gate["outputs"]["configured"]
    text = json.dumps(gate)
    assert "skipped cleanly" in text
    assert data["jobs"]["build"]["if"] == "needs.signing-gate.outputs.configured == 'true'"
    assert data["jobs"]["draft-release"]["if"] == "needs.signing-gate.outputs.configured == 'true'"
    assert "signing-gate" in data["jobs"]["build"]["needs"]


def test_signed_workflow_uses_protected_environments_and_least_privilege() -> None:
    data = _workflow()
    assert data["permissions"]["contents"] == "read"
    assert data["permissions"]["actions"] == "read"
    assert data["jobs"]["build"]["environment"] == "release-signing"
    assert data["jobs"]["draft-release"]["environment"] == "release-draft"
    # Only the draft job has contents: write; the build jobs cannot publish.
    assert "permissions" not in data["jobs"]["build"]
    assert data["jobs"]["draft-release"]["permissions"]["contents"] == "write"
    # No signing environment secrets are referenced by the draft job.
    draft_text = json.dumps(data["jobs"]["draft-release"])
    for secret in ("MAC_CSC_LINK", "WINDOWS_CSC_LINK", "APPLE_APP_SPECIFIC_PASSWORD", "WINDOWS_CSC_KEY_PASSWORD"):
        assert secret not in draft_text


def test_signed_workflow_never_auto_publishes() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "--draft" in text
    assert "publish never" in text
    assert "never publishes" in text or "never publish" in text


def test_signed_workflow_references_existing_scripts_and_secret_names() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for script in (
        "scripts/desktop-release/verify.mjs",
        "scripts/desktop-release/verify-signatures.mjs",
        "scripts/desktop-release/sign-windows-payload.ps1",
        "scripts/desktop-release/notarize-mac.sh",
        "scripts/desktop-release/assemble-release.mjs",
    ):
        assert (ROOT / script).is_file(), script
        assert script in text
    for secret in (
        "secrets.MAC_CSC_LINK",
        "secrets.MAC_CSC_KEY_PASSWORD",
        "secrets.MAC_SIGNING_IDENTITY",
        "secrets.APPLE_ID",
        "secrets.APPLE_APP_SPECIFIC_PASSWORD",
        "secrets.APPLE_TEAM_ID",
        "secrets.WINDOWS_CSC_LINK",
        "secrets.WINDOWS_CSC_KEY_PASSWORD",
        "secrets.WINDOWS_PUBLISHER_NAME",
    ):
        assert secret in text


def test_signing_documentation_covers_required_credentials_and_owner_gate() -> None:
    doc = (ROOT / "docs" / "desktop-release" / "SIGNING.md").read_text(encoding="utf-8")
    for expected in (
        "release-signing",
        "release-draft",
        "environment secrets",
        "Rollback and recovery",
        "Developer ID Application",
        "notarytool submit --wait",
        "WIN_CSC_LINK",
        "signtool",
        "SHA256SUMS",
        "draft",
    ):
        assert expected in doc


def test_notarize_script_is_valid_bash() -> None:
    result = subprocess.run(["bash", "-n", str(SCRIPTS / "notarize-mac.sh")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (SCRIPTS / "notarize-mac.sh").stat().st_mode & 0o111


def test_notarize_script_fails_without_credentials(tmp_path: Path) -> None:
    dmg = tmp_path / "fake.dmg"
    dmg.write_bytes(b"not a real dmg")
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
    }
    result = subprocess.run(
        ["bash", str(SCRIPTS / "notarize-mac.sh"), str(dmg)],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode != 0
    assert "no notarization credentials configured" in result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required for JS signing tests")
def test_verify_signatures_and_assemble_fixtures() -> None:
    result = subprocess.run(
        ["node", "--test", str(SCRIPTS / "signatures.test.mjs")],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_javascript_syntax() -> None:
    if shutil.which("node") is None:
        pytest.skip("node is required")
    for name in ("verify-signatures.mjs", "assemble-release.mjs", "signatures.test.mjs"):
        result = subprocess.run(["node", "--check", str(SCRIPTS / name)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr


def test_windows_payload_signing_script_fails_without_certificate_text() -> None:
    script = (SCRIPTS / "sign-windows-payload.ps1").read_text(encoding="utf-8")
    # Fail closed: no silent unsigned success path.
    assert "refusing to sign without a certificate" in script or "is required" in script
    assert "throw " in script
    assert "signtool" in script
    assert "/fd SHA256" in script and "/tr $TimestampUrl" in script
    assert "Get-AuthenticodeSignature" in script
