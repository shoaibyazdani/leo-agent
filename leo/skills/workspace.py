"""Versioned, opt-in workspace for exactly one documentation skill at a time.

A workspace skill is a single folder::

    <root>/<skill-name>/
        SKILL.md
        references/…  templates/…  scripts/…

Presence of the folder is **not** activation. The operator opts in by creating
a marker in ``kv`` (``skillworkspace:<name>``); the marker records the
generation, the last indexed hashes, the reviewed package hash and the state.
Nothing here changes the schema, config or any shared contract.

File authority
--------------
============================  ==========================================
Artifact                      Authority
============================  ==========================================
name, description, category,  workspace file (validated)
version, permissions,         workspace file (validated)
dependencies, body
references/templates/scripts  workspace file (validated + scanned)
enabled, status, state,       DB / operator only; never read from disk
pinned, locked, usage
provenance approval, handler, DB / operator only; never read from disk
entrypoint
generation, base hashes,      ``kv`` marker (rebuild metadata)
reviewed hash, state
============================  ==========================================

Any other frontmatter key is ignored: a file can never grant itself lifecycle
state, executable capability or provenance approval.

Rebuild semantics
-----------------
``WorkspaceIndex.reconcile`` runs after the registry has loaded the database
(at startup and on demand). For every enabled marker it locks the skill, hashes
the disk files, compares them with the marker's base and with the current DB
content, validates changed content through the same sanitizers an import uses,
and then either indexes one complete generation or records a conflict. A fresh
registry instance rebuilds the same index from the marker and the files, so a
restart needs no extra state. If the DB row is missing but the disk matches the
marker's reviewed generation, the row is rebuilt from disk.

State machine
-------------
* folder alone (no marker) -> reported ``needs-review``; never adopted;
* marker enabled, disk never reviewed -> ``needs-review``; DB untouched;
* reviewed disk -> ``active``; indexed in one transaction;
* disk and DB both changed since the base and differ -> ``conflict``;
  excluded from the prompt index until an operator chooses a side;
* folder missing -> ``detached``; last-known-good DB content is retained;
* marker disabled -> ``disabled``; the workspace stops reconciling and the
  DB-only skill behaves exactly as before.

Writes are journaled (``skillworkspace-journal:<name>``): temp file -> fsync ->
atomic rename, then the DB update, then the journal is cleared. A restart
completes or discards an interrupted journal instead of leaving a mixed
generation. Rollback reuses the bounded ``skillsnap:`` snapshots.

No Git command is ever run from this module.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Iterator

import yaml

from .. import db
from ..contracts import SkillManifest, utcnow
from . import snapshots as skill_snapshots
from .importing import (
    MAX_PACKAGE_BYTES,
    MAX_PACKAGE_FILES,
    SKILL_FILE,
    content_hash as package_content_hash,
    parse_skill_md,
)
from .sanitize import (
    ALLOWED_SUBDIRS,
    MAX_DOCUMENTATION_CHARS,
    MAX_FILE_BYTES,
    scan_text,
    validate_description,
    validate_relative_path,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .registry import SkillRegistry

MARKER_PREFIX = "skillworkspace:"
JOURNAL_PREFIX = "skillworkspace-journal:"
LOCK_DIRNAME = ".locks"
TEMP_PREFIX = ".tmp-"

# Frontmatter keys the file owns. Everything else is DB/operator authority.
FILE_AUTHORITY_FIELDS = frozenset({
    "name", "description", "category", "version", "permissions", "dependencies",
})
DB_ONLY_FIELDS = frozenset({
    "enabled", "status", "state", "pinned", "locked", "usage", "health",
    "provenance", "provenance_verified", "provenance_approval_id",
    "handler", "entrypoint", "created_by", "gates", "input_schema",
    "output_schema", "tests", "bundle", "origin",
})

# Marker states.
NEEDS_REVIEW = "needs-review"
ACTIVE = "active"
CONFLICT = "conflict"
DETACHED = "detached"
DISABLED = "disabled"

MANIFEST_AUTHORITY = (
    "name", "description", "version", "author", "category",
    "permissions", "dependencies", "documentation",
)


def marker_key(name: str) -> str:
    return f"{MARKER_PREFIX}{name}"


def journal_key(name: str) -> str:
    return f"{JOURNAL_PREFIX}{name}"


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()


def fingerprint(hashes: dict[str, str]) -> str:
    """One package hash over every semantic file hash, path-sorted."""
    payload = json.dumps(
        {str(key): str(value) for key, value in sorted(hashes.items())},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def manifest_fingerprint(manifest: SkillManifest) -> str:
    """Hash only the fields a workspace file is allowed to own."""
    payload = {name: getattr(manifest, name) for name in MANIFEST_AUTHORITY}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Marker
# ---------------------------------------------------------------------------


@dataclass
class Marker:
    """Durable rebuild metadata for one opted-in folder (stored in ``kv``)."""

    name: str
    enabled: bool = False
    state: str = NEEDS_REVIEW
    generation: int = 0
    base: dict[str, str] = field(default_factory=dict)
    db_base: dict[str, str] = field(default_factory=dict)
    reviewed: str | None = None
    indexed: str | None = None
    reviewed_by: str | None = None
    reviewed_at: str | None = None
    detail: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "enabled": self.enabled,
            "state": self.state,
            "generation": self.generation,
            "base": dict(self.base),
            "db_base": dict(self.db_base),
            "reviewed": self.reviewed,
            "indexed": self.indexed,
            "reviewed_by": self.reviewed_by,
            "reviewed_at": self.reviewed_at,
            "detail": self.detail,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Marker":
        return cls(
            name=str(value.get("name") or ""),
            enabled=bool(value.get("enabled")),
            state=str(value.get("state") or NEEDS_REVIEW),
            generation=int(value.get("generation") or 0),
            base={str(k): str(v) for k, v in (value.get("base") or {}).items()},
            db_base={str(k): str(v) for k, v in (value.get("db_base") or {}).items()},
            reviewed=str(value["reviewed"]) if value.get("reviewed") is not None else None,
            indexed=str(value["indexed"]) if value.get("indexed") is not None else None,
            reviewed_by=str(value["reviewed_by"]) if value.get("reviewed_by") is not None else None,
            reviewed_at=str(value["reviewed_at"]) if value.get("reviewed_at") is not None else None,
            detail=str(value.get("detail") or ""),
            created_at=str(value.get("created_at") or ""),
            updated_at=str(value.get("updated_at") or ""),
        )


def _parse_json(value: Any) -> dict[str, Any] | None:
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


# ---------------------------------------------------------------------------
# Inventory: the untrusted folder is read once, under bounds
# ---------------------------------------------------------------------------


@dataclass
class Inventory:
    root: Path
    entries: dict[str, Path] = field(default_factory=dict)
    text: dict[str, str] = field(default_factory=dict)
    ignored: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def inventory_package(folder: Path) -> Inventory:
    """Read one skill folder, refusing links, escapes and oversize content.

    Only ``SKILL.md`` at the folder root and text files under ``references/``,
    ``templates/`` or ``scripts/`` are part of the package. Anything else is
    reported and ignored, never read into the index.
    """
    folder = Path(folder)
    try:
        root = folder.resolve(strict=True)
    except OSError as exc:
        return Inventory(
            root=folder,
            errors=[f"cannot resolve workspace folder: {exc.__class__.__name__}"],
        )
    inventory = Inventory(root=root)
    if not root.is_dir():
        inventory.errors.append("workspace skill path is not a directory")
        return inventory

    total = 0
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for dirname in list(dirnames):
            candidate = current / dirname
            relative = candidate.relative_to(root).as_posix()
            if candidate.is_symlink():
                dirnames.remove(dirname)
                try:
                    target = candidate.resolve(strict=True)
                except (OSError, RuntimeError):
                    inventory.errors.append(f"unresolvable symlink: {relative!r}")
                    continue
                if not _within(target, root):
                    inventory.errors.append(f"symlink escapes the workspace root: {relative!r}")
                else:
                    inventory.errors.append(f"symlinks are not supported: {relative!r}")
        for filename in sorted(filenames):
            path = current / filename
            relative = path.relative_to(root).as_posix()
            seen += 1
            if seen > MAX_PACKAGE_FILES * 4:
                inventory.errors.append("workspace folder has too many entries")
                return inventory
            try:
                info = path.lstat()
            except OSError as exc:
                inventory.errors.append(f"unreadable entry {relative!r}: {exc.__class__.__name__}")
                continue
            if stat.S_ISLNK(info.st_mode):
                try:
                    target = path.resolve(strict=True)
                except (OSError, RuntimeError):
                    inventory.errors.append(f"unresolvable symlink: {relative!r}")
                    continue
                if not _within(target, root):
                    inventory.errors.append(f"symlink escapes the workspace root: {relative!r}")
                else:
                    inventory.errors.append(f"symlinks are not supported: {relative!r}")
                continue
            if not stat.S_ISREG(info.st_mode):
                inventory.errors.append(f"not a regular file: {relative!r}")
                continue
            # A hard link is an alias for an inode that may also live outside
            # the root; refuse it instead of pretending path checks cover it.
            if info.st_nlink > 1:
                inventory.errors.append(f"hardlinked file is not supported: {relative!r}")
                continue
            allowed = relative == SKILL_FILE or (
                len(PurePosixPath(relative).parts) >= 2
                and PurePosixPath(relative).parts[0].lower() in ALLOWED_SUBDIRS
            )
            if not allowed:
                inventory.ignored.append(relative)
                inventory.warnings.append(f"ignored unsupported file: {relative}")
                continue
            _, path_errors, _ = scan_text(relative, field="path")
            if path_errors:
                inventory.errors.append("a file name contains a credential-shaped value")
                continue
            if len(inventory.entries) >= MAX_PACKAGE_FILES:
                inventory.errors.append(f"package has more than {MAX_PACKAGE_FILES} files")
                return inventory
            total += int(info.st_size)
            if total > MAX_PACKAGE_BYTES:
                inventory.errors.append(f"package exceeds {MAX_PACKAGE_BYTES:,} bytes")
                return inventory
            if info.st_size > MAX_FILE_BYTES:
                inventory.errors.append(
                    f"{relative!r} is {info.st_size:,} bytes (limit: {MAX_FILE_BYTES:,})"
                )
                continue
            try:
                data = path.read_bytes()
            except OSError as exc:
                inventory.errors.append(f"could not read {relative!r}: {exc.__class__.__name__}")
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                inventory.errors.append(f"{relative!r} is not valid UTF-8 text")
                continue
            inventory.entries[relative] = path
            inventory.text[relative] = text
    return inventory


# ---------------------------------------------------------------------------
# Package: validated manifest + sanitized files + semantic hashes
# ---------------------------------------------------------------------------


@dataclass
class Package:
    name: str
    manifest: SkillManifest
    stored: dict[str, str]
    hashes: dict[str, str]
    fingerprint: str
    raw_content_hash: str
    warnings: list[str] = field(default_factory=list)


def _clean_list(value: Any, limit: int = 32) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item).strip() for item in value if isinstance(item, str) and item.strip()][:limit]


def build_package(folder: Path, inventory: Inventory) -> tuple[Package | None, list[str]]:
    """Validate the folder into a manifest plus sanitized supporting files."""
    from .registry import _VERSION_RE  # local: avoid an import cycle at module load

    errors: list[str] = list(inventory.errors)
    warnings: list[str] = list(inventory.warnings)
    if errors:
        return None, errors
    raw_skill = inventory.text.get(SKILL_FILE)
    if raw_skill is None:
        return None, ["SKILL.md not found at the package root"]
    clean_raw, scan_errors, scan_warnings = scan_text(raw_skill, field=SKILL_FILE)
    warnings.extend(scan_warnings)
    if scan_errors:
        return None, scan_errors
    front, parse_error, body = parse_skill_md(clean_raw)
    if parse_error:
        return None, [parse_error]
    assert front is not None

    raw_name = front.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        errors.append("SKILL.md frontmatter has no 'name'")
        name = ""
    else:
        name = raw_name.strip()
    folder_name = Path(folder).name
    if name and name != folder_name:
        errors.append(
            f"SKILL.md name {name!r} does not match its folder {folder_name!r}"
        )
    raw_description = front.get("description")
    if not isinstance(raw_description, str) or not raw_description.strip():
        errors.append("SKILL.md frontmatter has no 'description'")
        description = ""
    else:
        description, description_errors = validate_description(raw_description)
        errors.extend(description_errors)

    version = "0.0.0"
    version_source = "unspecified"
    raw_version = front.get("version")
    if isinstance(raw_version, str) and raw_version.strip():
        candidate = raw_version.strip()
        if _VERSION_RE.match(candidate):
            version, version_source = candidate, "declared"
        else:
            version_source = "invalid-declared"
            warnings.append(
                f"ignored invalid version {candidate!r}; using 0.0.0"
            )
    category = front.get("category")
    category = str(category).strip() if isinstance(category, str) and category.strip() else "general"
    permissions = _clean_list(front.get("permissions"))
    dependencies = _clean_list(front.get("dependencies"))

    clean_body, body_errors, body_warnings = scan_text(body, field=SKILL_FILE)
    warnings.extend(body_warnings)
    errors.extend(body_errors)
    if not clean_body:
        errors.append("SKILL.md has an empty body")
    elif len(clean_body) > MAX_DOCUMENTATION_CHARS:
        errors.append(
            f"documentation is {len(clean_body):,} characters "
            f"(limit: {MAX_DOCUMENTATION_CHARS:,})"
        )
    if errors:
        return None, errors

    manifest = SkillManifest(
        name=name,
        description=description,
        version=version,
        author="workspace",
        category=category[:64],
        permissions=permissions,
        dependencies=dependencies,
        source="imported",
        version_source=version_source,
        documentation=clean_body,
        created_by="user",
    )

    stored: dict[str, str] = {}
    hashes: dict[str, str] = {SKILL_FILE: manifest_fingerprint(manifest)}
    for relative, text in sorted(inventory.text.items()):
        if relative == SKILL_FILE:
            continue
        normalized, path_error = validate_relative_path(relative)
        if path_error:
            warnings.append(f"ignored unsupported file {relative!r}: {path_error}")
            continue
        clean, file_errors, file_warnings = scan_text(text, field=normalized)
        warnings.extend(file_warnings)
        if file_errors:
            errors.extend(file_errors)
            continue
        encoded = clean.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            errors.append(f"{normalized!r} is {len(encoded):,} bytes (limit: {MAX_FILE_BYTES:,})")
            continue
        stored[normalized] = clean
        hashes[normalized] = hashlib.sha256(encoded).hexdigest()
    if errors:
        return None, errors

    return Package(
        name=name,
        manifest=manifest,
        stored=stored,
        hashes=hashes,
        fingerprint=fingerprint(hashes),
        raw_content_hash=package_content_hash(sorted(inventory.entries.items())),
        warnings=warnings,
    ), []


# ---------------------------------------------------------------------------
# Filesystem primitives
# ---------------------------------------------------------------------------


def _atomic_write(path: Path, data: bytes) -> None:
    """temp file -> fsync -> atomic rename -> fsync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f"{TEMP_PREFIX}{path.name}.", suffix=".swp"
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name == "posix":
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _safe_target(folder: Path, relative: str) -> Path:
    """Resolve a write target inside ``folder``, refusing symlink components.

    The leaf may not exist yet, so the nearest existing ancestor is resolved
    and every existing component below the folder is checked for a symlink.
    """
    if folder.is_symlink():
        raise ValueError(f"refusing to write through a symlinked skill folder: {folder}")
    try:
        resolved_folder = folder.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"cannot resolve workspace folder: {exc.__class__.__name__}") from exc
    candidate = folder / relative
    ancestor = candidate.parent
    while not ancestor.exists():
        if ancestor == folder or ancestor.parent == ancestor:
            break
        ancestor = ancestor.parent
    try:
        resolved_ancestor = ancestor.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"cannot resolve workspace path: {exc.__class__.__name__}") from exc
    if not _within(resolved_ancestor, resolved_folder):
        raise ValueError(f"path escapes the workspace skill root: {relative!r}")
    probe = candidate.parent
    while probe != folder and _within(probe, folder):
        if probe.is_symlink():
            raise ValueError(f"refusing to write through a symlink: {relative!r}")
        probe = probe.parent
    if candidate.is_symlink():
        raise ValueError(f"refusing to write through a symlink: {relative!r}")
    return candidate


