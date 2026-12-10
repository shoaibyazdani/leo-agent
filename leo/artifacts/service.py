"""Artifact Library service: first-class records over generated files.

An artifact is an index row (see :mod:`leo.artifacts.store`) pointing at a real
file. This service owns every policy decision around that row:

* **Confinement** - a path is accepted only through the same allowed-root
  helper the file tools use (:func:`leo.tools.builtins._safe_path`), at
  registration *and* again when content is served. A tampered row cannot turn
  the content route into an arbitrary-file read.
* **Bounds** - one file-size cap, a whole-library byte/row cap and per-class
  retention (``leo.config.ArtifactsConfig``); the library prunes itself rather
  than growing forever.
* **Approval-bound sharing** - a share is allowed only under a live
  ``approval_grants`` row or a one-shot approved approval bound to the exact
  artifact. Otherwise it asks the existing permission authority for approval
  and reports the pending id; it never shares silently.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import sqlite3
import stat
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import db
from ..config import ArtifactsConfig, Settings
from ..contracts import RiskLevel, new_id
from .store import ArtifactStore

# Kinds of sharing work are their own authority; this never covers another
# action's approval or grant.
SHARE_ACTION = "artifact:share"

_HASH_CHUNK = 1024 * 1024
_MAX_MIME_CHARS = 200
_MAX_FILENAME_CHARS = 255
_MAX_FIELD_CHARS = 256
_MAX_METADATA_CHARS = 8_000
_MIME_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_TEXT_APPLICATION_MIME = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/x-yaml",
        "application/yaml",
    }
)


class ArtifactError(Exception):
    """Base class for artifact failures the API/tools can map explicitly."""


class ArtifactNotFound(ArtifactError):
    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = str(artifact_id)
        super().__init__(f"unknown artifact: {self.artifact_id}")


class ArtifactTooLarge(ArtifactError):
    """The file exceeds the configured per-artifact size cap."""


class ArtifactShareError(ArtifactError):
    """A share could not be authorized (denied, or no approval authority)."""


class ArtifactPathError(ArtifactError, PermissionError):
    """The path did not resolve inside an allowed root."""


def _optional_text(value: Any, *, cap: int = _MAX_FIELD_CHARS) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\x00", "").strip()
    return text[:cap] or None


def _clean_filename(value: Any) -> str:
    """One path component, control-free, bounded: safe for Content-Disposition."""
    text = str(value or "artifact").replace("\x00", "")
    text = text.split("/")[-1].split("\\")[-1]
    text = re.sub(r"[\x00-\x1f\x7f]+", "_", text).strip(" .")
    return text[:_MAX_FILENAME_CHARS] or "artifact"


def _clean_mime(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.split(";")[0].strip().lower()
    if not token or len(token) > _MAX_MIME_CHARS:
        return None
    return token if _MIME_RE.fullmatch(token) else None


def _preview_kind(mime: str) -> str | None:
    if mime.startswith("image/"):
        return "image"
    if mime == "application/pdf":
        return "pdf"
    if mime == "text/html":
        return "html"
    if mime.startswith("text/") or mime in _TEXT_APPLICATION_MIME:
        return "text"
    return None


def _metadata_json(value: Any, derived: Mapping[str, Any]) -> str:
    merged: dict[str, Any] = dict(derived)
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and key not in merged:
                merged[key] = item
    try:
        text = json.dumps(merged, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = json.dumps(dict(derived), ensure_ascii=False, default=str)
    if len(text) > _MAX_METADATA_CHARS:
        text = json.dumps(
            {"truncated": True, "keys": sorted(merged)[:50]}, ensure_ascii=False
        )
    return text


def _metadata(value: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


class ArtifactService:
    """Register, list, serve, delete and share generated outputs."""

    def __init__(
        self,
        settings: Settings,
        *,
        permissions: Any = None,
        store: ArtifactStore | None = None,
        allowed_roots: Sequence[Path] | None = None,
    ) -> None:
        self.settings = settings
        self.permissions = permissions
        self.store = store or ArtifactStore()
        self.extra_roots = [Path(item) for item in (allowed_roots or [])]

    # -- configuration -----------------------------------------------------
    @property
    def _cfg(self) -> ArtifactsConfig:
        return getattr(self.settings, "artifacts", None) or ArtifactsConfig()

    @property
    def managed_root(self) -> Path:
        """The one directory whose files the library may delete itself.

        Everywhere else an artifact row is only an index: deleting the record
        must never delete the operator's (or agent's) workspace file.
        """
        return (
            self.settings.resolve(self.settings.paths.workspaces) / "artifacts"
        ).resolve()

    def _retention_enabled(self) -> bool:
        # Reuse the existing durable-state switch rather than inventing one.
        storage = getattr(self.settings, "storage", None)
        return getattr(storage, "retention_enabled", True) is not False

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def _now_iso(self) -> str:
        return self._now().isoformat()

    # -- confinement -------------------------------------------------------
    def _confine(self, value: Any, *, base_dir: Any = None) -> Path:
        """Resolve ``value`` with the file tools' own allowed-root check.

        Deliberately the shared helper, not a reimplementation: a relative
        path is anchored at the trusted workdir when one is supplied and the
        result must still be inside ``settings.root``, the configured
        workspaces, ``security.allowed_roots`` or an explicitly injected root.
        """
        from ..tools.builtins import _safe_path

        if not isinstance(value, (str, Path)):
            raise ValueError("path must be a string")
        text = str(value)
        if not text.strip():
            raise ValueError("path must be non-empty")
        if "\x00" in text:
            raise ArtifactPathError("path contains NUL byte")
        ctx: dict[str, Any] = {
            "settings": self.settings,
            "allowed_roots": self.extra_roots,
        }
        if base_dir:
            ctx["workdir"] = str(base_dir)
        try:
            return _safe_path(text, ctx)
        except PermissionError as exc:
            raise ArtifactPathError(str(exc)) from exc

    def _managed_file(self, value: Any) -> Path | None:
        """The regular file to unlink, or None when the library does not own it."""
        if not isinstance(value, (str, Path)) or not str(value).strip():
            return None
        text = str(value)
        if "\x00" in text:
            return None
        try:
            candidate = Path(text)
            if stat.S_ISLNK(candidate.lstat().st_mode):
                return None
            resolved = candidate.resolve(strict=True)
            info = resolved.stat()
        except (OSError, RuntimeError, ValueError):
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        try:
            resolved.relative_to(self.managed_root)
        except ValueError:
            return None
        return resolved

    def resolve_content(self, record: Mapping[str, Any]) -> Path | None:
        """Re-validate a stored row at serve time and return a safe path.

        Registration checks are not enough: the file may have been swapped for
        a symlink, turned into a FIFO, grown, or the row may be tampered with.
        Every such case returns ``None`` so the caller answers 404.
        """
        raw = record.get("path")
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            return None
        text = str(raw)
        if "\x00" in text:
            return None
        try:
            if stat.S_ISLNK(Path(text).lstat().st_mode):
                return None
            confined = self._confine(text)
            info = confined.stat()
        except (ArtifactPathError, OSError, RuntimeError, ValueError):
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        expected = record.get("size")
        if (
            isinstance(expected, int)
            and not isinstance(expected, bool)
            and expected >= 0
            and info.st_size != expected
        ):
            return None
        return confined

    @staticmethod
    def safe_mime(record: Mapping[str, Any]) -> str:
        """The stored MIME if it is a valid header token, else the safe default."""
        return _clean_mime(record.get("mime")) or "application/octet-stream"

    # -- projection --------------------------------------------------------
    def public(
        self,
        record: Mapping[str, Any],
        *,
        include_path: bool = False,
        verify: bool = False,
    ) -> dict[str, Any]:
        """One stable JSON shape; the host path stays server-side by default."""
        out: dict[str, Any] = {
            "id": record.get("id"),
            "created_at": record.get("created_at"),
            "conversation_id": record.get("conversation_id"),
            "task_id": record.get("task_id"),
            "tool_name": record.get("tool_name"),
            "filename": record.get("filename"),
            "mime": record.get("mime"),
            "size": int(record.get("size") or 0),
            "sha256": record.get("sha256"),
            "preview_kind": record.get("preview_kind"),
            "retention": record.get("retention") or "default",
            "shared_at": record.get("shared_at"),
            "metadata": _metadata(record.get("metadata")),
        }
        if include_path:
            out["path"] = record.get("path")
        if verify:
            out["available"] = self.resolve_content(record) is not None
        return out

    # -- registration ------------------------------------------------------
    async def register(
        self,
        path: Any,
        *,
        conversation_id: Any = None,
        task_id: Any = None,
        tool_name: Any = None,
        filename: Any = None,
        mime: Any = None,
        retention: Any = None,
        preview_kind: Any = None,
        metadata: Any = None,
        base_dir: Any = None,
    ) -> dict[str, Any]:
        """Index an existing workspace file, deduplicating identical bytes.

        The path is resolved through the shared allowed-root check, the size
        cap is enforced before hashing, and identical ``(path, sha256)`` rows
        are returned as-is instead of duplicated.
        """
        cfg = self._cfg
        if not cfg.enabled:
            raise ArtifactError("artifact library is disabled")
        source = self._confine(path, base_dir=base_dir)
        try:
            info = source.stat()
        except OSError as exc:
            raise ArtifactError(f"cannot stat artifact: {source}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise ArtifactError(f"artifact path is not a regular file: {source}")
        max_bytes = int(cfg.max_bytes)
        if info.st_size > max_bytes:
            raise ArtifactTooLarge(
                f"artifact is {info.st_size} bytes, above the {max_bytes} byte limit"
            )

        digest = self._sha256(source)
        existing = await self.store.find_by_path_digest(str(source), digest)
        if existing is not None:
            return {**self.public(existing, include_path=True), "deduplicated": True}

        await self._prune(incoming_size=int(info.st_size))
        name = _clean_filename(filename or source.name)
        mime_value, mime_source = self._resolve_mime(mime, name)
        kind = preview_kind if preview_kind is not None else _preview_kind(mime_value)
        if kind is not None:
            kind = str(kind).replace("\x00", "").strip().lower()[:32] or None
        record = {
            "id": new_id("art"),
            "created_at": self._now_iso(),
            "conversation_id": _optional_text(conversation_id),
            "task_id": _optional_text(task_id),
            "tool_name": _optional_text(tool_name),
            "filename": name,
            "mime": mime_value,
            "path": str(source),
            "size": int(info.st_size),
            "sha256": digest,
            "preview_kind": kind,
            "retention": self._retention_class(retention),
            "shared_at": None,
            "metadata": _metadata_json(
                metadata, {"mime_source": mime_source, "origin": "artifact_save"}
            ),
        }
        try:
            await self.store.insert(record)
        except sqlite3.IntegrityError:
            # A concurrent registration won the (path, digest) unique index:
            # return its row instead of failing or duplicating.
            existing = await self.store.find_by_path_digest(str(source), digest)
            if existing is None:
                raise
            return {**self.public(existing, include_path=True), "deduplicated": True}
        return {**self.public(record, include_path=True), "deduplicated": False}

    def _resolve_mime(self, declared: Any, filename: str) -> tuple[str, str]:
        cleaned = _clean_mime(declared)
        if declared is not None and str(declared).strip() and cleaned is None:
            raise ValueError("mime must be a valid type/subtype token")
        if cleaned is not None:
            return cleaned, "declared"
        guessed, _encoding = mimetypes.guess_type(filename)
        guessed_token = _clean_mime(guessed)
        if guessed_token is not None:
            return guessed_token, "guessed"
        return "application/octet-stream", "fallback"

    def _retention_class(self, value: Any) -> str:
        cfg = self._cfg
        name = (
            str(value or cfg.default_retention or "default").replace("\x00", "").strip()
            or "default"
        )
        known = set(cfg.retention_days or {}) | {"default"}
        if name not in known:
            raise ValueError(f"unknown retention class: {name}")
        return name

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_HASH_CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # -- reads -------------------------------------------------------------
    async def record(self, artifact_id: str) -> dict[str, Any] | None:
        """The raw row (internal callers re-confine its path before use)."""
        return await self.store.get(str(artifact_id))

    async def get(self, artifact_id: str) -> dict[str, Any] | None:
        record = await self.store.get(str(artifact_id))
        if record is None:
            return None
        return self.public(record, verify=True)

    async def list(
        self,
        *,
        conversation_id: str | None = None,
        task_id: str | None = None,
        retention: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        records = await self.store.list(
            conversation_id=conversation_id,
            task_id=task_id,
            retention=retention,
            limit=limit,
            offset=offset,
        )
        return [self.public(record) for record in records]

    # -- delete / retention ------------------------------------------------
    async def _delete_record(self, record: Mapping[str, Any]) -> tuple[bool, bool]:
        """Delete one row; unlink the file only when the library manages it.

        The file goes only after the row and only when no other row still
        indexes the same path: a later registration of changed content at the
        same path must not lose its file to the older row's expiry.
        """
        path = str(record.get("path") or "")
        deleted = await self.store.delete(str(record.get("id") or ""))
        file_removed = False
        if not deleted:
            return deleted, file_removed
        managed = self._managed_file(path)
        if managed is None:
            return deleted, file_removed
        remaining = await db.fetchone(
            "SELECT COUNT(*) AS n FROM artifacts WHERE path=?", (path,)
        )
        if remaining is not None and int(remaining["n"]) > 0:
            return deleted, file_removed
        try:
            managed.unlink()
            file_removed = True
        except FileNotFoundError:
            pass
        except OSError:
            # The row still goes: a file we cannot remove is reported, not
            # silently retried forever, and it is inside our own managed dir.
            file_removed = False
        return deleted, file_removed

    async def delete(self, artifact_id: str) -> dict[str, Any] | None:
        """Delete a record. Workspace files outside the managed dir are kept."""
        record = await self.store.get(str(artifact_id))
        if record is None:
            return None
        deleted, file_removed = await self._delete_record(record)
        return {
            "id": str(artifact_id),
            "deleted": bool(deleted),
            "file_removed": bool(file_removed),
        }

    async def purge_expired(self) -> dict[str, int]:
        """Delete rows past their retention window (and managed files)."""
        removed = {"rows": 0, "files": 0}
        now = self._now()
        for retention, days in (self._cfg.retention_days or {}).items():
            try:
                window = int(days)
            except (TypeError, ValueError):
                continue
            if window <= 0:
                continue  # pinned: kept until an operator deletes it
            cutoff = (now - timedelta(days=window)).isoformat()
            for record in await self.store.expired(str(retention), cutoff):
                deleted, file_removed = await self._delete_record(record)
                removed["rows"] += int(bool(deleted))
                removed["files"] += int(bool(file_removed))
        return removed

    async def _prune(self, *, incoming_size: int = 0) -> None:
        """Keep the library bounded before a new row is inserted.

        ``storage.retention_enabled`` gates the time-based expiry (the existing
        switch), but the byte/row caps always apply: switching retention off
        must not turn the library into unbounded storage.
        """
        if self._retention_enabled():
            await self.purge_expired()
        cfg = self._cfg
        stats = await self.store.stats()
        guard = 0
        while (
            stats["rows"] + 1 > int(cfg.max_rows)
            or stats["bytes"] + int(incoming_size) > int(cfg.max_total_bytes)
        ):
            oldest = await self.store.oldest(1)
            if not oldest or guard >= 10_000:
                break
            await self._delete_record(oldest[0])
            stats = await self.store.stats()
            guard += 1

    # -- approval-bound sharing -------------------------------------------
    def _pending(self, approval_id: str, artifact_id: str) -> dict[str, Any]:
        return {
            "shared": False,
            "status": "pending_approval",
            "approval_id": str(approval_id),
            "artifact_id": str(artifact_id),
        }

    def _not_expired(self, row: Any) -> bool:
        """Same deadline rule as ``PermissionManager._approval_is_valid``.

        The stored ``expires_at`` is deliberately not consulted: the permission
        layer judges an approval by its creation time against
        ``approval_timeout_seconds``, and sharing must not accept what the
        permission layer would reject (or reject what it would accept).
        """
        try:
            created = datetime.fromisoformat(str(row["created_at"]))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return False
        timeout = float(
            getattr(getattr(self.settings, "security", None), "approval_timeout_seconds", 900)
            or 900
        )
        return self._now() - created <= timedelta(seconds=timeout)

    async def _live_share_grant(self, artifact_id: str) -> str | None:
        """A live ``approval_grants`` row scoped to this artifact (or ``*``)."""
        row = await db.fetchone(
            "SELECT id FROM approval_grants WHERE action=? AND revoked_at IS NULL "
            "AND expires_at > ? AND (resource=? OR resource='*') "
            "ORDER BY created_at DESC LIMIT 1",
            (SHARE_ACTION, self._now_iso(), str(artifact_id)),
        )
        return str(row["id"]) if row is not None else None

    async def _latest_pending(self, artifact_id: str, actor: str) -> str | None:
        rows = await db.fetchall(
            "SELECT id,created_at,expires_at FROM approvals WHERE action=? AND "
            "resource=? AND actor=? AND status='pending' "
            "ORDER BY created_at DESC LIMIT 5",
            (SHARE_ACTION, str(artifact_id), str(actor)),
        )
        for row in rows:
            if self._not_expired(row):
                return str(row["id"])
        return None

    async def _latest_approved(self, artifact_id: str, actor: str) -> str | None:
        rows = await db.fetchall(
            "SELECT id,created_at,expires_at FROM approvals WHERE action=? AND "
            "resource=? AND actor=? AND status='approved' AND risk='high' "
            "ORDER BY created_at DESC LIMIT 5",
            (SHARE_ACTION, str(artifact_id), str(actor)),
        )
        for row in rows:
            if self._not_expired(row):
                return str(row["id"])
        return None

    async def share(self, artifact_id: str, *, actor: str = "api:local") -> dict[str, Any]:
        """Share one artifact, or report the approval that is still pending.

        Authority is either a live grant row or one approved, unexpired
        approval bound to this exact artifact; the approval is consumed in the
        same transaction that stamps ``shared_at``. With neither, the ordinary
        permission authority is asked, which creates a pending approval - this
        method never shares on its own.
        """
        actor_name = _optional_text(actor) or "api:local"
        record = await self.store.get(str(artifact_id))
        if record is None:
            raise ArtifactNotFound(artifact_id)
        if record.get("shared_at"):
            return {
                "shared": True,
                "already_shared": True,
                "artifact": self.public(record, verify=True),
            }

        grant_id = await self._live_share_grant(str(artifact_id))
        approval_id = None
        if grant_id is None:
            if self.permissions is None:
                raise ArtifactShareError("sharing requires an approval authority")
            pending = await self._latest_pending(str(artifact_id), actor_name)
            if pending is not None:
                return self._pending(pending, artifact_id)
            candidate = await self._latest_approved(str(artifact_id), actor_name)
            decision = await self.permissions.authorize(
                actor_name,
                SHARE_ACTION,
                str(artifact_id),
                RiskLevel.HIGH,
                approval_id=candidate,
                # The digest binds the decision to this exact artifact.
                arguments={"artifact_id": str(artifact_id)},
                artifact_id=str(artifact_id),
                filename=record.get("filename"),
                mime=record.get("mime"),
            )
            if not decision.allowed:
                if decision.approval_id:
                    return self._pending(decision.approval_id, artifact_id)
                raise ArtifactShareError(str(decision.reason or "sharing was denied"))
            if decision.verified_approval and decision.approval_id:
                approval_id = str(decision.approval_id)

        stamped = await self._mark_shared(str(artifact_id), approval_id, grant_id, actor_name)
        stored = await self.store.get(str(artifact_id)) or record
        return {
            "shared": True,
            "already_shared": not stamped,
            "artifact": self.public(stored, verify=True),
        }

    async def _mark_shared(
        self,
        artifact_id: str,
        approval_id: str | None,
        grant_id: str | None,
        actor: str,
    ) -> bool:
        """Stamp ``shared_at`` once, consuming the approval atomically.

        Returns True when this call stamped the row, False when another caller
        already shared it (in which case the approval is left untouched).
        """
        async with db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT shared_at FROM artifacts WHERE id=?", (artifact_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise ArtifactNotFound(artifact_id)
            if row["shared_at"]:
                return False
            if grant_id is not None:
                # The grant was read before this transaction; it may have been
                # revoked since. Re-check it under the same lock as the stamp.
                live = await conn.execute(
                    "SELECT 1 AS live FROM approval_grants WHERE id=? "
                    "AND revoked_at IS NULL AND expires_at > ?",
                    (grant_id, self._now_iso()),
                )
                if await live.fetchone() is None:
                    raise ArtifactShareError(
                        "the approval grant is no longer valid"
                    )
            if approval_id is not None:
                # Same one-shot predicate as PermissionManager.consume_approval,
                # inside this transaction so a failed share rolls it back.
                consumed = await conn.execute(
                    "UPDATE approvals SET status='consumed', resolved_at=? "
                    "WHERE id=? AND status='approved'",
                    (self._now_iso(), approval_id),
                )
                if consumed.rowcount != 1:
                    # A racing caller may have consumed it and shared already;
                    # that is success (idempotent), not a spurious 409.
                    current = await conn.execute(
                        "SELECT shared_at FROM artifacts WHERE id=?", (artifact_id,)
                    )
                    latest = await current.fetchone()
                    if latest is not None and latest["shared_at"]:
                        return False
                    raise ArtifactShareError("the approval was already consumed")
            await conn.execute(
                "UPDATE artifacts SET shared_at=? WHERE id=?",
                (self._now_iso(), artifact_id),
            )
            await conn.execute(
                "INSERT INTO audit_log(ts,actor,action,resource,risk,decision,reason,metadata) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    self._now_iso(),
                    actor,
                    "artifact.share",
                    artifact_id,
                    "high",
                    "allowed",
                    "artifact shared under operator approval",
                    json.dumps(
                        {
                            "artifact_id": artifact_id,
                            "approval_id": approval_id,
                            "grant_id": grant_id,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        return True


__all__ = [
    "ArtifactError",
    "ArtifactNotFound",
    "ArtifactPathError",
    "ArtifactService",
    "ArtifactShareError",
    "ArtifactTooLarge",
    "SHARE_ACTION",
]
