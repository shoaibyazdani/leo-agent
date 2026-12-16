"""Import on-disk ``SKILL.md`` packages into the native skill registry.

A package is a directory containing one ``SKILL.md`` plus optional supporting
files. Importing is deliberately conservative because the source tree is
untrusted data:

* the frontmatter must declare a usable ``name`` and ``description``; a body
  that is empty, oversized or not valid UTF-8 is refused,
* every bundled file must stay inside the package (no ``..`` segment, no
  symlink that resolves outside the root) and fit the text-only size limit,
* credential-shaped content anywhere in the package skips it: a secret copied
  into durable skill text is a disclosure, not a warning; readable non-UTF-8
  files are scanned too (invalid bytes are replaced, never dropped), and files
  whose bytes cannot be read at all are named in the summary rather than
  assumed clean,
* a package whose name and full content hash already match an installed skill
  is skipped as a duplicate; a matching SKILL.md body alone is not a duplicate
  because the supporting files may differ,
* an import that fails after registration is rolled back: the skill is
  unregistered (or, for a replace, its previous manifest and files are
  restored) so no partial bundle stays installed.

Nothing from the package is ever executed. The provenance of the source
directory is recorded on ``origin.imported_from`` so a later review can tell
where an imported skill came from.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..contracts import SkillManifest
from .sanitize import (
    MAX_DOCUMENTATION_CHARS,
    MAX_FILE_BYTES,
    scan_text,
    validate_description,
    validate_relative_path,
)

SKILL_FILE = "SKILL.md"
# Bound the work one import can do on an untrusted tree.
MAX_PACKAGE_FILES = 200
MAX_PACKAGE_BYTES = 8 * 1024 * 1024

_SKILL_MD_RE = re.compile(
    r"\A---\s*\n(?P<front>.*?)\n---\s*(?:\n(?P<body>.*))?\Z", re.DOTALL
)


@dataclass
class PackageResult:
    """Outcome for one package: ``imported``, ``skipped`` or ``failed``."""

    name: str
    path: str
    status: str
    reason: str = ""
    files: list[str] = field(default_factory=list)
    imported_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "status": self.status,
            "reason": self.reason,
            "files": self.files,
            "imported_from": self.imported_from,
        }


@dataclass
class ImportSummary:
    """Aggregate of one ``import-dir`` run."""

    root: str
    imported: list[PackageResult] = field(default_factory=list)
    skipped: list[PackageResult] = field(default_factory=list)
    failed: list[PackageResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "counts": {
                "imported": len(self.imported),
                "skipped": len(self.skipped),
                "failed": len(self.failed),
            },
            "imported": [item.to_dict() for item in self.imported],
            "skipped": [item.to_dict() for item in self.skipped],
            "failed": [item.to_dict() for item in self.failed],
        }


def _discover(root: Path) -> list[Path]:
    """Return package directories: ``root`` itself and every child with SKILL.md."""
    packages: list[Path] = []
    if (root / SKILL_FILE).is_file():
        packages.append(root)
    for path in sorted(root.rglob(SKILL_FILE)):
        if not path.is_file():
            continue
        package = path.parent
        if package == root:
            continue
        # A nested SKILL.md inside an already-discovered bundle belongs to the
        # outer package's supporting files, not a second package.
        if any(parent in packages for parent in package.parents):
            continue
        packages.append(package)
    return packages


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _package_files(package: Path) -> tuple[list[tuple[str, Path]], str | None]:
    """Inventory a package's files, refusing escapes, symlinks and oversize."""
    resolved_root = package.resolve()
    files: list[tuple[str, Path]] = []
    total = 0
    for path in sorted(package.rglob("*")):
        if path.is_dir():
            continue
        relative = path.relative_to(package).as_posix()
        if len(files) >= MAX_PACKAGE_FILES:
            return files, f"package has more than {MAX_PACKAGE_FILES} files"
        if ".." in Path(relative).parts:
            return files, f"unsafe path in package: {relative!r}"
        if path.is_symlink():
            try:
                target = path.resolve()
            except (OSError, RuntimeError):
                return files, f"unresolvable symlink in package: {relative!r}"
            if not _within(target, resolved_root):
                return files, f"symlink escapes the package: {relative!r}"
            return files, "symlinks are not imported; copy the real file instead"
        try:
            size = path.stat().st_size
        except OSError:
            return files, f"unreadable file in package: {relative!r}"
        total += size
        if total > MAX_PACKAGE_BYTES:
            return files, f"package exceeds {MAX_PACKAGE_BYTES:,} bytes"
        files.append((relative, path))
    return files, None


def _read_text(path: Path) -> tuple[str | None, str | None]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        return None, f"could not read {path.name}: {exc.__class__.__name__}"
    if len(data) > MAX_FILE_BYTES:
        return None, f"{path.name} is {len(data):,} bytes (limit: {MAX_FILE_BYTES:,})"
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, f"{path.name} is not valid UTF-8 text"


