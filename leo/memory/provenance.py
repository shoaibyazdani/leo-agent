"""Authorized provenance for recalled memory, built from existing records.

A recalled fact is only useful if the reader can tell where it came from and
whether it is still current. This module resolves that attribution from data the
memory engine already stores -- no new table, column or contract:

* the :class:`~leo.contracts.MemoryRecord` row (id, source, scope,
  conversation, person, timestamps, version and the ``supersedes`` chain);
* the ``memory_versions`` rows written by :meth:`MemoryStore.update` (the
  correction reference: which version changed, when, and why);
* the ``memory.changed`` events published by :meth:`MemoryStore.emit_change`
  (used to invalidate cached provenance the moment a memory is corrected,
  re-scoped, expired or forgotten).

Authorization mirrors :class:`~leo.memory.search.MemorySearch` exactly, because
provenance must never widen what recall may see:

* a ``conversation``-scope memory is visible only inside its own chat;
* ``person`` is an advisory filter, applied only when the caller passes it;
* user-scope memory is shared across chats by design;
* an expired record and a secret-bearing record are excluded exactly as
  recall excludes them, even when the row is still present (purge pending or
  a pre-blocklist write). They answer without metadata.

Two failure modes are deliberately split:

* ``missing`` -- the row is gone (forgotten, expired and purged, or never
  existed). The answer carries the id and nothing else: no cached source,
  scope, conversation, person, timestamp or correction reference.
* ``unavailable`` -- the row may exist but this caller may not see it. The
  answer carries no metadata and does not confirm existence.

A cache entry is only consulted after the current row has been re-read and
authorized, and it is keyed by ``(version, updated_at)``. A correction or a
forget therefore cannot be served stale even if its event was missed (another
process, a restart, a dropped subscription); the event subscription merely
drops entries early so memory stays bounded. Provenance that resolves a
``supersedes`` target is never cached, because that target can disappear
without changing this record's version.

Retention and backups: ``MemoryStore.delete`` removes the live ``memory_items``
row, its links and its ``memory_versions`` rows in one transaction, so active
recall and this provenance view stop seeing it immediately. It cannot reach
copies already taken. SQLite snapshots kept by the updater (five uncompressed
automatic snapshots by default; see ``docs/STORAGE.md``) and any off-host
backup retain the old content until their own rotation. Treat backup retention
as part of the memory-retention policy: shorten ``storage.snapshot_keep`` or
remove an off-host copy when a forgotten memory must not survive anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..contracts import MemoryRecord, MemoryScope
from ..logging import get_logger
from .secrets import contains_secret, redact_secrets
from .store import MEMORY_CHANGED, MemoryStore, is_expired

_LOG = get_logger("memory.provenance")

STATUS_AVAILABLE = "available"
STATUS_MISSING = "missing"
STATUS_UNAVAILABLE = "unavailable"

REFERENCE_AVAILABLE = "available"
REFERENCE_MISSING = "missing"
REFERENCE_UNAVAILABLE = "unavailable"
REFERENCE_NOT_RECORDED = "not-recorded"

_MAX_SOURCE_CHARS = 160


def _short_chat(value: str | None) -> str:
    text = str(value or "").strip()
    return f"chat {text[:8]}" if text else "chat"


def _clean(value: Any, limit: int = _MAX_SOURCE_CHARS) -> str | None:
    """Bound a free-form attribution string; never carry a secret forward."""
    text = redact_secrets(" ".join(str(value or "").split()))
    return text[:limit] or None


@dataclass(frozen=True)
class CorrectionReference:
    """The version row that recorded a correction. Content is never copied."""

    version: int
    reason: str
    changed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "reason": self.reason,
            "changed_at": self.changed_at,
        }


@dataclass(frozen=True)
class MemoryProvenance:
    """Attribution for one memory id under one caller's authorization.

    Only ``memory_id`` and ``status`` are populated for ``missing`` and
    ``unavailable`` answers; every other field is ``None`` there so a cached or
    deleted record's metadata can never leak through a provenance read.
    """

    memory_id: str
    status: str
    source: str | None = None
    scope: str | None = None
    conversation_id: str | None = None
    person: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    version: int | None = None
    correction: CorrectionReference | None = None
    supersedes: str | None = None
    supersedes_status: str = REFERENCE_NOT_RECORDED

    @property
    def available(self) -> bool:
        return self.status == STATUS_AVAILABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "status": self.status,
            "source": self.source,
            "scope": self.scope,
            "conversation_id": self.conversation_id,
            "person": self.person,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "version": self.version,
            "correction": self.correction.to_dict() if self.correction else None,
            "supersedes": self.supersedes,
            "supersedes_status": self.supersedes_status,
        }

    def attributes(self) -> str:
        """A bounded attribution suffix for a recall line. Never the content."""
        if self.status == STATUS_MISSING:
            return " [memory no longer available]"
        if self.status == STATUS_UNAVAILABLE:
            return " [memory not available here]"
        parts = [f"source {self.source}" if self.source else "source not recorded"]
        if self.scope:
            origin = (
                _short_chat(self.conversation_id)
                if self.scope == MemoryScope.CONVERSATION.value
                else "shared across your chats"
            )
            parts.append(f"scope {self.scope} from {origin}")
        if self.correction is not None:
            parts.append(
                f"corrected v{self.correction.version} "
                f"({self.correction.reason} at {self.correction.changed_at})"
            )
        if self.supersedes:
            parts.append(f"supersedes {self.supersedes} ({self.supersedes_status})")
        return " [" + "; ".join(parts) + "]"

    def line(self) -> str:
        """One standalone line: id, status and (when authorized) attribution."""
        if self.status == STATUS_MISSING:
            return f"- memory {self.memory_id} is no longer available (deleted or missing)"
        if self.status == STATUS_UNAVAILABLE:
            return f"- memory {self.memory_id} is not available here"
        return f"- memory {self.memory_id} v{self.version}{self.attributes()}"


def _superseded_id(record: MemoryRecord) -> str | None:
    """First id in the record's ``supersedes`` chain, whatever its shape."""
    raw = getattr(record, "supersedes", None)
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        raw = raw.get("target") or raw.get("id")
    if isinstance(raw, (list, tuple, set)):
        raw = next((item for item in raw if item), None)
    if isinstance(raw, MemoryRecord):
        raw = raw.id
    text = str(raw or "").strip()
    return text or None