@contextmanager
def skill_lock(root: Path, name: str) -> Iterator[None]:
    """Cross-process lock for one skill (stdlib only; Windows uses msvcrt)."""
    lock_dir = Path(root) / LOCK_DIRNAME
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = open(lock_dir / f"{name}.lock", "a+", encoding="ascii")  # noqa: SIM115 - closed below
    try:
        if os.name == "nt":  # pragma: no cover - exercised only on Windows
            import msvcrt

            # msvcrt locks byte ranges; make sure the file has one byte.
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write("\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":  # pragma: no cover - exercised only on Windows
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _render_skill_md(record: Any) -> str:
    front: dict[str, Any] = {
        "name": record.name,
        "description": record.description,
        "version": record.version,
        "category": record.category,
    }
    if record.permissions:
        front["permissions"] = list(record.permissions)
    if record.dependencies:
        front["dependencies"] = list(record.dependencies)
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
    body = str(record.documentation or "").strip()
    return f"---\n{header}\n---\n\n{body}\n"


# ---------------------------------------------------------------------------
# Workspace index
# ---------------------------------------------------------------------------


class WorkspaceIndex:
    """Reconcile one opted-in SKILL.md folder with the DB-backed skill index."""

    def __init__(self, registry: "SkillRegistry", root: str | Path) -> None:
        self.registry = registry
        self.root = Path(root).expanduser().resolve()

    # -- durable marker/journal ---------------------------------------------

    async def _load_marker(self, name: str) -> Marker | None:
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key=?", (marker_key(name),)
        )
        value = _parse_json(row["value"]) if row is not None else None
        return Marker.from_dict(value) if value is not None else None

    async def _markers(self) -> list[Marker]:
        rows = await db.fetchall(
            "SELECT value FROM kv WHERE key LIKE ? ORDER BY key", (f"{MARKER_PREFIX}%",)
        )
        markers = []
        for row in rows:
            value = _parse_json(row["value"])
            if value is not None:
                marker = Marker.from_dict(value)
                if marker.name:
                    markers.append(marker)
        return markers

    async def _save_marker(self, marker: Marker) -> None:
        now = utcnow()
        marker.updated_at = now
        marker.created_at = marker.created_at or now
        await db.execute(
            "INSERT OR REPLACE INTO kv(key,value,updated_at) VALUES(?,?,?)",
            (
                marker_key(marker.name),
                json.dumps(marker.to_dict(), ensure_ascii=False, sort_keys=True),
                now,
            ),
        )

    async def _load_journal(self, name: str) -> dict[str, Any] | None:
        row = await db.fetchone(
            "SELECT value FROM kv WHERE key=?", (journal_key(name),)
        )
        return _parse_json(row["value"]) if row is not None else None

    async def _save_journal(self, name: str, record: dict[str, Any]) -> None:
        await db.execute(
            "INSERT OR REPLACE INTO kv(key,value,updated_at) VALUES(?,?,?)",
            (
                journal_key(name),
                json.dumps(record, ensure_ascii=False, sort_keys=True, default=str),
                utcnow(),
            ),
        )

    async def _clear_journal(self, name: str) -> None:
        await db.execute("DELETE FROM kv WHERE key=?", (journal_key(name),))

    async def _history(self, name: str, action: str, detail: dict[str, Any]) -> None:
        record = self.registry._skills.get(name)
        version = record.version if record is not None else ""
        await self.registry._history(name, version, action, detail)

    # -- discovery ----------------------------------------------------------

    def folders(self) -> list[str]:
        if not self.root.is_dir():
            return []
        names = []
        for child in sorted(self.root.iterdir()):
            if child.name.startswith(".") or not child.is_dir():
                continue
            if (child / SKILL_FILE).is_file():
                names.append(child.name)
        return names

    def _folder(self, name: str) -> Path:
        if not name or "/" in name or "\\" in name or name in {".", ".."}:
            raise ValueError(f"invalid workspace skill name: {name!r}")
        _, errors, _ = scan_text(name, field="name")
        if errors:
            # Never echo the name: it is the thing that looks like a secret.
            raise ValueError("invalid workspace skill name: credential-shaped value")
        return self.root / name

    async def _require_single_active(self, name: str) -> None:
        """The pilot is one opted-in folder; a second marker must be disabled first."""
        for marker in await self._markers():
            if marker.name != name and marker.enabled:
                raise ValueError(
                    "the pilot workspace holds one opted-in skill at a time; "
                    f"disable {marker.name!r} before enabling {name!r}"
                )

    async def _validated(self, name: str) -> Package:
        folder = self._folder(name)
        if not folder.is_dir():
            raise KeyError(f"workspace folder does not exist: {folder}")
        if folder.is_symlink():
            raise ValueError(f"workspace skill folder must not be a symlink: {folder}")
        inventory = inventory_package(folder)
        package, problems = build_package(folder, inventory)
        if package is None:
            raise ValueError("; ".join(problems))
        validation = self.registry.validate(package.manifest)
        if not validation.valid:
            raise ValueError("invalid skill manifest: " + "; ".join(validation.errors))
        return package

    # -- DB side ------------------------------------------------------------

    async def _db_hashes(self, name: str) -> dict[str, str] | None | str:
        """Current DB content hashes; ``None`` when absent, ``'foreign'`` when not ours."""
        record = self.registry._skills.get(name)
        if record is None:
            return None
        origin = record.origin if isinstance(record.origin, dict) else {}
        if origin.get("workspace") != name:
            return "foreign"
        hashes = {SKILL_FILE: manifest_fingerprint(record)}
        for item in await self.registry.files(name):
            hashes[str(item["path"])] = str(item["sha256"])
        return hashes

    # -- public operations --------------------------------------------------

    async def adopt(
        self, name: str, *, enabled: bool = True, actor: str = "operator",
    ) -> dict[str, Any]:
        """Opt one folder in. Review is still required before anything is indexed."""
        await self.registry._ensure_seeded()
        await self._validated(name)
        if enabled:
            await self._require_single_active(name)
        existing = self.registry._skills.get(name)
        if existing is not None:
            origin = existing.origin if isinstance(existing.origin, dict) else {}
            if origin.get("workspace") != name:
                raise ValueError(
                    f"a DB-only skill named {name!r} already exists; the workspace "
                    "never adopts or overwrites it"
                )
        marker = await self._load_marker(name) or Marker(name=name)
        marker.enabled = bool(enabled)
        marker.state = NEEDS_REVIEW
        await self._save_marker(marker)
        await self._history(name, "workspace.adopted", {
            "folder": str(self._folder(name)), "enabled": marker.enabled, "actor": actor,
        })
        await self.reconcile()
        return (await self._load_marker(name) or marker).to_dict()

    async def review(self, name: str, *, actor: str = "operator") -> dict[str, Any]:
        """Approve the exact current package hash; later edits need a new review."""
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        package = await self._validated(name)
        marker.reviewed = package.fingerprint
        marker.reviewed_by = actor
        marker.reviewed_at = utcnow()
        marker.state = NEEDS_REVIEW
        await self._save_marker(marker)
        await self._history(name, "workspace.reviewed", {
            "content_hash": package.fingerprint, "actor": actor,
            "files": len(package.hashes),
        })
        if marker.enabled:
            await self.reconcile()
        return (await self._load_marker(name) or marker).to_dict()

    async def set_enabled(
        self, name: str, enabled: bool, *, actor: str = "operator",
    ) -> dict[str, Any]:
        """The kill switch: disabling returns the skill to pure DB behavior."""
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        if enabled:
            await self._require_single_active(name)
        marker.enabled = bool(enabled)
        marker.state = NEEDS_REVIEW if enabled else DISABLED
        marker.detail = ""
        await self._save_marker(marker)
        await self._history(name, "workspace.enabled" if enabled else "workspace.disabled", {
            "actor": actor,
        })
        if enabled:
            await self.reconcile()
        else:
            self.registry._workspace_blocked.discard(name)
        return (await self._load_marker(name) or marker).to_dict()

    async def status(self, name: str) -> dict[str, Any] | None:
        marker = await self._load_marker(name)
        return marker.to_dict() if marker is not None else None

    async def markers(self) -> list[dict[str, Any]]:
        return [marker.to_dict() for marker in await self._markers()]

    async def write_asset(
        self, name: str, file_path: str, content: str, *, actor: str = "operator",
    ) -> dict[str, Any]:
        """Journaled, atomic write of one workspace file."""
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        relative, target = self._asset_path(name, file_path)
        if not isinstance(content, str):
            raise ValueError("file content must be a string")
        clean, errors, warnings = scan_text(content, field=relative)
        if errors:
            raise ValueError("; ".join(errors))
        encoded = clean.encode("utf-8")
        if len(encoded) > MAX_FILE_BYTES:
            raise ValueError(
                f"file content is {len(encoded):,} bytes (limit: {MAX_FILE_BYTES:,})"
            )
        if relative == SKILL_FILE:
            front, parse_error, _ = parse_skill_md(clean)
            if parse_error:
                raise ValueError(parse_error)
            if str((front or {}).get("name") or "").strip() != name:
                raise ValueError(f"SKILL.md name must match the workspace folder {name!r}")
        with skill_lock(self.root, name):
            marker = await self._load_marker(name) or marker
            old_bytes = target.read_bytes() if target.is_file() else None
            if old_bytes == encoded:
                return {"status": "unchanged", "path": relative, "sha256": sha256_text(clean)}
            journal = {
                "kind": "write",
                "name": name,
                "path": relative,
                "old_sha": sha256_bytes(old_bytes) if old_bytes is not None else None,
                "new_sha": sha256_bytes(encoded),
                "actor": actor,
                "started_at": utcnow(),
            }
            await self._save_journal(name, journal)
            _atomic_write(target, encoded)
            marker.state = NEEDS_REVIEW
            marker.detail = f"unreviewed write: {relative}"
            await self._save_marker(marker)
            await self._clear_journal(name)
        await self.reconcile()
        return {
            "status": "written", "path": relative, "sha256": sha256_text(clean),
            "bytes": len(encoded), "warnings": warnings,
        }

    async def remove_asset(
        self, name: str, file_path: str, *, actor: str = "operator",
    ) -> dict[str, Any]:
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        relative, target = self._asset_path(name, file_path)
        if relative == SKILL_FILE:
            raise ValueError("SKILL.md cannot be removed; disable the marker or delete the folder")
        with skill_lock(self.root, name):
            if not target.is_file():
                return {"status": "absent", "path": relative}
            old_bytes = target.read_bytes()
            await self._save_journal(name, {
                "kind": "write", "name": name, "path": relative,
                "old_sha": sha256_bytes(old_bytes), "new_sha": None,
                "actor": actor, "started_at": utcnow(),
            })
            target.unlink()
            marker.state = NEEDS_REVIEW
            marker.detail = f"unreviewed removal: {relative}"
            await self._save_marker(marker)
            await self._clear_journal(name)
        await self.reconcile()
        return {"status": "removed", "path": relative}

    def _asset_path(self, name: str, file_path: str) -> tuple[str, Path]:
        folder = self._folder(name)
        raw = str(file_path or "").strip().replace("\\", "/")
        if raw == SKILL_FILE:
            relative = SKILL_FILE
        else:
            normalized, error = validate_relative_path(raw)
            if error:
                raise ValueError(error)
            relative = str(normalized)
        target = _safe_target(folder, relative)
        return relative, target

    async def export(self, name: str, destination: str | Path) -> dict[str, Any]:
        """Write the indexed DB package into a fresh folder."""
        await self.registry._ensure_seeded()
        record = self.registry._skills.get(name)
        if record is None:
            raise KeyError(f"unknown DB skill: {name}")
        destination = Path(destination)
        if destination.exists():
            raise ValueError(f"destination already exists: {destination}")
        destination.mkdir(parents=True)
        _atomic_write(destination / SKILL_FILE, _render_skill_md(record).encode("utf-8"))
        written = [SKILL_FILE]
        for item in await self.registry.files(name):
            relative = str(item["path"])
            normalized, error = validate_relative_path(relative)
            if error:
                raise ValueError(f"refusing to export {relative!r}: {error}")
            content = await self.registry.read_file(name, normalized)
            if content is None:
                continue
            _atomic_write(destination / normalized, content.encode("utf-8"))
            written.append(normalized)
        return {"skill": name, "destination": str(destination), "files": sorted(written)}

    # -- reconcile ----------------------------------------------------------

    async def reconcile(self) -> dict[str, Any]:
        """Rebuild or verify every enabled marker; never adopts an unmarked folder."""
        await self.registry._ensure_seeded()
        entries: list[dict[str, Any]] = []
        marked: set[str] = set()
        for marker in await self._markers():
            marked.add(marker.name)
            entries.append(await self._reconcile_one(marker.name))
        for name in self.folders():
            if name in marked:
                continue
            entries.append({
                "name": name,
                "state": NEEDS_REVIEW,
                "reason": "folder is not adopted; marker absent",
                "generation": 0,
            })
        counts: dict[str, int] = {}
        for entry in entries:
            counts[entry["state"]] = counts.get(entry["state"], 0) + 1
        return {"root": str(self.root), "entries": entries, "counts": counts}

    async def _reconcile_one(self, name: str) -> dict[str, Any]:
        try:
            self._folder(name)
        except ValueError as exc:
            return {
                "name": name, "state": NEEDS_REVIEW, "generation": 0,
                "reason": f"ignored invalid marker name: {exc}",
            }
        with skill_lock(self.root, name):
            marker = await self._load_marker(name)
            if marker is None:
                return {
                    "name": name, "state": NEEDS_REVIEW,
                    "reason": "marker disappeared", "generation": 0,
                }
            if not marker.enabled:
                marker.state = DISABLED
                marker.detail = ""
                await self._save_marker(marker)
                self.registry._workspace_blocked.discard(name)
                return self._entry(marker, "marker disabled; DB-only behavior")

            folder = self.root / name
            if not folder.is_dir() or folder.is_symlink():
                marker.state = DETACHED
                marker.detail = (
                    "workspace folder is missing or is a symlink; "
                    "last-known-good DB content retained"
                )
                await self._save_marker(marker)
                self.registry._workspace_blocked.discard(name)
                return self._entry(marker, marker.detail)

            inventory = inventory_package(folder)
            package, problems = build_package(folder, inventory)
            if package is None:
                await self._needs_review(marker, "; ".join(problems))
                return self._entry(marker, marker.detail)

            db_hashes = await self._db_hashes(name)
            if db_hashes == "foreign":
                return await self._mark_conflict(
                    marker, package, None,
                    ["the DB skill with this name was not created by the workspace"],
                )

            journal = await self._load_journal(name)
            if journal is not None:
                outcome = await self._replay_journal(marker, package, db_hashes, journal)
                if outcome == "conflict":
                    return await self._mark_conflict(
                        marker, package, db_hashes,
                        ["an interrupted journal does not match disk or DB"],
                    )
                if outcome == "retry-index":
                    await self._index(marker, package)
                    return self._entry(marker, "index retried after an interrupted journal")
                db_hashes = await self._db_hashes(name)

            return await self._decide(marker, package, db_hashes)

    def _entry(self, marker: Marker, reason: str = "") -> dict[str, Any]:
        return {
            "name": marker.name,
            "state": marker.state,
            "generation": marker.generation,
            "indexed": marker.indexed,
            "reviewed": marker.reviewed,
            "reason": reason or marker.detail,
            "blocked": marker.name in self.registry._workspace_blocked,
        }

    async def _needs_review(self, marker: Marker, detail: str) -> None:
        """Record a review requirement without hiding an unresolved conflict."""
        if marker.name in self.registry._workspace_blocked:
            marker.state = CONFLICT
            marker.detail = _safe_detail("unresolved conflict remains; " + detail)
        else:
            marker.state = NEEDS_REVIEW
            marker.detail = _safe_detail(detail)
        await self._save_marker(marker)

    async def _decide(
        self, marker: Marker, package: Package, db_hashes: dict[str, str] | None | str,
    ) -> dict[str, Any]:
        if db_hashes == "foreign":  # defensive; handled by the caller
            return await self._mark_conflict(marker, package, None, ["foreign DB row"])

        if db_hashes is None:
            if marker.reviewed is not None and marker.reviewed == package.fingerprint:
                await self._index(marker, package)
                return self._entry(
                    marker, "DB row was missing; rebuilt from the reviewed workspace"
                )
            await self._needs_review(
                marker, "no DB index yet; review the folder before it is indexed"
            )
            return self._entry(marker, marker.detail)

        disk_changed = package.hashes != marker.base
        db_changed = db_hashes != marker.db_base

        if not disk_changed and not db_changed:
            if marker.reviewed == package.fingerprint:
                marker.state = ACTIVE
                marker.detail = ""
            else:
                marker.state = NEEDS_REVIEW
                marker.detail = "current content has not been reviewed"
            await self._save_marker(marker)
            self.registry._workspace_blocked.discard(marker.name)
            return self._entry(marker, "clean" if marker.state == ACTIVE else marker.detail)

        if disk_changed and not db_changed:
            if marker.reviewed == package.fingerprint:
                await self._index(marker, package)
                return self._entry(marker, "reviewed disk change indexed")
            await self._needs_review(
                marker, "disk changed; review is required before indexing"
            )
            return self._entry(marker, marker.detail)

        if not disk_changed and db_changed:
            return await self._mark_conflict(
                marker, package, db_hashes, ["DB content changed underneath the workspace"],
            )

        if package.hashes == db_hashes:
            # Both sides made the same edit: converged, no write needed.
            marker.base = dict(package.hashes)
            marker.db_base = dict(db_hashes)
            if marker.reviewed == package.fingerprint:
                marker.state = ACTIVE
                marker.detail = ""
            else:
                marker.state = NEEDS_REVIEW
                marker.detail = "disk and DB converged but the content is not reviewed"
            await self._save_marker(marker)
            self.registry._workspace_blocked.discard(marker.name)
            return self._entry(marker, "converged")

        conflicting = sorted(
            path for path in set(package.hashes) | set(db_hashes) | set(marker.base)
            if package.hashes.get(path) != db_hashes.get(path)
            or package.hashes.get(path) != marker.base.get(path)
        )
        return await self._mark_conflict(marker, package, db_hashes, conflicting)

    async def _mark_conflict(
        self,
        marker: Marker,
        package: Package | None,
        db_hashes: dict[str, str] | None | str,
        paths: list[str],
    ) -> dict[str, Any]:
        marker.state = CONFLICT
        marker.detail = "conflicting edits: " + _safe_detail(
            ", ".join(str(p) for p in paths[:12])
        )
        await self._save_marker(marker)
        self.registry._workspace_blocked.add(marker.name)
        stored = await self._conflict_snapshot(marker, package, db_hashes)
        if not stored:
            marker.detail += " (conflict snapshot not stored: size bound)"
            await self._save_marker(marker)
        await self._history(marker.name, "workspace.conflict", {
            "paths": [str(path) for path in paths[:50]],
            "disk": package.hashes if package is not None else None,
            "db": db_hashes if isinstance(db_hashes, dict) else None,
            "snapshot_stored": stored,
        })
        return self._entry(marker, marker.detail)

    async def _conflict_snapshot(
        self, marker: Marker, package: Package | None,
        db_hashes: dict[str, str] | None | str,
    ) -> bool:
        record = self.registry._skills.get(marker.name)
        if record is None:
            return False
        try:
            files = []
            for item in await self.registry.files(marker.name):
                content = await self.registry.read_file(marker.name, str(item["path"]))
                if content is not None:
                    files.append({"path": item["path"], "content": content})
            saved = await skill_snapshots.save(marker.name, {
                "kind": "skill",
                "action": "before.conflict",
                "manifest": record.model_dump(include=set(SkillManifest.model_fields)),
                "files": files,
                "workspace_marker": marker.to_dict(),
                "disk_hashes": package.hashes if package is not None else {},
                "db_hashes": db_hashes if isinstance(db_hashes, dict) else {},
            })
            return saved is not None
        except Exception:  # noqa: BLE001 - a snapshot must not mask the conflict
            return False

    # -- indexing -----------------------------------------------------------

    async def _index(self, marker: Marker, package: Package) -> None:
        name = marker.name
        generation = marker.generation + 1
        existing_record = self.registry._skills.get(name)
        if existing_record is not None:
            origin = existing_record.origin if isinstance(existing_record.origin, dict) else {}
            if origin.get("workspace") != name:
                raise ValueError(
                    f"refusing to index over a DB-only skill named {name!r}"
                )
        manifest = package.manifest.model_copy(deep=True)
        manifest.origin = {
            "workspace": name,
            "source_path": str(self._folder(name)),
            "content_hash": package.fingerprint,
            # Same algorithm as import-dir, so re-importing the folder is
            # recognized as a duplicate instead of installing a second copy.
            "import_content_hash": package.raw_content_hash,
            "workspace_generation": generation,
        }
        manifest.provenance = {
            "source_path": str(self._folder(name)),
            "content_hash": package.fingerprint,
            "raw_content_hash": package.raw_content_hash,
            "ecosystem": "skill-workspace",
            "version_source": manifest.version_source,
        }
        old_db = await self._db_hashes(name)
        await self._save_journal(name, {
            "kind": "index",
            "name": name,
            "generation": generation,
            "old_db_base": marker.db_base,
            "new_disk": package.hashes,
            "new_db": package.hashes,
            "indexed": package.fingerprint,
            "started_at": utcnow(),
        })
        async with db.transaction():
            existing = self.registry._skills.get(name)
            await self.registry.register(manifest, replace=existing is not None)
            current = {str(item["path"]) for item in await self.registry.files(name)}
            for stale in sorted(current - set(package.stored)):
                await self.registry.remove_file(name, stale)
            for relative, content in sorted(package.stored.items()):
                current_content = await self.registry.read_file(name, relative)
                if current_content != content:
                    await self.registry.write_file(name, relative, content)
            marker.base = dict(package.hashes)
            marker.db_base = dict(await self._db_hashes(name) or {})
            marker.indexed = package.fingerprint
            marker.generation = generation
            marker.state = ACTIVE
            marker.detail = ""
            await self._save_marker(marker)
        await self._clear_journal(name)
        self.registry._workspace_blocked.discard(name)
        await self._history(name, "workspace.indexed", {
            "generation": generation,
            "content_hash": package.fingerprint,
            "files": len(package.hashes),
            "previous_db": old_db if isinstance(old_db, dict) else None,
        })

    async def _replay_journal(
        self, marker: Marker, package: Package,
        db_hashes: dict[str, str] | None | str, journal: dict[str, Any],
    ) -> str:
        kind = str(journal.get("kind") or "")
        if kind == "write":
            path = str(journal.get("path") or "")
            parts = PurePosixPath(path).parts
            if not path or ".." in parts or Path(path).is_absolute():
                return "conflict"
            target = self._folder(marker.name) / path
            if target.is_symlink():
                return "conflict"
            current = sha256_bytes(target.read_bytes()) if target.is_file() else None
            new_sha, old_sha = journal.get("new_sha"), journal.get("old_sha")
            if current == new_sha or (new_sha is None and current is None):
                marker.state = NEEDS_REVIEW
                marker.detail = _safe_detail(f"completed interrupted write: {path}")
                if marker.reviewed == package.fingerprint:
                    marker.state = ACTIVE
                    marker.detail = ""
                await self._save_marker(marker)
                await self._clear_journal(marker.name)
                return "completed"
            if current == old_sha:
                await self._clear_journal(marker.name)
                return "rolled-back"
            return "conflict"
        if kind == "index":
            new_disk = {str(k): str(v) for k, v in (journal.get("new_disk") or {}).items()}
            new_db = {str(k): str(v) for k, v in (journal.get("new_db") or {}).items()}
            if package.hashes == new_disk and db_hashes == new_db:
                marker.base = new_disk
                marker.db_base = new_db
                marker.indexed = journal.get("indexed")
                marker.generation = int(journal.get("generation") or marker.generation)
                marker.state = ACTIVE
                marker.detail = ""
                await self._save_marker(marker)
                await self._clear_journal(marker.name)
                return "completed"
            if package.hashes == new_disk and db_hashes == {
                str(k): str(v) for k, v in (journal.get("old_db_base") or {}).items()
            }:
                return "retry-index"
            return "conflict"
        return "conflict"

    # -- conflict resolution / rollback ------------------------------------

    async def resolve(self, name: str, choice: str, *, actor: str = "operator") -> dict[str, Any]:
        """Resolve a conflict: ``keep-disk``, ``keep-db`` or ``rollback``."""
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        if choice not in {"keep-disk", "keep-db", "rollback"}:
            raise ValueError("choice must be keep-disk, keep-db or rollback")
        if choice == "keep-disk":
            package = await self._validated(name)
            marker.reviewed = package.fingerprint
            marker.reviewed_by = actor
            marker.reviewed_at = utcnow()
            await self._index(marker, package)
        elif choice == "keep-db":
            db_hashes = await self._db_hashes(name)
            if not isinstance(db_hashes, dict):
                raise ValueError("there is no workspace-owned DB content to keep")
            record = self.registry._skills[name]
            await self._write_db_to_disk(record)
            marker.base = dict(db_hashes)
            marker.db_base = dict(db_hashes)
            marker.reviewed = fingerprint(db_hashes)
            marker.indexed = marker.reviewed
            marker.reviewed_by = actor
            marker.reviewed_at = utcnow()
            marker.generation += 1
            marker.state = ACTIVE
            marker.detail = ""
            await self._save_marker(marker)
            self.registry._workspace_blocked.discard(name)
        else:
            snapshots = await skill_snapshots.list_for(name)
            whole = [item for item in snapshots if str(item.get("kind")) == "skill"]
            if not whole:
                raise ValueError(f"no rollback snapshot exists for {name}")
            return await self.rollback(name, str(whole[0]["id"]))
        await self._history(name, "workspace.resolved", {"choice": choice, "actor": actor})
        return (await self._load_marker(name) or marker).to_dict()

    async def _write_db_to_disk(self, record: Any) -> None:
        name = record.name
        folder = self._folder(name)
        if folder.is_symlink():
            raise ValueError(f"refusing to write through a symlinked skill folder: {folder}")
        folder.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            _safe_target(folder, SKILL_FILE),
            _render_skill_md(record).encode("utf-8"),
        )
        target = {str(item["path"]) for item in await self.registry.files(name)}
        for relative in target:
            normalized, error = validate_relative_path(relative)
            if error:
                raise ValueError(f"refusing to write {relative!r}: {error}")
            content = await self.registry.read_file(name, normalized)
            if content is not None:
                _atomic_write(
                    _safe_target(folder, normalized), content.encode("utf-8")
                )
        # Remove managed files the DB side no longer has; leave ignored files.
        for dirpath, _dirnames, filenames in os.walk(folder, followlinks=False):
            for filename in filenames:
                path = Path(dirpath) / filename
                relative = path.relative_to(folder).as_posix()
                if relative.startswith(TEMP_PREFIX) or relative == SKILL_FILE:
                    continue
                if relative not in target and (
                    len(PurePosixPath(relative).parts) >= 2
                    and PurePosixPath(relative).parts[0].lower() in ALLOWED_SUBDIRS
                ):
                    path.unlink()

    async def rollback(self, name: str, snapshot_id: str) -> dict[str, Any]:
        """Restore one bounded snapshot to the DB and to disk."""
        await self.registry._ensure_seeded()
        marker = await self._load_marker(name)
        if marker is None:
            raise KeyError(f"skill is not adopted in the workspace: {name}")
        snapshot = await skill_snapshots.load(snapshot_id)
        if snapshot is None:
            raise KeyError(f"unknown snapshot: {snapshot_id}")
        if str(snapshot.get("skill_name") or "") != name:
            raise ValueError("snapshot does not belong to this workspace skill")
        if str(snapshot.get("kind") or "") != "skill":
            raise ValueError("a workspace generation rollback needs a whole-skill snapshot")
        await self.registry.rollback(snapshot_id)
        record = self.registry._skills.get(name)
        if record is None:
            raise ValueError("rollback did not restore the DB skill")
        await self._write_db_to_disk(record)
        db_hashes = await self._db_hashes(name)
        if isinstance(db_hashes, dict):
            marker.base = dict(db_hashes)
            marker.db_base = dict(db_hashes)
            marker.reviewed = fingerprint(db_hashes)
            marker.indexed = marker.reviewed
            marker.generation += 1
        marker.state = ACTIVE
        marker.detail = ""
        await self._save_marker(marker)
        self.registry._workspace_blocked.discard(name)
        await self._history(name, "workspace.rolled_back", {"snapshot_id": snapshot_id})
        return {"skill": name, "snapshot_id": snapshot_id, "state": marker.state}


def _bounded(value: str, limit: int = 400) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _safe_detail(value: str, limit: int = 400) -> str:
    """Bound an error string and withhold it if it looks like it carries a secret."""
    text = _bounded(value, limit)
    _, errors, _ = scan_text(text)
    if errors:
        return "details withheld: credential-shaped value in the source"
    return text


__all__ = [
    "ACTIVE",
    "CONFLICT",
    "DB_ONLY_FIELDS",
    "DETACHED",
    "DISABLED",
    "FILE_AUTHORITY_FIELDS",
    "Inventory",
    "JOURNAL_PREFIX",
    "MARKER_PREFIX",
    "Marker",
    "NEEDS_REVIEW",
    "Package",
    "WorkspaceIndex",
    "build_package",
    "fingerprint",
    "inventory_package",
    "journal_key",
    "manifest_fingerprint",
    "marker_key",
    "sha256_bytes",
    "sha256_text",
    "skill_lock",
]