def _parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, str | None, str]:
    match = _SKILL_MD_RE.match(text)
    if not match:
        return None, "SKILL.md has no YAML frontmatter delimited by ---", ""
    try:
        front = yaml.safe_load(match.group("front")) or {}
    except yaml.YAMLError as exc:
        return None, f"SKILL.md frontmatter is not valid YAML: {exc.__class__.__name__}", ""
    if not isinstance(front, dict):
        return None, "SKILL.md frontmatter must be a mapping", ""
    return front, None, (match.group("body") or "").strip()


def _content_hash(files: list[tuple[str, Path]]) -> str:
    digest = hashlib.sha256()
    for relative, path in sorted(files, key=lambda item: item[0]):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<unreadable>")
        digest.update(b"\0")
    return digest.hexdigest()


# The workspace pilot reuses the exact import parser and full-package hash, so
# a workspace package and an imported package are comparable by construction.
parse_skill_md = _parse_frontmatter
content_hash = _content_hash


def _secrets(files: list[tuple[str, Path]]) -> tuple[list[str], list[str]]:
    """Credential-shaped findings anywhere in the package (SKILL.md included).

    Returns ``(findings, unscanned)``. Every file that can be read is scanned:
    non-UTF-8 bytes are decoded with replacement characters so a credential is
    never hidden by an invalid byte, and oversize text is scanned whole anyway
    (the size limit is enforced later for files that are actually stored). A
    file whose bytes cannot be read at all cannot be scanned, so its name is
    returned in ``unscanned`` and the caller reports the gap instead of
    treating it as clean.
    """
    findings: list[str] = []
    unscanned: list[str] = []
    for relative, path in files:
        try:
            data = path.read_bytes()
        except OSError:
            unscanned.append(relative)
            continue
        text = data.decode("utf-8", errors="replace")
        _, errors, _ = scan_text(text, field=relative)
        findings.extend(errors)
    return sorted(set(findings)), sorted(set(unscanned))


