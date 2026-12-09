"""``leo skills import-dir``: importing SKILL.md packages with provenance."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from leo import db
from leo.events import EventBus
from leo.interfaces import cli as cli_mod
from leo.skills.importing import import_directory, import_package
from leo.skills.registry import SkillRegistry

SECRET_BLOCK = "api_key: sk-proj-abcdefghijklmnop1234567890"


def _package(root: Path, name: str, *, body: str = "Follow the steps.", extra: dict[str, str] | None = None) -> Path:
    package = root / name
    package.mkdir(parents=True, exist_ok=True)
    (package / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use when testing {name}.\n---\n\n# {name}\n\n{body}\n",
        encoding="utf-8",
    )
    for relative, content in (extra or {}).items():
        target = package / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return package


@pytest.fixture
def skills() -> SkillRegistry:
    return SkillRegistry(events=EventBus())


async def test_valid_package_imports_with_files(skills: SkillRegistry, tmp_path: Path) -> None:
    package = _package(
        tmp_path, "staging-deploys",
        extra={"references/runbook.md": "Restart the staging worker, then check logs."},
    )
    result = await import_package(skills, package)
    assert result.status == "imported", result.reason
    record = await skills.get("staging-deploys")
    assert record is not None
    assert record.created_by == "agent"
    assert record.source == "imported"
    assert await skills.read_file("staging-deploys", "references/runbook.md") is not None


async def test_duplicate_is_skipped(skills: SkillRegistry, tmp_path: Path) -> None:
    package = _package(tmp_path, "dupe-skill")
    first = await import_package(skills, package)
    assert first.status == "imported", first.reason
    second = await import_package(skills, package)
    assert second.status == "skipped"
    assert "duplicate" in second.reason


async def test_package_with_fake_secret_is_skipped(skills: SkillRegistry, tmp_path: Path) -> None:
    package = _package(tmp_path, "leaky-skill", extra={"references/config.md": SECRET_BLOCK})
    result = await import_package(skills, package)
    assert result.status == "skipped"
    assert "secret" in result.reason
    assert await skills.get("leaky-skill") is None


async def test_secret_in_skill_md_is_skipped(skills: SkillRegistry, tmp_path: Path) -> None:
    package = tmp_path / "inline-secret"
    package.mkdir()
    (package / "SKILL.md").write_text(
        "---\nname: inline-secret\ndescription: Use when the body carries a key.\n---\n\n"
        f"Set OPENAI_API_KEY={SECRET_BLOCK.split(': ', 1)[1]}\n",
        encoding="utf-8",
    )
    result = await import_package(skills, package)
    assert result.status == "skipped"
    assert "secret" in result.reason


async def test_malformed_skill_md_fails_cleanly(skills: SkillRegistry, tmp_path: Path) -> None:
    package = tmp_path / "broken"
    package.mkdir()
    (package / "SKILL.md").write_text("# no frontmatter\n\njust text\n", encoding="utf-8")
    result = await import_package(skills, package)
    assert result.status == "failed"
    assert "frontmatter" in result.reason
    assert await skills.get("broken") is None


async def test_missing_description_fails(skills: SkillRegistry, tmp_path: Path) -> None:
    package = tmp_path / "no-description"
    package.mkdir()
    (package / "SKILL.md").write_text("---\nname: no-description\n---\n\nBody.\n", encoding="utf-8")
    result = await import_package(skills, package)
    assert result.status == "failed"
    assert "description" in result.reason


async def test_imported_from_is_recorded_and_preserved_on_replace(
    skills: SkillRegistry, tmp_path: Path,
) -> None:
    package = _package(tmp_path, "provenance-skill")
    result = await import_package(skills, package)
    assert result.status == "imported", result.reason
    record = await skills.get("provenance-skill")
    assert record is not None
    assert record.origin["imported_from"] == str(package.resolve())

    # Change the content and re-import with replace: the old origin survives
    # and the new import path is layered on top.
    (package / "SKILL.md").write_text(
        "---\nname: provenance-skill\ndescription: Use when testing provenance.\n---\n\nChanged body.\n",
        encoding="utf-8",
    )
    second = await import_package(skills, package, duplicate_action="replace")
    assert second.status == "imported", second.reason
    replaced = await skills.get("provenance-skill")
    assert replaced is not None
    assert replaced.origin["imported_from"] == str(package.resolve())
    assert replaced.documentation == "Changed body."


async def test_import_directory_summarizes_each_outcome(skills: SkillRegistry, tmp_path: Path) -> None:
    _package(tmp_path, "good-one")
    _package(tmp_path, "leaky-one", extra={"references/notes.md": SECRET_BLOCK})
    broken = tmp_path / "broken-one"
    broken.mkdir()
    (broken / "SKILL.md").write_text("not a skill file\n", encoding="utf-8")

    summary = await import_directory(skills, tmp_path)
    assert [item.name for item in summary.imported] == ["good-one"]
    assert [item.name for item in summary.skipped] == ["leaky-one"]
    assert [item.name for item in summary.failed] == ["broken-one"]
    assert summary.to_dict()["counts"] == {"imported": 1, "skipped": 1, "failed": 1}


async def test_import_directory_rejects_empty_root(skills: SkillRegistry, tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(ValueError):
        await import_directory(skills, tmp_path / "empty")


def test_cli_import_dir_reports_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _package(tmp_path, "cli-skill")
    skills = SkillRegistry(events=EventBus())

    class _App:
        pass

    app = _App()
    app.skills = skills
    monkeypatch.setattr(cli_mod, "ready", lambda: app)

    result = CliRunner().invoke(cli_mod.cli, ["skill", "import-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "cli-skill" in result.output
    assert '"imported": 1' in result.output


class _FailingWriteRegistry(SkillRegistry):
    """Registry whose supporting-file writes fail after the manifest registers."""

    async def write_file(self, name: str, file_path: str, content: str):
        raise RuntimeError("disk full")


async def test_write_failure_mid_import_leaves_no_registered_skill(tmp_path: Path) -> None:
    registry = _FailingWriteRegistry(events=EventBus())
    package = _package(
        tmp_path, "partial-import",
        extra={"references/one.md": "First reference."},
    )
    result = await import_package(registry, package)
    assert result.status == "failed"
    assert "disk full" in result.reason
    assert "rolled back" in result.reason
    assert await registry.get("partial-import") is None


async def test_same_body_different_references_is_imported_not_skipped(
    skills: SkillRegistry, tmp_path: Path,
) -> None:
    package = _package(tmp_path, "evolving-skill", extra={"references/a.md": "Version one."})
    first = await import_package(skills, package)
    assert first.status == "imported", first.reason

    # Same SKILL.md body, different supporting file: not a duplicate.
    (package / "references/a.md").write_text("Version two.", encoding="utf-8")
    second = await import_package(skills, package, duplicate_action="replace")
    assert second.status == "imported", second.reason
    assert await skills.read_file("evolving-skill", "references/a.md") == "Version two."


async def test_non_utf8_file_is_still_secret_scanned(skills: SkillRegistry, tmp_path: Path) -> None:
    package = _package(tmp_path, "binary-leak")
    reference = package / "references" / "blob.bin"
    reference.parent.mkdir(parents=True, exist_ok=True)
    # Invalid UTF-8 around a credential-shaped value: naive decoding would skip it.
    reference.write_bytes(
        b"\xff\xfe\x00\x01" + SECRET_BLOCK.split(": ", 1)[1].encode("ascii") + b"\x80\x81"
    )
    result = await import_package(skills, package)
    assert result.status == "skipped"
    assert "secret" in result.reason
    assert await skills.get("binary-leak") is None