class ProvenanceResolver:
    """Resolve authorized provenance and invalidate it on memory changes.

    ``attach(bus)`` subscribes to ``memory.changed``; the returned handler can
    be passed to ``detach``. Cache entries hold no memory content -- only ids,
    scope, source labels, timestamps, versions and correction references -- but
    they are still dropped on any change so a forgotten memory's metadata does
    not linger in the process.
    """

    def __init__(self, store: MemoryStore, *, cache_size: int = 256) -> None:
        self.store = store
        self.cache_size = max(0, int(cache_size))
        self._cache: dict[str, tuple[str, MemoryProvenance]] = {}
        self._hits = 0
        self._misses = 0
        self._invalidations = 0

    # -- authorization ------------------------------------------------------
    @staticmethod
    def _authorized(
        record: MemoryRecord,
        conversation_id: str | None,
        person: str | None,
    ) -> bool:
        """The recall boundary, mirrored from ``MemorySearch.search``.

        Conversation scope is a hard boundary; person stays advisory and only
        narrows when the caller explicitly asks for it.
        """
        if record.scope == MemoryScope.CONVERSATION:
            if not conversation_id or record.conversation_id != conversation_id:
                return False
        if person is not None and record.person not in (None, str(person)):
            return False
        return True

    @staticmethod
    def _fingerprint(record: MemoryRecord) -> str:
        return f"{int(record.version)}:{record.updated_at}"

    # -- resolution ---------------------------------------------------------
    async def resolve(
        self,
        memory_id: str,
        *,
        conversation_id: str | None = None,
        person: str | None = None,
    ) -> MemoryProvenance:
        """Attribution for one id, authorized for this caller.

        The row is read first, every time: existence and authorization are
        checked before the cache, so a stale entry can never cross a boundary
        or outlive a deletion.
        """
        key = str(memory_id or "").strip()
        record = await self.store.get(key) if key else None
        if record is None:
            self._misses += 1
            self._drop(key)
            return MemoryProvenance(memory_id=key, status=STATUS_MISSING)
        if not self._authorized(record, conversation_id, person):
            self._misses += 1
            # A cached entry from an authorized context must not be served
            # here; drop it rather than leave it for the next caller.
            self._drop(key)
            return MemoryProvenance(memory_id=key, status=STATUS_UNAVAILABLE)
        # Recall also excludes expired rows and secret-bearing content before
        # ranking; provenance must never widen that. Neither answer carries
        # metadata, and a cached entry is dropped.
        if is_expired(record):
            self._misses += 1
            self._drop(key)
            return MemoryProvenance(memory_id=key, status=STATUS_MISSING)
        if contains_secret(record.content):
            self._misses += 1
            self._drop(key)
            return MemoryProvenance(memory_id=key, status=STATUS_UNAVAILABLE)

        fingerprint = self._fingerprint(record)
        cached = self._cache.get(key)
        if cached is not None and cached[0] == fingerprint:
            self._hits += 1
            return cached[1]

        self._misses += 1
        provenance = await self._build(
            record, conversation_id=conversation_id, person=person
        )
        self._remember(key, fingerprint, provenance)
        return provenance

    async def resolve_many(
        self,
        records: Sequence[MemoryRecord],
        *,
        conversation_id: str | None = None,
        person: str | None = None,
    ) -> list[MemoryProvenance]:
        """Provenance for a recall result list, in the same order."""
        return [
            await self.resolve(
                record.id, conversation_id=conversation_id, person=person
            )
            for record in records
        ]

    async def _build(
        self,
        record: MemoryRecord,
        *,
        conversation_id: str | None,
        person: str | None,
    ) -> MemoryProvenance:
        correction = await self._correction(record)
        supersedes = _superseded_id(record)
        supersedes_status = REFERENCE_NOT_RECORDED
        if supersedes:
            target = await self.store.get(supersedes)
            if target is None:
                supersedes_status = REFERENCE_MISSING
            elif self._authorized(target, conversation_id, person):
                supersedes_status = REFERENCE_AVAILABLE
            else:
                supersedes_status = REFERENCE_UNAVAILABLE
        return MemoryProvenance(
            memory_id=record.id,
            status=STATUS_AVAILABLE,
            source=_clean(record.source),
            scope=record.scope.value,
            # The conversation is part of an authorized record's own scope;
            # it is never populated for a missing or unauthorized answer.
            conversation_id=record.conversation_id,
            person=record.person,
            created_at=record.created_at,
            updated_at=record.updated_at,
            version=int(record.version),
            correction=correction,
            supersedes=supersedes,
            supersedes_status=supersedes_status,
        )

    async def _correction(self, record: MemoryRecord) -> CorrectionReference | None:
        """The version row that recorded a correction, when one exists.

        ``MemoryStore.correct`` stamps ``metadata['corrected_at']`` and writes a
        version row with reason ``user correction``. A later ordinary update
        keeps that metadata, so the reason (or the exact timestamp) must match
        the row -- the newest row is not assumed to be the correction.
        """
        metadata = record.metadata or {}
        corrected_at = str(metadata.get("corrected_at") or "").strip()
        try:
            rows = await self.store.versions(record.id)
        except Exception as exc:  # noqa: BLE001 - provenance must not fail recall
            _LOG.warning(
                "memory provenance version read failed",
                extra={"memory_id": record.id, "error": type(exc).__name__},
            )
            return None
        for row in reversed(rows):
            reason = str(row.get("reason") or "")
            if (
                "correct" in reason.lower()
                or (corrected_at and str(row.get("changed_at") or "") == corrected_at)
            ):
                try:
                    version = int(row.get("version") or 0)
                except (TypeError, ValueError):
                    version = 0
                return CorrectionReference(
                    version=version,
                    # Version reasons are caller-supplied free text: bound and
                    # redact them exactly like the source label.
                    reason=_clean(reason) or "corrected",
                    changed_at=_clean(row.get("changed_at"), limit=64) or "",
                )
        return None

    # -- cache --------------------------------------------------------------
    def _remember(
        self, memory_id: str, fingerprint: str, provenance: MemoryProvenance
    ) -> None:
        # A supersedes status depends on another row that can be deleted without
        # touching this record's version, so it is re-resolved every time
        # instead of cached.
        if self.cache_size <= 0 or provenance.supersedes:
            return
        self._cache.pop(memory_id, None)
        self._cache[memory_id] = (fingerprint, provenance)
        while len(self._cache) > self.cache_size:
            oldest = next(iter(self._cache))
            del self._cache[oldest]

    def _drop(self, memory_id: str) -> None:
        if self._cache.pop(memory_id, None) is not None:
            self._invalidations += 1

    def invalidate(self, memory_id: str) -> bool:
        """Drop one cached entry. Returns whether anything was removed."""
        key = str(memory_id or "").strip()
        removed = key in self._cache
        self._drop(key)
        return removed

    def clear(self) -> int:
        count = len(self._cache)
        self._cache.clear()
        self._invalidations += count
        return count

    def stats(self) -> dict[str, int]:
        return {
            "cached": len(self._cache),
            "hits": self._hits,
            "misses": self._misses,
            "invalidations": self._invalidations,
        }

    # -- change subscription ------------------------------------------------
    async def attach(self, bus: Any) -> Any:
        """Subscribe cache invalidation to ``memory.changed``.

        Returns the handler so a caller can ``detach`` it. Logging names only
        the memory id and action: a change record carries the full memory, and
        its content must never reach a log line.
        """
        handler = self._on_changed
        bus.subscribe(MEMORY_CHANGED, handler)
        return handler

    def detach(self, bus: Any, handler: Any) -> None:
        bus.unsubscribe(MEMORY_CHANGED, handler)

    async def _on_changed(self, event: Any) -> None:
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            return
        memory_id = str(payload.get("id") or "").strip()
        if not memory_id:
            record = payload.get("record")
            if isinstance(record, Mapping):
                memory_id = str(record.get("id") or "").strip()
        if not memory_id:
            return
        if self.invalidate(memory_id):
            _LOG.info(
                "memory provenance cache invalidated",
                extra={
                    "memory_id": memory_id,
                    "action": str(payload.get("action") or "")[:40],
                },
            )


async def resolve_provenance(
    store: MemoryStore,
    memory_id: str,
    *,
    conversation_id: str | None = None,
    person: str | None = None,
) -> MemoryProvenance:
    """One-shot authorized provenance without keeping a cache."""
    return await ProvenanceResolver(store, cache_size=0).resolve(
        memory_id, conversation_id=conversation_id, person=person
    )


__all__ = [
    "CorrectionReference",
    "MemoryProvenance",
    "ProvenanceResolver",
    "REFERENCE_AVAILABLE",
    "REFERENCE_MISSING",
    "REFERENCE_NOT_RECORDED",
    "REFERENCE_UNAVAILABLE",
    "STATUS_AVAILABLE",
    "STATUS_MISSING",
    "STATUS_UNAVAILABLE",
    "resolve_provenance",
]