def _build_manifest(
    front: dict[str, Any], body: str, files: list[tuple[str, Path]], imported_from: str,
    content_hash: str,
) -> tuple[SkillManifest | None, list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    raw_name = front.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        errors.append("SKILL.md frontmatter has no 'name'")
        name = ""
    else:
        name = raw_name.strip()
    raw_description = front.get("description")
    if not isinstance(raw_description, str) or not raw_description.strip():
        errors.append("SKILL.md frontmatter has no 'description'")
        description = ""
    else:
        description, description_errors = validate_description(raw_description)
        errors.extend(description_errors)
    if errors:
        return None, errors

    documentation = body
    if not documentation:
        errors.append("SKILL.md has an empty body")
        return None, errors
    clean, scan_errors, scan_warnings = scan_text(documentation, field="SKILL.md")
    if scan_errors:
        return None, scan_errors
    warnings.extend(scan_warnings)
    if len(clean) > MAX_DOCUMENTATION_CHARS:
        errors.append(
            f"documentation is {len(clean):,} characters "
            f"(limit: {MAX_DOCUMENTATION_CHARS:,})"
        )
        return None, errors

    category = front.get("category")
    category = str(category).strip() if isinstance(category, str) and category.strip() else "general"
    author = front.get("author")
    author = str(author).strip() if isinstance(author, str) and author.strip() else "imported"
    permissions = [
        token for token in (front.get("permissions") or [])
        if isinstance(token, str) and token.strip()
    ] if isinstance(front.get("permissions"), list) else []

    manifest = SkillManifest(
        name=name,
        description=description,
        version="0.0.0",
        author=author[:120],
        category=category[:64],
        permissions=permissions,
        input_schema={},
        output_schema={},
        source="imported",
        version_source="unspecified",
        documentation=clean,
        tests=[],
        created_by="agent",
        origin={
            "imported_from": imported_from,
            "import_content_hash": content_hash,
        },
        provenance={
            "source_path": imported_from,
            "content_hash": content_hash,
            "ecosystem": "skill.md",
        },
    )
    return manifest, warnings


async def _rollback_import(
    skills: Any,
    manifest: SkillManifest,
    existing: Any,
    registered: bool,
    stored: list[str],
    previous_files: dict[str, str],
) -> str:
    """Undo a partially applied import; return a note describing any failure.

    A fresh import is unregistered. A replace restores the previous manifest and
    the files it overwrote, and removes files the failed import added. Rollback
    is best effort: if it fails, the note says so instead of hiding it.
    """
    if not registered:
        return ""
    try:
        if existing is None:
            await skills.unregister(manifest.name)
            return "rolled back: skill unregistered"
        previous_manifest = SkillManifest(
            **existing.model_dump(include=set(SkillManifest.model_fields))
        )
        await skills.register(previous_manifest, replace=True)
        for file_path in stored:
            if file_path in previous_files:
                await skills.write_file(manifest.name, file_path, previous_files[file_path])
            else:
                await skills.remove_file(manifest.name, file_path)
        return "rolled back: previous version restored"
    except Exception as exc:  # noqa: BLE001 - report, never mask the original error
        return f"rollback failed: {type(exc).__name__}: {exc}"


async def import_package(
    skills: Any, package: Path, *, duplicate_action: str = "skip",
) -> PackageResult:
    """Validate, scan and import one ``SKILL.md`` package."""
    imported_from = str(package.resolve())
    label = package.name or imported_from

    files, file_error = _package_files(package)
    if file_error:
        return PackageResult(label, imported_from, "failed", file_error)

    skill_md = next((path for relative, path in files if relative == SKILL_FILE), None)
    if skill_md is None:
        return PackageResult(label, imported_from, "failed", "SKILL.md not found at the package root")

    text, read_error = _read_text(skill_md)
    if read_error:
        return PackageResult(label, imported_from, "failed", read_error)
    front, parse_error, body = _parse_frontmatter(text)
    if parse_error:
        return PackageResult(label, imported_from, "failed", parse_error)

    content_hash = _content_hash(files)
    secret_findings, unscanned = _secrets(files)
    if secret_findings:
        return PackageResult(
            label, imported_from, "skipped",
            "possible secret in package: " + secret_findings[0],
        )

    manifest, problems = _build_manifest(front, body, files, imported_from, content_hash)
    if manifest is None:
        return PackageResult(label, imported_from, "failed", "; ".join(problems))
    label = manifest.name

    existing = await skills.get(manifest.name)
    if existing is not None:
        existing_origin = existing.origin if isinstance(existing.origin, dict) else {}
        # Duplicate means the whole package matches: same full content hash.
        # A matching SKILL.md body is not enough -- the supporting files (or an
        # entire file) may differ, and skipping would silently drop them.
        same_hash = existing_origin.get("import_content_hash") == content_hash
        if same_hash:
            return PackageResult(
                label, imported_from, "skipped",
                f"duplicate: skill '{manifest.name}' is already installed",
            )
        if duplicate_action == "skip":
            return PackageResult(
                label, imported_from, "skipped",
                f"name collision: skill '{manifest.name}' already exists with different content",
            )
        # replace: keep the existing provenance under the new import record.
        manifest.origin = {**existing_origin, **manifest.origin}

    validation = skills.validate(manifest)
    if not validation.valid:
        return PackageResult(label, imported_from, "failed", "; ".join(validation.errors))

    stored: list[str] = []
    skipped_unsupported: list[str] = []
    registered = False
    previous_files: dict[str, str] = {}
    if existing is not None:
        # Capture the files a replace will overwrite so a failed import can
        # restore them exactly instead of leaving a mixed bundle.
        for item in await skills.files(manifest.name):
            previous_content = await skills.read_file(manifest.name, str(item["path"]))
            if previous_content is not None:
                previous_files[str(item["path"])] = previous_content
    try:
        await skills.register(manifest, replace=existing is not None)
        registered = True
        for relative, path in files:
            if relative == SKILL_FILE:
                continue
            normalized, path_error = validate_relative_path(relative)
            if path_error:
                # Text outside references/templates/scripts is not part of the
                # durable bundle; report it rather than dropping it silently.
                skipped_unsupported.append(f"{relative}: {path_error}")
                continue
            content, content_error = _read_text(path)
            if content_error or content is None:
                skipped_unsupported.append(f"{relative}: {content_error}")
                continue
            await skills.write_file(manifest.name, normalized, content)
            stored.append(normalized)
    except Exception as exc:  # noqa: BLE001 - any failure must roll back, not escape
        rollback_note = await _rollback_import(
            skills, manifest, existing, registered, stored, previous_files,
        )
        reason = f"{type(exc).__name__}: {exc}"
        if rollback_note:
            reason += f" ({rollback_note})"
        return PackageResult(label, imported_from, "failed", reason)

    reason = "recorded origin.imported_from"
    if skipped_unsupported:
        reason += (
            f"; {len(skipped_unsupported)} bundled file(s) not stored "
            "(only references/, templates/ and scripts/ are imported)"
        )
    if unscanned:
        reason += (
            f"; {len(unscanned)} file(s) could not be read for the secret scan "
            f"({', '.join(unscanned)})"
        )
    return PackageResult(
        label, imported_from, "imported", reason,
        files=stored, imported_from=imported_from,
    )


async def import_directory(
    skills: Any, directory: str | Path, *, duplicate_action: str = "skip",
) -> ImportSummary:
    """Import every ``SKILL.md`` package under ``directory``."""
    root = Path(directory).expanduser()
    summary = ImportSummary(root=str(root.resolve()) if root.exists() else str(root))
    if not root.exists():
        raise ValueError(f"not a directory: {root}")
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    packages = _discover(root)
    if not packages:
        raise ValueError(f"no SKILL.md packages found under {root}")
    for package in packages:
        result = await import_package(skills, package, duplicate_action=duplicate_action)
        if result.status == "imported":
            summary.imported.append(result)
        elif result.status == "skipped":
            summary.skipped.append(result)
        else:
            summary.failed.append(result)
    return summary


__all__ = [
    "ImportSummary",
    "PackageResult",
    "content_hash",
    "import_directory",
    "import_package",
    "parse_skill_md",
]
