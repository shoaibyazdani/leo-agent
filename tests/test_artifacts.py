"""Artifact Library: confinement, serving, retention, delete and sharing."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from leo import db
from leo.artifacts import (
    ArtifactPathError,
    ArtifactService,
    ArtifactShareError,
    ArtifactTooLarge,
)
from leo.config import Settings
from leo.interfaces import api as api_module
from leo.security.permissions import PermissionManagerImpl
from leo.tools import artifact_tools
from leo.tools.registry import ToolRegistry


def _settings(tmp_path, *, workspace_only: bool = True) -> Settings:
    settings = Settings()
    settings.paths.data = tmp_path / "data"
    settings.paths.workspaces = tmp_path / "workspaces"
    settings.paths.logs = tmp_path / "logs"
    settings.paths.exports = tmp_path / "exports"
    settings.security.allowed_roots = [tmp_path / "workspaces"]
    settings.security.workspace_only = workspace_only
    settings.artifacts.retention_days = {"default": 30, "temporary": 1, "pinned": 0}
    (tmp_path / "workspaces").mkdir(parents=True, exist_ok=True)
    return settings


def _write(path, text: str = "hello artifact") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def api_app(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    permissions = PermissionManagerImpl(settings)
    fake = SimpleNamespace(settings=settings, permissions=permissions)
    monkeypatch.setattr(api_module, "_app", fake)
    return fake


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_module.api), base_url="http://test"
    )


# -- registration -----------------------------------------------------------


async def test_register_records_metadata_and_dedupes(tmp_path) -> None:
    settings = _settings(tmp_path)
    service = ArtifactService(settings)
    target = tmp_path / "workspaces" / "report.md"
    _write(target, "# Report\nbody\n")

    first = await service.register(
        target, conversation_id="conv_1", tool_name="artifact_save",
        mime="text/markdown", metadata={"title": "Report"},
    )
    assert first["id"].startswith("art_")
    assert first["filename"] == "report.md"
    assert first["mime"] == "text/markdown"
    assert first["preview_kind"] == "text"
    assert first["size"] == len("# Report\nbody\n")
    assert len(first["sha256"]) == 64
    assert first["retention"] == "default"
    assert first["metadata"]["title"] == "Report"
    assert first["deduplicated"] is False

    second = await service.register(target, mime="text/markdown")
    assert second["id"] == first["id"]
    assert second["deduplicated"] is True
    rows = await db.fetchall("SELECT id FROM artifacts")
    assert len(rows) == 1


async def test_register_rejects_path_escape(tmp_path) -> None:
    settings = _settings(tmp_path)
    service = ArtifactService(settings)
    outside = tmp_path / "outside.txt"
    _write(outside)

    with pytest.raises(PermissionError):
        await service.register(outside)
    with pytest.raises(ArtifactPathError):
        await service.register("../../outside.txt", base_dir=tmp_path / "workspaces")
    # Nothing was recorded for a rejected path.
    assert await db.fetchall("SELECT id FROM artifacts") == []


async def test_register_enforces_size_cap(tmp_path) -> None:
    settings = _settings(tmp_path)
    settings.artifacts.max_bytes = 8
    service = ArtifactService(settings)
    target = tmp_path / "workspaces" / "big.bin"
    _write(target, "x" * 9)

    with pytest.raises(ArtifactTooLarge):
        await service.register(target)


# -- HTTP surface -----------------------------------------------------------


async def test_api_serves_mime_and_content(api_app) -> None:
    service = ArtifactService(api_app.settings)
    target = api_app.settings.resolve(api_app.settings.paths.workspaces) / "notes.txt"
    _write(target, "artifact body")
    record = await service.register(target, mime="text/plain")

    async with _client() as client:
        listed = await client.get("/artifacts")
        assert listed.status_code == 200
        body = listed.json()
        assert body["count"] == 1
        assert body["artifacts"][0]["id"] == record["id"]
        assert "path" not in body["artifacts"][0]

        detail = await client.get(f"/artifacts/{record['id']}")
        assert detail.status_code == 200
        assert detail.json()["artifact"]["mime"] == "text/plain"

        content = await client.get(f"/artifacts/{record['id']}/content")
        assert content.status_code == 200
        assert content.headers["content-type"].startswith("text/plain")
        assert content.text == "artifact body"


async def test_api_404s(api_app) -> None:
    async with _client() as client:
        assert (await client.get("/artifacts/missing")).status_code == 404
        assert (await client.get("/artifacts/missing/content")).status_code == 404
        assert (await client.delete("/artifacts/missing")).status_code == 404
        assert (await client.post("/artifacts/missing/share")).status_code == 404


async def test_api_content_404_after_file_removed(api_app) -> None:
    service = ArtifactService(api_app.settings)
    target = api_app.settings.resolve(api_app.settings.paths.workspaces) / "gone.txt"
    _write(target)
    record = await service.register(target)
    target.unlink()

    async with _client() as client:
        assert (await client.get(f"/artifacts/{record['id']}/content")).status_code == 404


# -- delete -----------------------------------------------------------------


async def test_delete_keeps_workspace_file_outside_managed_dir(tmp_path) -> None:
    service = ArtifactService(_settings(tmp_path))
    target = tmp_path / "workspaces" / "reports" / "keep.txt"
    _write(target)
    record = await service.register(target)

    result = await service.delete(record["id"])
    assert result == {"id": record["id"], "deleted": True, "file_removed": False}
    assert target.exists()
    assert await service.get(record["id"]) is None


async def test_delete_removes_managed_file(tmp_path) -> None:
    service = ArtifactService(_settings(tmp_path))
    target = tmp_path / "workspaces" / "artifacts" / "managed.txt"
    _write(target)
    record = await service.register(target)

    result = await service.delete(record["id"])
    assert result["deleted"] is True
    assert result["file_removed"] is True
    assert not target.exists()


async def test_delete_keeps_file_still_indexed_by_another_row(tmp_path) -> None:
    """Same path, changed content: the older row must not unlink the newer file."""
    service = ArtifactService(_settings(tmp_path))
    target = tmp_path / "workspaces" / "artifacts" / "revised.txt"
    _write(target, "first revision")
    older = await service.register(target)
    _write(target, "second revision")
    newer = await service.register(target)
    assert older["id"] != newer["id"]

    first = await service.delete(older["id"])
    assert first["file_removed"] is False
    assert target.exists()

    second = await service.delete(newer["id"])
    assert second["file_removed"] is True
    assert not target.exists()


# -- retention --------------------------------------------------------------


async def test_purge_expired_respects_retention_classes(tmp_path) -> None:
    service = ArtifactService(_settings(tmp_path))
    stale = tmp_path / "workspaces" / "artifacts" / "stale.txt"
    pinned = tmp_path / "workspaces" / "pinned.txt"
    _write(stale)
    _write(pinned)
    old = await service.register(stale, retention="temporary")
    kept = await service.register(pinned, retention="pinned")
    await db.execute(
        "UPDATE artifacts SET created_at='2000-01-01T00:00:00+00:00' WHERE id IN (?,?)",
        (old["id"], kept["id"]),
    )

    removed = await service.purge_expired()
    assert removed == {"rows": 1, "files": 1}
    assert await service.get(old["id"]) is None
    assert not stale.exists()
    assert await service.get(kept["id"]) is not None
    assert pinned.exists()


async def test_register_prunes_to_row_cap(tmp_path) -> None:
    settings = _settings(tmp_path)
    settings.artifacts.max_rows = 1
    service = ArtifactService(settings)
    first = tmp_path / "workspaces" / "first.txt"
    second = tmp_path / "workspaces" / "second.txt"
    _write(first)
    _write(second)

    saved = await service.register(first, retention="pinned")
    await db.execute(
        "UPDATE artifacts SET created_at='2000-01-01T00:00:00+00:00' WHERE id=?",
        (saved["id"],),
    )
    await service.register(second)

    rows = await db.fetchall("SELECT id FROM artifacts")
    assert len(rows) == 1
    assert rows[0]["id"] != saved["id"]


# -- sharing ----------------------------------------------------------------


async def test_share_requires_approval_then_shares_once(tmp_path) -> None:
    settings = _settings(tmp_path)
    permissions = PermissionManagerImpl(settings)
    service = ArtifactService(settings, permissions=permissions)
    target = tmp_path / "workspaces" / "share.txt"
    _write(target)
    record = await service.register(target)

    pending = await service.share(record["id"], actor="api:local")
    assert pending["shared"] is False
    assert pending["approval_id"]
    row = await db.fetchone(
        "SELECT status,action,resource FROM approvals WHERE id=?", (pending["approval_id"],)
    )
    assert row["status"] == "pending"
    assert row["action"] == "artifact:share"
    assert row["resource"] == record["id"]

    # A pending approval is reported again, not duplicated.
    again = await service.share(record["id"], actor="api:local")
    assert again["approval_id"] == pending["approval_id"]
    count = await db.fetchone("SELECT COUNT(*) AS n FROM approvals")
    assert count["n"] == 1

    await permissions.resolve_approval(pending["approval_id"], True, resolver="operator")
    shared = await service.share(record["id"], actor="api:local")
    assert shared["shared"] is True
    assert shared["artifact"]["shared_at"]
    consumed = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (pending["approval_id"],)
    )
    assert consumed["status"] == "consumed"

    # Idempotent afterwards: no second share, no second approval.
    final = await service.share(record["id"], actor="api:local")
    assert final["shared"] is True
    assert final["already_shared"] is True


async def test_share_uses_live_grant_without_pending_approval(tmp_path) -> None:
    settings = _settings(tmp_path)
    service = ArtifactService(settings, permissions=PermissionManagerImpl(settings))
    target = tmp_path / "workspaces" / "granted.txt"
    _write(target)
    record = await service.register(target)
    await db.execute(
        "INSERT INTO approval_grants(id,created_at,expires_at,action,resource,"
        "granted_by,scope,metadata) VALUES(?,?,?,?,?,?,?,?)",
        (
            "grn_test", "2026-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00",
            "artifact:share", record["id"], "operator", "session", "{}",
        ),
    )

    result = await service.share(record["id"], actor="api:local")
    assert result["shared"] is True
    assert await db.fetchall("SELECT id FROM approvals") == []


async def test_api_share_returns_409_with_pending_approval(api_app) -> None:
    service = ArtifactService(api_app.settings, permissions=api_app.permissions)
    target = api_app.settings.resolve(api_app.settings.paths.workspaces) / "api-share.txt"
    _write(target)
    record = await service.register(target)

    async with _client() as client:
        response = await client.post(f"/artifacts/{record['id']}/share")
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["status"] == "pending_approval"
        assert detail["approval_id"]

        await api_app.permissions.resolve_approval(
            detail["approval_id"], True, resolver="operator"
        )
        ok = await client.post(f"/artifacts/{record['id']}/share")
        assert ok.status_code == 200
        assert ok.json()["shared"] is True


async def test_share_without_approval_authority_fails_closed(tmp_path) -> None:
    service = ArtifactService(_settings(tmp_path))
    target = tmp_path / "workspaces" / "noauth.txt"
    _write(target)
    record = await service.register(target)

    with pytest.raises(ArtifactShareError):
        await service.share(record["id"])


# -- tools ------------------------------------------------------------------


async def test_tools_register_list_and_save(tmp_path) -> None:
    settings = _settings(tmp_path)
    registry = ToolRegistry()
    names = artifact_tools.register(registry)
    assert names == ["artifact_list", "artifact_save"]

    target = tmp_path / "workspaces" / "tool-out.txt"
    _write(target, "tool artifact")
    ctx = {"settings": settings, "origin_context": {"conversation_id": "conv_tool"}}
    saved = await registry.get("artifact_save").handler({"path": str(target)}, ctx)
    assert saved["conversation_id"] == "conv_tool"

    listed = await registry.get("artifact_list").handler({}, ctx)
    assert listed["count"] == 1
    assert listed["artifacts"][0]["id"] == saved["id"]


async def test_artifact_save_confines_relative_path(tmp_path) -> None:
    settings = _settings(tmp_path)
    registry = ToolRegistry()
    artifact_tools.register(registry)
    ctx = {"settings": settings, "workdir": str(tmp_path / "workspaces")}
    _write(tmp_path / "workspaces" / "relative.txt")

    saved = await registry.get("artifact_save").handler({"path": "relative.txt"}, ctx)
    assert saved["filename"] == "relative.txt"

    with pytest.raises(PermissionError):
        await registry.get("artifact_save").handler({"path": "../escaped.txt"}, ctx)
