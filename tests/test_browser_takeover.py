"""Operator take-over / release for the browser session (proposal P11).

All browser tests use the in-memory ``FakeBrowserPage`` backend: no
Playwright, no real browser and no network. DNS is patched at the operator's
resolution seam. The HTTP tests inject an offline ``LeoApp`` and exercise the
same FastAPI app (and auth middleware) as the dashboard.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import Decision, RiskLevel
from leo.core import LeoApp
from leo.integrations import browser as browser_module
from leo.integrations.browser import (
    BrowserControlError,
    BrowserError,
    BrowserOperator,
    FakeBrowserPage,
    browser_sessions,
)
from leo.interfaces import api as api_module

PNG = b"\x89PNG\r\n\x1a\nfake"


class RecordingPermissions:
    """Minimal permission manager that records both audit seams."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.audits: list[dict[str, Any]] = []

    async def authorize(
        self, actor, action, resource=None, risk=RiskLevel.LOW, **context
    ) -> Decision:
        self.calls.append((actor, action, resource, risk, context))
        return Decision(allowed=True, reason="test allow", risk=risk)

    async def record_audit(
        self, actor, action, resource, risk, decision, metadata=None
    ) -> None:
        self.audits.append({
            "actor": actor, "action": action, "resource": resource,
            "risk": risk, "decision": decision, "metadata": dict(metadata or {}),
        })


@pytest.fixture(autouse=True)
def clean_browser_registry():
    browser_sessions.reset()
    yield
    browser_sessions.reset()


@pytest.fixture(autouse=True)
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test resolves a real name: every name maps to a public address."""
    monkeypatch.setattr(
        browser_module,
        "resolve_host",
        lambda host, port: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )


def make_operator(
    tmp_path: Path,
    *,
    permissions: Any | None = None,
    backend: Any | None = None,
) -> BrowserOperator:
    return BrowserOperator(
        permissions or RecordingPermissions(),
        backend=backend or FakeBrowserPage(pages={"https://example.org/": "public text"}),
        profile_dir=tmp_path / "profile",
        base_dir=tmp_path,
        timeout=1.0,
    )


# ------------------------------------------------------------------ registry + guard


async def test_takeover_blocks_agent_actions_until_release(tmp_path: Path) -> None:
    backend = FakeBrowserPage(pages={"https://example.org/": "public text"})
    permissions = RecordingPermissions()
    operator = make_operator(tmp_path, permissions=permissions, backend=backend)

    assert await operator.navigate("https://example.org/") == "https://example.org/"
    session = browser_sessions.snapshot()
    assert session == {
        "active": True,
        "id": operator.session_id,
        "url": "https://example.org/",
        "controlled_by": "agent",
        "updated_at": session["updated_at"],
    }
    assert session["updated_at"]

    before = list(backend.calls)
    taken = await operator.takeover()
    assert taken["controlled_by"] == "operator"
    assert [audit["action"] for audit in permissions.audits] == ["browser.takeover"]

    attempted = [
        lambda: operator.navigate("https://example.org/next"),
        lambda: operator.extract_text(),
        lambda: operator.snapshot(),
        lambda: operator.screenshot(),
        lambda: operator.click("#go"),
        lambda: operator.fill("#q", "value"),
        lambda: operator.upload_file("#file", tmp_path / "missing.txt"),
        lambda: operator.download("https://example.org/file", tmp_path / "file.bin"),
    ]
    for action in attempted:
        with pytest.raises(BrowserControlError) as caught:
            await action()
        assert caught.value.code == "browser_operator_controlled"
        assert caught.value.controlled_by == "operator"
        assert caught.value.as_dict()["action"].startswith("browser.")
    # Refused before reaching the page: no navigation, click or read happened.
    assert backend.calls == before

    released = await operator.release()
    assert released["controlled_by"] == "agent"
    assert [audit["action"] for audit in permissions.audits] == [
        "browser.takeover", "browser.release",
    ]
    assert await operator.navigate("https://example.org/again") == "https://example.org/again"
    await operator.click("#go")
    assert [call["action"] for call in backend.calls[-2:]] == ["navigate", "click"]


async def test_control_requires_an_active_session(tmp_path: Path) -> None:
    operator = make_operator(tmp_path)
    browser_sessions.reset()

    assert browser_sessions.snapshot() == {
        "active": False,
        "id": None,
        "url": None,
        "controlled_by": "agent",
        "updated_at": None,
    }
    with pytest.raises(BrowserError, match="no active browser session"):
        await operator.takeover()
    with pytest.raises(BrowserError, match="no active browser session"):
        await operator.release()


async def test_operator_screenshot_still_works_during_takeover(tmp_path: Path) -> None:
    operator = make_operator(tmp_path)
    await operator.navigate("https://example.org/")
    await operator.takeover()

    with pytest.raises(BrowserControlError):
        await operator.screenshot()
    assert await operator.operator_screenshot() == PNG


# ------------------------------------------------------------------ HTTP surface


@pytest.fixture
async def offline_app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


def api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_module.api), base_url="http://test"
    )


async def test_api_session_shape_auth_and_takeover_release(
    offline_app: LeoApp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operator = make_operator(tmp_path, permissions=offline_app.permissions)
    await operator.navigate("https://example.org/")

    async with api_client() as client:
        public = await client.get("/browser/session")
        assert public.status_code == 200
        body = public.json()
        assert set(body) == {"active", "id", "url", "controlled_by", "updated_at"}
        assert body["active"] is True
        assert body["id"] == operator.session_id
        assert body["url"] == "https://example.org/"
        assert body["controlled_by"] == "agent"
        assert body["updated_at"]

        monkeypatch.setenv("LEO_API_TOKEN", "takeover-token")
        headers = {"authorization": "Bearer takeover-token"}
        assert (await client.get("/browser/session")).status_code == 401
        assert (await client.post("/browser/session/takeover")).status_code == 401
        assert (await client.get("/browser/session", headers=headers)).status_code == 200

        taken = await client.post("/browser/session/takeover", headers=headers)
        assert taken.status_code == 200, taken.text
        assert taken.json()["controlled_by"] == "operator"
        with pytest.raises(BrowserControlError):
            await operator.click("#blocked")

        released = await client.post("/browser/session/release", headers=headers)
        assert released.status_code == 200, released.text
        assert released.json()["controlled_by"] == "agent"

    rows = await db.fetchall(
        "SELECT action FROM audit_log WHERE action IN ('browser.takeover','browser.release') ORDER BY id"
    )
    assert [row["action"] for row in rows] == ["browser.takeover", "browser.release"]


async def test_api_takeover_without_session_is_404(
    offline_app: LeoApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEO_API_TOKEN", raising=False)
    async with api_client() as client:
        assert (await client.post("/browser/session/takeover")).status_code == 404
        assert (await client.post("/browser/session/release")).status_code == 404


async def test_api_screenshot_404_then_200_during_takeover(
    offline_app: LeoApp, tmp_path: Path
) -> None:
    async with api_client() as client:
        missing = await client.get("/browser/session/screenshot")
        assert missing.status_code == 404

        operator = make_operator(tmp_path, permissions=offline_app.permissions)
        await operator.navigate("https://example.org/")
        await operator.takeover()

        shot = await client.get("/browser/session/screenshot")
        assert shot.status_code == 200, shot.text
        assert shot.headers["content-type"].startswith("image/png")
        assert shot.content == PNG
