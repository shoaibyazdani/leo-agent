"""The live approval.required event carries only redacted, bounded facts.

Every surface (web, desktop, TUI, Ink, ACP) reads these fields to say what an
approval wants to do. They are presentation data: the durable approvals row
stays the authority, and nothing secret may be promoted into a headline.
"""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.config import Settings
from leo.core import LeoApp


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "test.db")
    await db.initialize()
    return LeoApp(Settings())


async def _insert(approval_id: str, *, command: str, risk_reason: str) -> None:
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,risk,reason,requested_by,metadata) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, "2026-12-20T00:00:00+00:00", "pending", "chat:web",
            "tool:shell", "/tmp/workspace", "high",
            "high-risk action requires explicit approval", "chat:web",
            json.dumps({"command_preview": command, "risk_reason": risk_reason}),
        ),
    )


@pytest.mark.asyncio
async def test_fields_are_redacted_and_bounded(app: LeoApp) -> None:
    await _insert(
        "apr_1",
        command="API_KEY=supersecret " + "x" * 700,
        risk_reason="token=abc123 " + "y" * 400,
    )
    fields = await app._approval_stream_fields("apr_1")
    assert fields["action"] == "tool:shell"
    assert fields["resource"] == "/tmp/workspace"
    assert fields["risk"] == "high"
    assert "supersecret" not in fields["command"]
    assert "[REDACTED]" in fields["command"]
    assert len(fields["command"]) <= 500
    assert "abc123" not in fields["risk_reason"]
    assert len(fields["risk_reason"]) <= 300


@pytest.mark.asyncio
async def test_unknown_approval_yields_no_fields(app: LeoApp) -> None:
    assert await app._approval_stream_fields("apr_missing") == {}
    assert await app._approval_stream_fields("") == {}
