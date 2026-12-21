"""Conduit bridge tests (issue #406): a scripted fake-Conduit client.

Covers the MVP acceptance path end to end — discovery, password login,
single-use WS ticket, gateway.ready, session create, prompt.submit streaming,
approval server-request + approval.respond, completion — plus the security
edges: disabled by default, wrong password, rate limiting, ticket replay,
device-session revocation, unknown RPCs, and approval binding.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import utcnow
from leo.core import LeoApp
from leo.interfaces import api as api_module
from leo.interfaces import conduit_bridge

USERNAME = "shoaib"
PASSWORD = "test-bridge-password-not-real"


@pytest.fixture
async def offline_app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock",
        providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")},
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


@pytest.fixture
def bridge_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LEO_CONDUIT_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("LEO_CONDUIT_USERNAME", USERNAME)
    monkeypatch.setenv("LEO_CONDUIT_PASSWORD", PASSWORD)
    monkeypatch.setenv("LEO_CONDUIT_SESSION_SECRET", "test-session-secret")
    conduit_bridge._ws_tickets.clear()
    conduit_bridge._presented_approvals.clear()
    conduit_bridge._login_limiter = conduit_bridge._LoginRateLimiter()
    yield
    conduit_bridge._ws_tickets.clear()
    conduit_bridge._presented_approvals.clear()


def _login(client: TestClient) -> None:
    response = client.post(
        "/auth/password-login",
        json={"provider": "basic", "username": USERNAME, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    assert conduit_bridge.COOKIE_NAME in response.cookies


def _ticket(client: TestClient) -> str:
    response = client.post("/api/auth/ws-ticket")
    assert response.status_code == 200, response.text
    return response.json()["ticket"]


def _recv_until(ws, predicate, *, limit: int = 50) -> dict:
    for _ in range(limit):
        frame = json.loads(ws.receive_text())
        if predicate(frame):
            return frame
    raise AssertionError("expected frame never arrived")


def _rpc(ws, request_id: int, method: str, params: dict | None = None) -> dict:
    ws.send_text(json.dumps({
        "jsonrpc": "2.0", "id": request_id, "method": method,
        "params": params or {},
    }))
    return _recv_until(ws, lambda frame: frame.get("id") == request_id)


@pytest.mark.asyncio
async def test_bridge_is_off_by_default(offline_app, monkeypatch):
    monkeypatch.delenv("LEO_CONDUIT_BRIDGE_ENABLED", raising=False)
    monkeypatch.delenv("LEO_CONDUIT_PASSWORD", raising=False)
    client = TestClient(api_module.api, raise_server_exceptions=False)
    assert client.get("/api/auth/providers").status_code == 404
    assert client.get("/api/status").status_code == 404
    assert client.post(
        "/auth/password-login", json={"username": "x", "password": "y"}
    ).status_code == 404
    assert client.get("/api/profiles/sessions").status_code == 404
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws?ticket=nope"):
            pass


@pytest.mark.asyncio
async def test_enabled_without_password_fails_closed(offline_app, monkeypatch):
    monkeypatch.setenv("LEO_CONDUIT_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("LEO_CONDUIT_USERNAME", USERNAME)
    monkeypatch.delenv("LEO_CONDUIT_PASSWORD", raising=False)
    client = TestClient(api_module.api, raise_server_exceptions=False)
    assert client.get("/api/auth/providers").status_code == 503


@pytest.mark.asyncio
async def test_login_ticket_and_discovery(offline_app, bridge_env):
    client = TestClient(api_module.api)
    providers = client.get("/api/auth/providers")
    assert providers.status_code == 200
    assert providers.json()["providers"][0]["supports_password"] is True
    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.json()["gateway_running"] is True

    # Wrong password and unauthenticated ticket mint are refused.
    bad = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": "wrong"},
    )
    assert bad.status_code == 401
    assert client.post("/api/auth/ws-ticket").status_code == 401
    assert client.get("/api/profiles/sessions").status_code == 401

    _login(client)
    ticket = _ticket(client)
    assert ticket

    # Audit rows exist for the failure and the success, with no secret in them.
    rows = await db.fetchall(
        "SELECT action, decision, metadata FROM audit_log "
        "WHERE action='conduit.login' ORDER BY id"
    )
    assert [row["decision"] for row in rows] == ["denied", "allowed"]
    assert PASSWORD not in json.dumps([dict(row) for row in rows])


@pytest.mark.asyncio
async def test_login_rate_limit(offline_app, bridge_env):
    client = TestClient(api_module.api)
    for _ in range(conduit_bridge.LOGIN_RATE_LIMIT):
        response = client.post(
            "/auth/password-login",
            json={"username": USERNAME, "password": "wrong"},
        )
        assert response.status_code == 401
    limited = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": PASSWORD},
    )
    assert limited.status_code == 429


@pytest.mark.asyncio
async def test_fake_conduit_full_flow_with_approval(
    offline_app, bridge_env, monkeypatch
):
    """login -> ticket -> ws -> create -> submit -> stream -> approve -> done."""
    approval_id = "apr_bridge_test"

    async def fake_ask_stream(message, channel, subject, conversation_id,
                              attachments, *, turn=None, **kwargs):
        yield {"type": "run.started", "conversation_id": conversation_id}
        yield {"type": "status", "status": "thinking"}
        yield {"type": "thinking.delta", "delta": "checking"}
        yield {"type": "tool.started", "tool_call_id": "call_1",
               "name": "shell", "arguments": '{"command": "rm -rf build"}'}
        await db.execute(
            "INSERT INTO approvals(id,created_at,status,actor,action,resource,"
            "risk,reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                approval_id, utcnow(), "pending", "chat", "tool:shell",
                "/workspace", "high", "destructive command",
                "chat:conduit",
                json.dumps({
                    "command": "rm -rf build",
                    "conversation_id": conversation_id,
                }),
            ),
        )
        yield {"type": "approval.required", "approval_id": approval_id,
               "tool_call_id": "call_1", "name": "shell"}
        # Wait for the operator decision like a card-capable turn does.
        for _ in range(200):
            row = await db.fetchone(
                "SELECT status FROM approvals WHERE id=?", (approval_id,)
            )
            if row and row["status"] != "pending":
                break
            await asyncio.sleep(0.05)
        yield {"type": "tool.finished", "tool_call_id": "call_1",
               "name": "shell", "success": True, "is_error": False,
               "result": "done"}
        yield {"type": "message.delta", "delta": "Build cleaned."}
        yield {"type": "message.finished", "content": "Build cleaned.",
               "status": "completed", "model": "mock-1", "provider": "mock"}
        yield {"type": "run.finished", "status": "completed"}

    monkeypatch.setattr(offline_app, "ask_stream", fake_ask_stream)

    client = TestClient(api_module.api)
    _login(client)
    ticket = _ticket(client)

    with client.websocket_connect(f"/api/ws?ticket={ticket}") as ws:
        ready = json.loads(ws.receive_text())
        assert ready["method"] == "event"
        assert ready["params"]["type"] == "gateway.ready"
        assert ready["params"]["payload"]["session_authority"] is False

        caps = _rpc(ws, 1, "client.capabilities", {"server_requests": True})
        assert caps["result"]["ok"] is True

        bots = _rpc(ws, 2, "profiles.list")
        names = [row["name"] for row in bots["result"]["profiles"]]
        assert "default" in names
        leo = next(r for r in bots["result"]["profiles"] if r["name"] == "default")
        assert leo["display_name"] == "LEO"

        created = _rpc(ws, 3, "session.create",
                       {"profile": "default", "cols": 96, "source": "desktop"})
        session_id = created["result"]["session_id"]
        assert session_id

        submitted = _rpc(ws, 4, "prompt.submit", {
            "session_id": session_id, "text": "clean the build",
            "unknown_future_param": {"ignored": True},
        })
        assert submitted["result"]["status"] == "streaming"

        approval = _recv_until(
            ws, lambda frame: frame.get("method") == "approval"
        )
        params = approval["params"]
        assert params["request_id"] == approval_id
        assert params["session_id"] == session_id
        # Full task text is in the card the operator consents to.
        assert "rm -rf build" in params["description"]
        assert "once" in params["choices"] and "deny" in params["choices"]

        # A choice the card never offered is refused, nothing resolves.
        refused = _rpc(ws, 5, "approval.respond", {
            "session_id": session_id, "request_id": approval_id,
            "choice": "always",
        })
        assert "error" in refused
        row = await db.fetchone(
            "SELECT status FROM approvals WHERE id=?", (approval_id,)
        )
        assert row["status"] == "pending"

        answered = _rpc(ws, 6, "approval.respond", {
            "session_id": session_id, "request_id": approval_id,
            "choice": "once",
        })
        assert answered["result"]["resolved"] == 1

        complete = _recv_until(
            ws,
            lambda frame: frame.get("method") == "event"
            and frame["params"]["type"] == "message.complete",
        )
        assert complete["params"]["payload"]["content"] == "Build cleaned."

        # Unknown RPCs degrade with -32601, never hang.
        unknown = _rpc(ws, 7, "kanban.list", {})
        assert unknown["error"]["code"] == -32601

        # Approval policy cannot be weakened through the bridge.
        yolo = _rpc(ws, 8, "config.set",
                    {"key": "yolo", "session_id": session_id, "value": "1"})
        assert "error" in yolo

        ping = _rpc(ws, 9, "gateway.ping")
        assert ping["result"]["pong"] is True

    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (approval_id,)
    )
    assert row["status"] == "approved"

    # The ticket was single-use: replaying it is refused.
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws?ticket={ticket}"):
            pass


@pytest.mark.asyncio
async def test_sessions_rest_and_resume(offline_app, bridge_env):
    conv_id = "conv_bridge_history"
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (conv_id, "telegram", None, utcnow(), utcnow()),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        (conv_id, "user", "hello from telegram", "{}", utcnow()),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,metadata,created_at) "
        "VALUES(?,?,?,?,?)",
        (conv_id, "assistant", "hi there", "{}", utcnow()),
    )

    client = TestClient(api_module.api)
    _login(client)
    listed = client.get(
        "/api/profiles/sessions?limit=200&offset=0&min_messages=1"
        "&archived=exclude&order=recent&profile=default"
    )
    assert listed.status_code == 200, listed.text
    rows = listed.json()["sessions"]
    row = next(item for item in rows if item["id"] == conv_id)
    assert row["profile"] == "default"
    assert row["source"] == "telegram"
    assert row["message_count"] == 2
    assert isinstance(row["last_active"], float)

    messages = client.get(f"/api/sessions/{conv_id}/messages")
    assert messages.status_code == 200
    assert [m["role"] for m in messages.json()["messages"]] == [
        "user", "assistant",
    ]

    renamed = client.patch(
        f"/api/sessions/{conv_id}", json={"title": "Renamed chat"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["session"]["title"] == "Renamed chat"

    ticket = _ticket(client)
    with client.websocket_connect(f"/api/ws?ticket={ticket}") as ws:
        json.loads(ws.receive_text())  # gateway.ready
        resumed = _rpc(ws, 1, "session.resume", {
            "session_id": conv_id, "cols": 96, "source": "desktop",
            "inline_images": False,
        })
        assert resumed["result"]["title"] == "Renamed chat"
        assert len(resumed["result"]["messages"]) == 2
        assert resumed["result"]["running"] is False

        catalog = _rpc(ws, 2, "commands.catalog", {"session_id": conv_id})
        assert catalog["result"]["categories"]

        models = _rpc(ws, 3, "model.options", {"explicit_only": True})
        assert models["result"]["providers"]

    archived = client.patch(
        f"/api/sessions/{conv_id}", json={"archived": True}
    )
    assert archived.status_code == 200
    listed = client.get("/api/profiles/sessions?archived=exclude&profile=all")
    assert conv_id not in [item["id"] for item in listed.json()["sessions"]]
    listed = client.get("/api/profiles/sessions?archived=only&profile=all")
    assert conv_id in [item["id"] for item in listed.json()["sessions"]]

    deleted = client.delete(f"/api/sessions/{conv_id}")
    assert deleted.status_code == 200
    assert client.get(f"/api/sessions/{conv_id}/messages").status_code == 404


@pytest.mark.asyncio
async def test_clarify_round_trip(offline_app, bridge_env, monkeypatch):
    async def fake_ask_stream(message, channel, subject, conversation_id,
                              attachments, *, turn=None, **kwargs):
        from leo.tools.operator_request_tools import _REQUESTER

        yield {"type": "run.started", "conversation_id": conversation_id}
        requester = _REQUESTER.get()
        assert requester is not None
        answer = await requester(
            question="Which branch?", options=["main", "dev"]
        )
        yield {"type": "message.delta", "delta": f"Using {answer}."}
        yield {"type": "message.finished", "content": f"Using {answer}.",
               "status": "completed"}
        yield {"type": "run.finished", "status": "completed"}

    monkeypatch.setattr(offline_app, "ask_stream", fake_ask_stream)
    client = TestClient(api_module.api)
    _login(client)
    ticket = _ticket(client)
    with client.websocket_connect(f"/api/ws?ticket={ticket}") as ws:
        json.loads(ws.receive_text())
        _rpc(ws, 1, "client.capabilities", {"server_requests": True})
        created = _rpc(ws, 2, "session.create", {"profile": "default"})
        session_id = created["result"]["session_id"]
        _rpc(ws, 3, "prompt.submit",
             {"session_id": session_id, "text": "deploy it"})
        clarify = _recv_until(ws, lambda frame: frame.get("method") == "clarify")
        assert clarify["params"]["question"] == "Which branch?"
        assert clarify["params"]["choices"] == ["main", "dev"]
        ws.send_text(json.dumps({
            "jsonrpc": "2.0", "id": clarify["id"],
            "result": {"answer": "main"},
        }))
        complete = _recv_until(
            ws,
            lambda frame: frame.get("method") == "event"
            and frame["params"]["type"] == "message.complete",
        )
        assert complete["params"]["payload"]["content"] == "Using main."


@pytest.mark.asyncio
async def test_device_session_revocation(offline_app, bridge_env):
    client = TestClient(api_module.api)
    _login(client)
    assert client.post("/api/auth/ws-ticket").status_code == 200
    sessions = client.get("/api/auth/sessions")
    assert sessions.status_code == 200
    assert len(sessions.json()["sessions"]) == 1
    revoked = client.post("/api/auth/sessions/revoke-all")
    assert revoked.json()["revoked"] == 1
    # The same cookie no longer authenticates.
    assert client.post("/api/auth/ws-ticket").status_code == 401
    assert client.get("/api/profiles/sessions").status_code == 401


@pytest.mark.asyncio
async def test_bridge_does_not_weaken_api_token(offline_app, bridge_env,
                                                monkeypatch):
    monkeypatch.setenv("LEO_API_TOKEN", "operator-token")
    client = TestClient(api_module.api, raise_server_exceptions=False)
    # Non-bridge routes still require the token...
    assert client.get("/conversations").status_code == 401
    # ...and bridge routes still require bridge auth (not open).
    assert client.get("/api/profiles/sessions").status_code == 401
    _login(client)
    assert client.get("/api/profiles/sessions").status_code == 200
    # A bridge cookie is not an API token.
    assert client.get("/conversations").status_code == 401
