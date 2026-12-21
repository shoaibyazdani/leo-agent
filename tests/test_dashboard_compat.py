"""Hermes dashboard-compatibility tests (issue #406).

Scripted fake dashboard clients — Conduit-shaped (first client tested
against) and Hermex-shaped (handshake read from its public repo) — cover
the protocol path end to end: discovery, password login, single-use WS
ticket, gateway.ready, client.capabilities, session create,
prompt.submit streaming, approval server-request + approval.respond,
completion — plus the security edges: disabled by default, wrong
password, rate limiting, ticket replay, device-session revocation,
unknown RPCs, and approval binding. No real client/device is exercised.
"""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import utcnow
from leo.core import LeoApp
from leo.interfaces import api as api_module
from leo.interfaces import dashboard_compat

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
def compat_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_ENABLED", "1")
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_USERNAME", USERNAME)
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_PASSWORD", PASSWORD)
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_SESSION_SECRET", "test-session-secret")
    for legacy in (
        "LEO_CONDUIT_BRIDGE_ENABLED", "LEO_CONDUIT_USERNAME",
        "LEO_CONDUIT_BRIDGE_USERNAME", "LEO_CONDUIT_PASSWORD",
        "LEO_CONDUIT_SESSION_SECRET", "LEO_CONDUIT_SESSION_TOKEN",
    ):
        monkeypatch.delenv(legacy, raising=False)
    dashboard_compat._ws_tickets.clear()
    dashboard_compat._presented_approvals.clear()
    dashboard_compat._live_connections.clear()
    dashboard_compat._login_limiter = dashboard_compat._LoginRateLimiter()
    yield
    dashboard_compat._ws_tickets.clear()
    dashboard_compat._presented_approvals.clear()
    dashboard_compat._live_connections.clear()


def _login(client: TestClient) -> None:
    response = client.post(
        "/auth/password-login",
        json={"provider": "basic", "username": USERNAME, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    assert dashboard_compat.COOKIE_NAME in response.cookies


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
    monkeypatch.delenv("LEO_DASHBOARD_COMPAT_ENABLED", raising=False)
    monkeypatch.delenv("LEO_DASHBOARD_COMPAT_PASSWORD", raising=False)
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
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_ENABLED", "1")
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_USERNAME", USERNAME)
    monkeypatch.delenv("LEO_DASHBOARD_COMPAT_PASSWORD", raising=False)
    client = TestClient(api_module.api, raise_server_exceptions=False)
    assert client.get("/api/auth/providers").status_code == 503


@pytest.mark.asyncio
async def test_login_ticket_and_discovery(offline_app, compat_env):
    client = TestClient(api_module.api)
    providers = client.get("/api/auth/providers")
    assert providers.status_code == 200
    assert providers.json()["providers"][0]["supports_password"] is True
    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.json()["gateway_running"] is True
    assert status.json()["auth_required"] is True
    assert status.json()["auth_flows"] == []
    # Unauthenticated discovery leaks no model/version detail.
    assert status.json()["model"] == ""
    assert status.json()["version"] == ""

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
    # Authenticated status carries the operator detail.
    authed_status = client.get("/api/status")
    assert authed_status.json()["model"] == "mock-1"
    assert authed_status.json()["version"]

    # Audit rows exist for the failure and the success, with no secret in them.
    rows = await db.fetchall(
        "SELECT action, decision, metadata FROM audit_log "
        "WHERE action='dashboard_compat.login' ORDER BY id"
    )
    assert [row["decision"] for row in rows] == ["denied", "allowed"]
    assert PASSWORD not in json.dumps([dict(row) for row in rows])


@pytest.mark.asyncio
async def test_login_rate_limit(offline_app, compat_env):
    client = TestClient(api_module.api)
    for _ in range(dashboard_compat.LOGIN_RATE_LIMIT):
        response = client.post(
            "/auth/password-login",
            json={"username": USERNAME, "password": "wrong"},
        )
        assert response.status_code == 401
    # Past the per-client failure cap, further failures are 429...
    limited = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": "wrong"},
    )
    assert limited.status_code == 429
    # ...but a correct login is never blocked by the failure caps, so an
    # attacker sharing the owner's client_host cannot lock the owner out.
    correct = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": PASSWORD},
    )
    assert correct.status_code == 200, correct.text
    # Progressive delay grows with per-username failures and is capped.
    limiter = dashboard_compat._LoginRateLimiter
    assert limiter.delay_for(0) == 0.0
    assert 0 < limiter.delay_for(10) < limiter.delay_for(12)
    assert limiter.delay_for(100) == dashboard_compat.LOGIN_DELAY_MAX_SECONDS


@pytest.mark.asyncio
async def test_global_login_cap_does_not_lock_out_owner(offline_app, compat_env):
    client = TestClient(api_module.api)
    # Fill the global failure window from many usernames (each under its
    # own per-client+username cap).
    for index in range(dashboard_compat.LOGIN_GLOBAL_RATE_LIMIT):
        response = client.post(
            "/auth/password-login",
            json={"username": f"attacker{index}", "password": "wrong"},
        )
        assert response.status_code == 401
    # The owner's correct login still succeeds...
    correct = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": PASSWORD},
    )
    assert correct.status_code == 200, correct.text
    # ...while further failures hit the global cap.
    limited = client.post(
        "/auth/password-login",
        json={"username": "attacker-again", "password": "wrong"},
    )
    assert limited.status_code == 429


@pytest.mark.asyncio
async def test_fake_dashboard_client_full_flow_with_approval(
    offline_app, compat_env, monkeypatch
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
                "chat:dashboard",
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
async def test_sessions_rest_and_resume(offline_app, compat_env):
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
async def test_clarify_round_trip(offline_app, compat_env, monkeypatch):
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
async def test_device_session_revocation(offline_app, compat_env):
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
async def test_compat_does_not_weaken_api_token(offline_app, compat_env,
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


@pytest.mark.asyncio
async def test_revoke_all_cuts_live_socket_and_outstanding_ticket(
    offline_app, compat_env
):
    """Blocker: connect -> revoke-all -> socket dead, stale ticket refused."""
    client = TestClient(api_module.api)
    _login(client)
    live_ticket = _ticket(client)
    stale_ticket = _ticket(client)

    other = TestClient(api_module.api)
    _login(other)

    with client.websocket_connect(f"/api/ws?ticket={live_ticket}") as ws:
        json.loads(ws.receive_text())  # gateway.ready
        assert _rpc(ws, 1, "gateway.ping")["result"]["pong"] is True

        revoked = other.post("/api/auth/sessions/revoke-all")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["revoked"] == 2
        assert revoked.json()["sockets_closed"] >= 1

        # The established socket no longer has authority.
        with pytest.raises(Exception):
            _rpc(ws, 2, "gateway.ping")

    # A ticket minted before revocation cannot connect afterwards.
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws?ticket={stale_ticket}"):
            pass
    # And the revoked cookie cannot mint a fresh one.
    assert client.post("/api/auth/ws-ticket").status_code == 401


@pytest.mark.asyncio
async def test_logout_and_password_rotation_cut_live_access(
    offline_app, compat_env, monkeypatch
):
    client = TestClient(api_module.api)
    _login(client)
    stale_ticket = _ticket(client)
    assert client.post("/api/auth/logout").status_code == 200
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws?ticket={stale_ticket}"):
            pass

    # Password rotation: live socket refused on next RPC, cookie dead.
    _login(client)
    ticket = _ticket(client)
    with client.websocket_connect(f"/api/ws?ticket={ticket}") as ws:
        json.loads(ws.receive_text())
        assert _rpc(ws, 1, "gateway.ping")["result"]["pong"] is True
        monkeypatch.setenv("LEO_DASHBOARD_COMPAT_PASSWORD", "rotated-password")
        frame = _rpc(ws, 2, "gateway.ping")
        assert "error" in frame
        with pytest.raises(Exception):
            _rpc(ws, 3, "gateway.ping")
    assert client.post("/api/auth/ws-ticket").status_code == 401

    # Disabling the bridge also fails revalidation for a minted principal.
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_PASSWORD", PASSWORD)
    _login(client)
    ticket = _ticket(client)
    principal = dashboard_compat._consume_ws_ticket(ticket)
    assert principal is not None
    assert await dashboard_compat._principal_still_valid(principal) is True
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_ENABLED", "0")
    assert await dashboard_compat._principal_still_valid(principal) is False


@pytest.mark.asyncio
async def test_exemption_prefixes_have_path_boundary(
    offline_app, compat_env, monkeypatch
):
    is_dashboard_compat_path = dashboard_compat.is_dashboard_compat_path
    assert is_dashboard_compat_path("/api/profiles")
    assert is_dashboard_compat_path("/api/profiles/sessions")
    assert is_dashboard_compat_path("/api/status")
    assert is_dashboard_compat_path("/auth/password-login")
    assert is_dashboard_compat_path("/api/auth/ws-ticket")
    assert is_dashboard_compat_path("/api/sessions/abc/messages")
    assert not is_dashboard_compat_path("/api/profilesXYZ")
    assert not is_dashboard_compat_path("/api/statusXYZ")
    assert not is_dashboard_compat_path("/auth/password-loginXYZ")
    assert not is_dashboard_compat_path("/api/authXYZ")
    assert not is_dashboard_compat_path("/api/sessionsXYZ")
    assert not is_dashboard_compat_path("/conversations")

    monkeypatch.setenv("LEO_API_TOKEN", "operator-token")
    client = TestClient(api_module.api, raise_server_exceptions=False)
    # Sibling paths keep LEO_API_TOKEN auth instead of skipping it.
    assert client.get("/api/profilesXYZ").status_code == 401
    assert client.get("/api/statusXYZ").status_code == 401
    assert client.post(
        "/auth/password-loginXYZ", json={"username": "x", "password": "y"}
    ).status_code == 401
    # The real bridge path is still exempt from the token (own auth).
    assert client.get("/api/status").status_code == 200


@pytest.mark.asyncio
async def test_non_ascii_cookie_and_token_are_401_not_500(
    offline_app, compat_env, monkeypatch
):
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_SESSION_TOKEN", "real-session-token")
    client = TestClient(api_module.api, raise_server_exceptions=False)
    bad_cookie = client.get(
        "/api/profiles/sessions",
        headers={
            "Cookie": f"{dashboard_compat.COOKIE_NAME}=abc.ééé".encode("utf-8")
        },
    )
    assert bad_cookie.status_code == 401
    bad_token = client.post(
        "/api/auth/ws-ticket",
        headers={"X-Hermes-Session-Token": "ééé".encode("utf-8")},
    )
    assert bad_token.status_code == 401
    cfg = dashboard_compat.resolve_config()
    assert dashboard_compat._session_id_from_cookie(cfg, "abc.ééé") is None


def _principal(device_id: str) -> dashboard_compat.Principal:
    return dashboard_compat.Principal(
        username=USERNAME, device_id=device_id, via="cookie",
        session_key=f"dashboard-compat:session:{device_id}", auth_fingerprint="fp",
    )


@pytest.mark.asyncio
async def test_presented_approval_bound_to_device_and_ttl(
    offline_app, compat_env
):
    approval_id = "apr_presented_binding"
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,"
        "risk,reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, utcnow(), "pending", "chat", "tool:shell",
            "/workspace", "high", "destructive command", "chat:dashboard",
            json.dumps({"command": "rm -rf build"}),
        ),
    )
    row = dict(await db.fetchone(
        "SELECT * FROM approvals WHERE id=?", (approval_id,)
    ))
    # A command card that (hypothetically) carried session/always must not
    # advertise them through the bridge: once/deny only, no permanent.
    card = SimpleNamespace(
        approval_id=approval_id, kind="command",
        choices=["once", "session", "always", "deny"],
        choice_labels=["Approve", "Session", "Always", "Deny"],
        deny_only=False, body="rm -rf build", title="Approval needed",
        jobs=[], proposal_digest=None,
    )
    payload = dashboard_compat._approval_payload(
        card, session_id="conv_x", row=row, principal=_principal("device-a")
    )
    assert payload["choices"] == ["once", "deny"]
    assert payload["allow_permanent"] is False

    # An empty session_id is not a wildcard for the presented session.
    with pytest.raises(
        dashboard_compat._RpcError, match="does not belong"
    ):
        await dashboard_compat._resolve_compat_approval(
            session_id="", request_id=approval_id, choice="once",
            principal=_principal("device-a"),
        )

    # Another device cannot spend device-a's presentation.
    with pytest.raises(dashboard_compat._RpcError, match="another device"):
        await dashboard_compat._resolve_compat_approval(
            session_id="conv_x", request_id=approval_id, choice="once",
            principal=_principal("device-b"),
        )

    # An expired presentation cannot resolve either; reopening re-presents.
    presented = dashboard_compat._presented_approvals[(approval_id, "device-a")]
    presented.presented_at -= (
        dashboard_compat.PRESENTED_APPROVAL_TTL_SECONDS + 1
    )
    with pytest.raises(dashboard_compat._RpcError, match="expired"):
        await dashboard_compat._resolve_compat_approval(
            session_id="conv_x", request_id=approval_id, choice="once",
            principal=_principal("device-a"),
        )
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (approval_id,)
    )
    assert row["status"] == "pending"


@pytest.mark.asyncio
async def test_command_always_choice_refused_not_collapsed(
    offline_app, compat_env
):
    approval_id = "apr_command_always"
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,"
        "risk,reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, utcnow(), "pending", "chat", "tool:shell",
            "/workspace", "high", "destructive command", "chat:dashboard",
            json.dumps({"command": "rm -rf build"}),
        ),
    )
    # Even if a presentation somehow recorded "always", resolving it must
    # refuse rather than silently approving once.
    dashboard_compat._presented_approvals[(approval_id, "device-a")] = (
        dashboard_compat._PresentedApproval(
            approval_id=approval_id, session_id="conv_x", kind="command",
            choices=["once", "always", "deny"], confirm_action="tool:shell",
            proposal_digest=None, include=None, device_id="device-a",
        )
    )
    with pytest.raises(dashboard_compat._RpcError, match="not available"):
        await dashboard_compat._resolve_compat_approval(
            session_id="conv_x", request_id=approval_id, choice="always",
            principal=_principal("device-a"),
        )
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (approval_id,)
    )
    assert row["status"] == "pending"


@pytest.mark.asyncio
async def test_schedule_always_choice_forwarded_with_scope_label(
    offline_app, compat_env, monkeypatch
):
    approval_id = "apr_schedule_always"
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,"
        "risk,reason,requested_by,metadata,kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, utcnow(), "pending", "chat", "schedule:create",
            "job", "high", "new job", "chat:dashboard", "{}",
            "schedule_create",
        ),
    )
    row = dict(await db.fetchone(
        "SELECT * FROM approvals WHERE id=?", (approval_id,)
    ))
    card = SimpleNamespace(
        approval_id=approval_id, kind="schedule_create",
        choices=["once", "session", "always", "deny"],
        choice_labels=[
            "Allow", "Allow for this chat", "Always allow new jobs", "Deny",
        ],
        deny_only=False, body="Daily report at 09:00",
        title="LEO wants to schedule a job", jobs=[{"name": "report"}],
        proposal_digest="digest-1",
    )
    payload = dashboard_compat._approval_payload(
        card, session_id="conv_x", row=row, principal=_principal("device-a")
    )
    assert payload["choices"] == ["once", "session", "always", "deny"]
    assert payload["allow_permanent"] is True
    # Consent is labelled with the real scope of session/always.
    assert "session = Allow for this chat" in payload["description"]
    assert "always = Always allow new jobs" in payload["description"]

    captured: dict = {}

    async def fake_resolve(app, approval, **kwargs):
        captured.update(kwargs)
        return {"ok": True}

    from leo.interfaces import approval_actions
    from leo.security import approval_cards

    monkeypatch.setattr(
        approval_actions, "resolve_approval_decision", fake_resolve
    )
    monkeypatch.setattr(
        approval_cards, "card_from_row",
        lambda _row: SimpleNamespace(proposal_digest="digest-1"),
    )
    # Resolving revalidates the principal, so use a real device session
    # (presented to device-a) rather than the synthetic fingerprint.
    cfg = dashboard_compat.resolve_config()
    session_id, _device = await dashboard_compat._create_device_session(
        cfg, username=USERNAME, user_agent="test"
    )
    real_principal = dashboard_compat.Principal(
        username=USERNAME, device_id="device-a", via="cookie",
        session_key=dashboard_compat._session_key(session_id),
        auth_fingerprint=dashboard_compat._auth_fingerprint(cfg, "cookie"),
        revocation_epoch=(await dashboard_compat._revocation_state())["epoch"],
    )
    result = await dashboard_compat._resolve_compat_approval(
        session_id="conv_x", request_id=approval_id, choice="always",
        principal=real_principal,
    )
    assert result == {"resolved": 1}
    # The choice reaches the existing schedule-grant logic unchanged.
    assert captured["choice"] == "always"
    assert captured["confirm_proposal_digest"] == "digest-1"


@pytest.mark.asyncio
async def test_busy_modes_steer_queue_and_interrupt(
    offline_app, compat_env, monkeypatch
):
    started = threading.Event()
    release = threading.Event()
    stopped = threading.Event()
    stop_calls: list[str] = []

    async def fake_ask_stream(message, channel, subject, conversation_id,
                              attachments, *, turn=None, **kwargs):
        yield {"type": "run.started", "conversation_id": conversation_id}
        if message == "first":
            started.set()
            while not release.is_set() and not stopped.is_set():
                await asyncio.sleep(0.02)
            status = "cancelled" if stopped.is_set() else "completed"
            yield {"type": "message.finished", "content": "first done",
                   "status": status}
            yield {"type": "run.finished", "status": status}
            return
        yield {"type": "message.delta", "delta": f"ran {message}"}
        yield {"type": "message.finished", "content": f"ran {message}",
               "status": "completed"}
        yield {"type": "run.finished", "status": "completed"}

    async def fake_request_turn_stop(conversation_id, requested_by="x", **kw):
        stop_calls.append(conversation_id)
        stopped.set()
        return True

    monkeypatch.setattr(offline_app, "ask_stream", fake_ask_stream)
    monkeypatch.setattr(
        offline_app, "request_turn_stop", fake_request_turn_stop
    )

    client = TestClient(api_module.api)
    _login(client)
    ticket = _ticket(client)
    with client.websocket_connect(f"/api/ws?ticket={ticket}") as ws:
        json.loads(ws.receive_text())
        created = _rpc(ws, 1, "session.create", {"profile": "default"})
        session_id = created["result"]["session_id"]

        # Unknown busy values are refused, not silently stored as steer.
        bad = _rpc(ws, 2, "config.set", {"key": "busy", "value": "yolo"})
        assert "error" in bad
        # The probe word reports without changing the mode.
        probe = _rpc(ws, 3, "config.set", {"key": "busy", "value": "status"})
        assert probe["result"]["value"] == "steer"

        submitted = _rpc(ws, 4, "prompt.submit",
                         {"session_id": session_id, "text": "first"})
        assert submitted["result"]["status"] == "streaming"
        assert started.wait(timeout=5)

        # steer: correction row for the running turn.
        _rpc(ws, 5, "config.set", {"key": "busy", "value": "steer"})
        steered = _rpc(ws, 6, "prompt.submit",
                       {"session_id": session_id, "text": "use dev branch"})
        assert steered["result"]["status"] == "queued"
        assert steered["result"]["busy_mode"] == "steer"

        # queue: durable follow-up row.
        _rpc(ws, 7, "config.set", {"key": "busy", "value": "queue"})
        queued = _rpc(ws, 8, "prompt.submit",
                      {"session_id": session_id, "text": "then summarise"})
        assert queued["result"]["busy_mode"] == "queue"

        rows = await db.fetchall(
            "SELECT content, metadata FROM turn_steers "
            "WHERE conversation_id=? ORDER BY rowid", (session_id,)
        )
        kinds = [json.loads(row["metadata"]).get("kind") for row in rows]
        assert kinds == ["steer", "followup"]

        # interrupt: stops the running turn, then runs the new prompt.
        _rpc(ws, 9, "config.set", {"key": "busy", "value": "interrupt"})
        interrupted = _rpc(ws, 10, "prompt.submit",
                           {"session_id": session_id, "text": "second"})
        assert interrupted["result"]["status"] == "streaming"
        assert stop_calls == [session_id]
        complete = _recv_until(
            ws,
            lambda frame: frame.get("method") == "event"
            and frame["params"]["type"] == "message.complete"
            and frame["params"]["payload"].get("content") == "ran second",
        )
        assert complete["params"]["payload"]["status"] == "completed"
        release.set()


@pytest.mark.asyncio
async def test_hermex_shaped_dashboard_client(offline_app, compat_env):
    """Second-client protocol shape, read from Hermex's public repo.

    Hermex (uzairansaruzi/hermex, MIT) discovers a dashboard via the
    ``auth_required`` flag on public /api/status, signs in with
    provider=basic, probes /api/auth/me and /api/profiles/active, mints a
    ws-ticket, then sends client.capabilities {server_requests: true} as
    the first frame after gateway.ready and heartbeats with gateway.ping
    carrying a string id. This pins those shapes; it is not a device test
    and Hermex itself is not exercised.
    """
    client = TestClient(api_module.api)
    status = client.get("/api/status")
    assert status.status_code == 200
    assert status.json()["auth_required"] is True
    assert "basic" in status.json()["auth_providers"]

    _login(client)
    me = client.get("/api/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["username"] == USERNAME
    active = client.get("/api/profiles/active")
    assert active.status_code == 200, active.text
    assert active.json()["active"] == "default"

    ticket = _ticket(client)
    with client.websocket_connect(
        f"/api/ws?ticket={ticket}&profile=default"
    ) as ws:
        ready = json.loads(ws.receive_text())
        assert ready["params"]["type"] == "gateway.ready"

        ws.send_text(json.dumps({
            "jsonrpc": "2.0", "id": "cap-1",
            "method": "client.capabilities",
            "params": {"server_requests": True},
        }))
        caps = _recv_until(ws, lambda frame: frame.get("id") == "cap-1")
        assert caps["result"]["server_requests"] is True

        ws.send_text(json.dumps({
            "jsonrpc": "2.0", "id": "ping-1", "method": "gateway.ping",
            "params": {},
        }))
        pong = _recv_until(ws, lambda frame: frame.get("id") == "ping-1")
        assert pong["result"]["pong"] is True

        created = _rpc(ws, 2, "session.create", {"profile": "default"})
        session_id = created["result"]["session_id"]
        resumed = _rpc(ws, 3, "session.resume",
                       {"session_id": session_id})
        assert resumed["result"]["session_id"] == session_id


@pytest.mark.asyncio
async def test_legacy_conduit_names_still_work_as_aliases(
    offline_app, compat_env, monkeypatch
):
    # Config key from the first draft.
    settings = Settings(**{
        "conduit_bridge": {"enabled": True, "username": "legacy-user"}
    })
    assert settings.dashboard_compat.enabled is True
    assert settings.dashboard_compat.username == "legacy-user"

    # Environment names from the first draft.
    for name in (
        "LEO_DASHBOARD_COMPAT_ENABLED", "LEO_DASHBOARD_COMPAT_USERNAME",
        "LEO_DASHBOARD_COMPAT_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEO_CONDUIT_BRIDGE_ENABLED", "1")
    monkeypatch.setenv("LEO_CONDUIT_USERNAME", USERNAME)
    monkeypatch.setenv("LEO_CONDUIT_PASSWORD", PASSWORD)
    client = TestClient(api_module.api)
    _login(client)
    assert _ticket(client)


@pytest.mark.asyncio
async def test_live_events_redacted_and_frame_cap_covers_attachments(
    offline_app, compat_env, monkeypatch
):
    # The frame cap must cover a 10 MiB attachment as base64 (~14M chars)
    # while staying under uvicorn's default 16 MiB ws_max_size.
    assert dashboard_compat.MAX_WS_FRAME_CHARS > 14_000_000
    assert dashboard_compat.MAX_WS_FRAME_CHARS < 16 * 1024 * 1024

    sent: list[str] = []

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            sent.append(text)

    conn = dashboard_compat._Connection(_FakeWs(), _principal("device-a"))
    token = "AbCdEfGhIjKlMnOpQrStUvWx"
    await conn.event("tool.complete", "conv_x", {
        "output": f"see http://127.0.0.1:18765/preview/{token} now",
    })
    assert token not in sent[-1]
    assert "[REDACTED]" in sent[-1]
    # Approval consent text stays exact.
    await conn.event("approval.request", "conv_x", {
        "description": f"run curl http://127.0.0.1:18765/preview/{token}",
    })
    assert token in sent[-1]


@pytest.mark.asyncio
async def test_submit_claims_session_and_keeps_staged_on_refusal(
    offline_app, compat_env, monkeypatch
):
    from leo.agents.profile import AgentPausedError

    conv_id = "conv_staged_claim"
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (conv_id, "dashboard", None, utcnow(), utcnow()),
    )

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            pass

    conn = dashboard_compat._Connection(_FakeWs(), _principal("device-a"))
    conn.staged[conv_id] = ["att-1"]

    claimed_during_admit: list[bool] = []

    async def refusing_admit(message):
        claimed_during_admit.append(
            conv_id in dashboard_compat._live_turn_sessions
        )
        raise AgentPausedError("paused")

    monkeypatch.setattr(offline_app, "admit_turn", refusing_admit)
    with pytest.raises(dashboard_compat._RpcError, match="paused"):
        await dashboard_compat._submit_prompt(
            conn, {"session_id": conv_id, "text": "hello"}
        )
    # Claimed synchronously before admit, released on refusal, and the
    # staged attachment was not consumed by the refused submit.
    assert claimed_during_admit == [True]
    assert conv_id not in dashboard_compat._live_turn_sessions
    assert conn.staged[conv_id] == ["att-1"]


@pytest.mark.asyncio
async def test_login_delay_before_evaluation_and_concurrency_bound(
    offline_app, compat_env, monkeypatch
):
    """Guessing is throttled at evaluation: delay first, bounded parallel."""
    import time as time_module

    monkeypatch.setattr(dashboard_compat, "LOGIN_DELAY_BASE_SECONDS", 0.25)
    monkeypatch.setattr(dashboard_compat, "LOGIN_DELAY_MAX_SECONDS", 0.25)
    limiter = dashboard_compat._login_limiter
    for _ in range(dashboard_compat.LOGIN_DELAY_AFTER_FAILURES):
        limiter.record_failure(f"seed:{USERNAME}", USERNAME)

    client = TestClient(api_module.api)
    # A correct login is delayed (the delay precedes evaluation) but
    # never locked out.
    started_at = time_module.monotonic()
    correct = client.post(
        "/auth/password-login",
        json={"username": USERNAME, "password": PASSWORD},
    )
    assert correct.status_code == 200, correct.text
    assert time_module.monotonic() - started_at >= 0.2

    # Parallel wrong guesses queue behind the delay: six attempts at
    # two concurrent evaluations take ~three delay windows, not one.
    for _ in range(dashboard_compat.LOGIN_DELAY_AFTER_FAILURES):
        limiter.record_failure(f"seed:{USERNAME}", USERNAME)
    results: list[int] = []

    def guess() -> None:
        guesser = TestClient(api_module.api)
        results.append(guesser.post(
            "/auth/password-login",
            json={"username": USERNAME, "password": "wrong"},
        ).status_code)

    threads = [threading.Thread(target=guess) for _ in range(6)]
    started_at = time_module.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    elapsed = time_module.monotonic() - started_at
    assert len(results) == 6
    assert elapsed >= 0.6, elapsed

    # The queue itself is bounded: past concurrent+queued capacity an
    # attempt is refused unevaluated instead of joining the backlog.
    gate = dashboard_compat._LoginRateLimiter()
    release = asyncio.Event()
    admitted: list[bool] = []

    async def hold() -> None:
        async with gate.evaluation_slot() as slot:
            admitted.append(slot)
            await release.wait()

    capacity = (
        dashboard_compat.LOGIN_MAX_CONCURRENT_EVALUATIONS
        + dashboard_compat.LOGIN_MAX_QUEUED_EVALUATIONS
    )
    holders = [asyncio.create_task(hold()) for _ in range(capacity)]
    await asyncio.sleep(0.1)
    async with gate.evaluation_slot() as overflow:
        assert overflow is False
    release.set()
    await asyncio.gather(*holders)
    assert admitted == [True] * capacity


@pytest.mark.asyncio
async def test_revoke_all_and_logout_cut_session_token(
    offline_app, compat_env, monkeypatch
):
    """Session-token mode does not escape revoke-all or logout."""
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_SESSION_TOKEN", "token-one")
    phone = {"X-Hermes-Session-Token": "token-one", "User-Agent": "phone-a"}
    tablet = {"X-Hermes-Session-Token": "token-one", "User-Agent": "tablet-b"}
    client = TestClient(api_module.api)

    me_phone = client.get("/api/auth/me", headers=phone)
    me_tablet = client.get("/api/auth/me", headers=tablet)
    assert me_phone.status_code == 200, me_phone.text
    # Distinct device ids per token client (approval binding/logout).
    assert me_phone.json()["device_id"].startswith("token-")
    assert me_phone.json()["device_id"] != me_tablet.json()["device_id"]

    live = client.post("/api/auth/ws-ticket", headers=phone).json()["ticket"]
    stale = client.post("/api/auth/ws-ticket", headers=phone).json()["ticket"]

    other = TestClient(api_module.api)
    _login(other)
    with client.websocket_connect(f"/api/ws?ticket={live}") as ws:
        json.loads(ws.receive_text())  # gateway.ready
        assert _rpc(ws, 1, "gateway.ping")["result"]["pong"] is True
        revoked = other.post("/api/auth/sessions/revoke-all")
        assert revoked.status_code == 200, revoked.text
        with pytest.raises(Exception):
            _rpc(ws, 2, "gateway.ping")

    # Outstanding token ticket refused, and the token header itself no
    # longer authenticates or reconnects.
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws?ticket={stale}"):
            pass
    assert client.get("/api/auth/me", headers=phone).status_code == 401
    assert client.post("/api/auth/ws-ticket", headers=phone).status_code == 401
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws", headers=phone):
            pass
    # Fresh password sign-in still works; token stays cut until rotated.
    _login(client)
    token_only = TestClient(api_module.api)  # no cookie to fall through to
    assert token_only.get("/api/auth/me", headers=phone).status_code == 401
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_SESSION_TOKEN", "token-two")
    phone2 = {"X-Hermes-Session-Token": "token-two", "User-Agent": "phone-a"}
    tablet2 = {"X-Hermes-Session-Token": "token-two", "User-Agent": "tablet-b"}
    assert client.get("/api/auth/me", headers=phone2).status_code == 200

    # Token logout cuts only that device: its ticket/header die, the
    # other token device and cookie sessions keep working.
    stale2 = client.post("/api/auth/ws-ticket", headers=phone2).json()["ticket"]
    assert client.post("/api/auth/logout", headers=phone2).status_code == 200
    with pytest.raises(Exception):
        with client.websocket_connect(f"/api/ws?ticket={stale2}"):
            pass
    assert token_only.get("/api/auth/me", headers=phone2).status_code == 401
    assert token_only.get("/api/auth/me", headers=tablet2).status_code == 200
    assert client.post("/api/auth/ws-ticket").status_code == 200


@pytest.mark.asyncio
async def test_in_flight_rpc_does_not_survive_revocation(
    offline_app, compat_env, monkeypatch
):
    """Approval resolve / follow-up enqueue / turn create revalidate."""
    client = TestClient(api_module.api)
    _login(client)
    principal = dashboard_compat._consume_ws_ticket(_ticket(client))
    assert principal is not None

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            pass

        async def close(self, code: int = 1000) -> None:
            pass

    conn = dashboard_compat._Connection(_FakeWs(), principal)
    conv_id = "conv_in_flight"
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (conv_id, "dashboard", None, utcnow(), utcnow()),
    )

    # Turn creation: revocation lands during admit_turn.
    async def closing_admit(message):
        conn.closed = True

    monkeypatch.setattr(offline_app, "admit_turn", closing_admit)
    conn.staged[conv_id] = ["att-1"]
    with pytest.raises(dashboard_compat._RpcError, match="revoked"):
        await dashboard_compat._submit_prompt(
            conn, {"session_id": conv_id, "text": "hello"}
        )
    assert conv_id not in conn.turns
    assert conv_id not in dashboard_compat._live_turn_sessions
    assert conn.staged[conv_id] == ["att-1"]

    # Busy-interrupt follow-up: connection dies during the wait.
    conn.closed = False
    conn.busy_mode = "interrupt"
    dashboard_compat._live_turn_sessions.add(conv_id)

    async def closing_stop(conversation_id, requested_by="x", **kw):
        conn.closed = True
        return True

    monkeypatch.setattr(offline_app, "request_turn_stop", closing_stop)
    try:
        with pytest.raises(dashboard_compat._RpcError, match="not queued"):
            await dashboard_compat._submit_prompt(
                conn, {"session_id": conv_id, "text": "follow up"}
            )
    finally:
        dashboard_compat._live_turn_sessions.discard(conv_id)
    rows = await db.fetchall(
        "SELECT * FROM turn_steers WHERE conversation_id=?", (conv_id,)
    )
    assert rows == []

    # Approval resolve on a closed connection never reaches the resolver.
    approval_id = "apr_in_flight"
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,actor,action,resource,"
        "risk,reason,requested_by,metadata) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id, utcnow(), "pending", "chat", "tool:shell",
            "/workspace", "high", "destructive command", "chat:dashboard",
            json.dumps({"command": "rm -rf build"}),
        ),
    )
    dashboard_compat._presented_approvals[(approval_id, principal.device_id)] = (
        dashboard_compat._PresentedApproval(
            approval_id=approval_id, session_id=conv_id, kind="command",
            choices=["once", "deny"], confirm_action="tool:shell",
            proposal_digest=None, include=None, device_id=principal.device_id,
        )
    )
    resolved: list = []

    async def fake_resolve(app, approval, **kwargs):
        resolved.append(approval)
        return {"ok": True}

    from leo.interfaces import approval_actions

    monkeypatch.setattr(
        approval_actions, "resolve_approval_decision", fake_resolve
    )
    conn.closed = True
    with pytest.raises(dashboard_compat._RpcError, match="not resolved"):
        await dashboard_compat._resolve_compat_approval(
            session_id=conv_id, request_id=approval_id, choice="once",
            principal=principal, conn=conn,
        )
    assert resolved == []
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (approval_id,)
    )
    assert row["status"] == "pending"

    # Enqueue after revoke-all (epoch moved) is refused even on a
    # not-yet-closed connection snapshot.
    conn.closed = False
    other = TestClient(api_module.api)
    _login(other)
    assert other.post("/api/auth/sessions/revoke-all").status_code == 200
    with pytest.raises(dashboard_compat._RpcError, match="not queued"):
        await dashboard_compat._enqueue_checked(
            conn, conv_id, "late follow-up", "followup"
        )
    rows = await db.fetchall(
        "SELECT * FROM turn_steers WHERE conversation_id=?", (conv_id,)
    )
    assert rows == []


@pytest.mark.asyncio
async def test_rpc_results_redacted_and_legacy_fallback_pinned(
    offline_app, compat_env, monkeypatch
):
    secret_url = "http://127.0.0.1:18765/preview/preview-secret-1234567890"
    # Canonical Bot Chat preview + a titled session carrying the URL.
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at,"
        "metadata) VALUES(?,?,?,?,?,?)",
        (
            "conv_bot_chat", "dashboard", None, utcnow(), utcnow(),
            json.dumps({
                "dashboard_profile": "default",
                "dashboard_title": dashboard_compat.BOT_CHAT_TITLE,
            }),
        ),
    )
    await db.execute(
        "INSERT INTO messages(conversation_id,role,content,created_at) "
        "VALUES(?,?,?,?)",
        ("conv_bot_chat", "user", f"see {secret_url}", utcnow()),
    )
    profiles = await dashboard_compat._profiles_list()
    assert "preview-secret-1234567890" not in json.dumps(profiles)

    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at,"
        "metadata) VALUES(?,?,?,?,?,?)",
        (
            "conv_titled", "dashboard", None, utcnow(), utcnow(),
            json.dumps({"dashboard_title": f"open {secret_url}"}),
        ),
    )
    resumed = await dashboard_compat._resume_session(
        {"session_id": "conv_titled"}, _principal("device-a")
    )
    assert "preview-secret-1234567890" not in resumed["title"]
    assert "preview-secret-1234567890" not in resumed["info"]["title"]

    async def fake_dispatch(command, **kwargs):
        return SimpleNamespace(message=f"output {secret_url}")

    monkeypatch.setattr(offline_app.commands, "dispatch", fake_dispatch)
    # slash.exec revalidates under the revocation guard, so it needs a
    # real principal, not the fake snapshot used for pure shaping above.
    client = TestClient(api_module.api)
    _login(client)
    principal = dashboard_compat._consume_ws_ticket(_ticket(client))
    assert principal is not None
    conn = dashboard_compat._Connection(SimpleNamespace(), principal)
    slash = await dashboard_compat._slash_exec(
        conn, {"session_id": "conv_titled", "command": "status"}
    )
    assert "preview-secret-1234567890" not in slash["output"]

    # Legacy secret fallback only for the exact default env name.
    monkeypatch.delenv("LEO_DASHBOARD_COMPAT_PASSWORD", raising=False)
    monkeypatch.delenv("LEO_DASHBOARD_COMPAT_CUSTOM_PASSWORD", raising=False)
    monkeypatch.setenv("LEO_CONDUIT_PASSWORD", "legacy-password")
    cfg = offline_app.settings.dashboard_compat
    monkeypatch.setattr(
        cfg, "password_env", "LEO_DASHBOARD_COMPAT_CUSTOM_PASSWORD"
    )
    assert dashboard_compat.resolve_config().password is None
    monkeypatch.setattr(cfg, "password_env", "LEO_DASHBOARD_COMPAT_PASSWORD")
    assert dashboard_compat.resolve_config().password == "legacy-password"


@pytest.mark.asyncio
async def test_mid_turn_watchdog_notices_disable_during_silence(
    offline_app, compat_env, monkeypatch
):
    """Config-side cut cancels a silent turn without waiting for events."""
    monkeypatch.setattr(dashboard_compat, "TURN_AUTH_WATCHDOG_SECONDS", 0.05)

    async def silent_stream(message, channel, subject, conversation_id,
                            attachments, *, turn=None, **kwargs):
        yield {"type": "run.started", "conversation_id": conversation_id}
        await asyncio.sleep(30)
        yield {"type": "run.finished", "status": "completed"}

    async def revoked(principal, cfg=None):
        return False

    monkeypatch.setattr(offline_app, "ask_stream", silent_stream)
    monkeypatch.setattr(dashboard_compat, "_principal_still_valid", revoked)

    closed_codes: list[int] = []

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            pass

        async def close(self, code: int = 1000) -> None:
            closed_codes.append(code)

    conn = dashboard_compat._Connection(_FakeWs(), _principal("device-a"))
    await asyncio.wait_for(
        dashboard_compat._run_turn(conn, "conv_watchdog", "hi", []),
        timeout=5,
    )
    assert conn.closed is True
    assert closed_codes == [4401]


@pytest.mark.asyncio
async def test_login_queue_full_overflow_does_not_deadlock_event_loop():
    """Overflow body awaits while a holder releases: no lock held across.

    Regression: the overflow branch used to ``yield False`` inside the
    inflight threading lock, so the refused body (which awaits the
    audit DB write) held the lock while a finishing login blocked the
    event-loop thread acquiring it in its finally — freezing the API.
    """
    gate = dashboard_compat._LoginRateLimiter()
    release = asyncio.Event()

    async def hold() -> None:
        async with gate.evaluation_slot() as slot:
            assert slot is True
            await release.wait()

    capacity = (
        dashboard_compat.LOGIN_MAX_CONCURRENT_EVALUATIONS
        + dashboard_compat.LOGIN_MAX_QUEUED_EVALUATIONS
    )
    holders = [asyncio.create_task(hold()) for _ in range(capacity)]
    await asyncio.sleep(0.1)
    assert gate._inflight == capacity

    async def overflow() -> None:
        async with gate.evaluation_slot() as slot:
            assert slot is False
            # The refused-login body awaits (audit write); meanwhile
            # the holders finish and take the inflight lock to release.
            release.set()
            await asyncio.sleep(0.05)

    await asyncio.wait_for(overflow(), timeout=5)
    await asyncio.wait_for(asyncio.gather(*holders), timeout=5)
    assert gate._inflight == 0


@pytest.mark.asyncio
async def test_revocation_state_unreadable_fails_closed_for_token(
    offline_app, compat_env, monkeypatch
):
    """Corrupt/DB-error revocation state must not resurrect a cut token.

    Cookie sign-in (device-row backed) keeps working, and revoke-all
    rewrites the corrupt row as the recovery path.
    """
    monkeypatch.setenv("LEO_DASHBOARD_COMPAT_SESSION_TOKEN", "token-one")
    phone = {"X-Hermes-Session-Token": "token-one", "User-Agent": "phone-a"}
    client = TestClient(api_module.api)
    _login(client)
    token_only = TestClient(api_module.api)
    assert token_only.get("/api/auth/me", headers=phone).status_code == 200
    cfg = dashboard_compat.resolve_config()
    token_principal = await dashboard_compat._token_principal(
        cfg, user_agent="phone-a", client_host="testclient"
    )
    assert token_principal is not None
    assert await dashboard_compat._principal_still_valid(token_principal)

    # Corrupt the persisted revocation row.
    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (dashboard_compat._REVOCATION_KV_KEY, "not-json{", utcnow()),
    )
    assert (await dashboard_compat._revocation_state())["unavailable"] is True
    assert token_only.get("/api/auth/me", headers=phone).status_code == 401
    assert await dashboard_compat._token_principal(
        cfg, user_agent="phone-a", client_host="testclient"
    ) is None
    assert not await dashboard_compat._principal_still_valid(token_principal)
    # Cookie authority rests on its device row, so the owner is not
    # stranded and can still reach revoke-all.
    assert client.get("/api/auth/me").status_code == 200

    # Revoke-all heals the row, records the token cut, and a fresh
    # password sign-in works while the cut token stays cut.
    assert client.post("/api/auth/sessions/revoke-all").status_code == 200
    assert (await dashboard_compat._revocation_state())["unavailable"] is False
    assert token_only.get("/api/auth/me", headers=phone).status_code == 401
    _login(client)
    assert client.get("/api/auth/me").status_code == 200

    # A DB error reading the row fails closed the same way.
    async def broken_fetchone(sql, params=()):
        raise RuntimeError("db down")

    monkeypatch.setattr(dashboard_compat.db, "fetchone", broken_fetchone)
    assert (await dashboard_compat._revocation_state())["unavailable"] is True
    assert await dashboard_compat._token_principal(
        cfg, user_agent="phone-a", client_host="testclient"
    ) is None
    assert not await dashboard_compat._principal_still_valid(token_principal)


@pytest.mark.asyncio
async def test_slash_and_session_mutations_revalidate_in_flight(
    offline_app, compat_env, monkeypatch
):
    """slash.exec / session create+title / REST patch+delete guard-check.

    Revocation lands after authentication but before the irreversible
    step: none of the mutations may complete under dead authority.
    """
    client = TestClient(api_module.api)
    _login(client)
    principal = dashboard_compat._consume_ws_ticket(_ticket(client))
    assert principal is not None

    class _FakeWs:
        async def send_text(self, text: str) -> None:
            pass

        async def close(self, code: int = 1000) -> None:
            pass

    conn = dashboard_compat._Connection(_FakeWs(), principal)
    conv_id = "conv_mutation_guard"
    await db.execute(
        "INSERT INTO conversations(id,channel,subject,created_at,updated_at,"
        "metadata) VALUES(?,?,?,?,?,?)",
        (
            conv_id, "dashboard", None, utcnow(), utcnow(),
            json.dumps({"dashboard_title": "before"}),
        ),
    )
    dispatched: list[str] = []

    async def fake_dispatch(command, **kwargs):
        dispatched.append(command)
        return SimpleNamespace(message="ran")

    monkeypatch.setattr(offline_app.commands, "dispatch", fake_dispatch)

    # A slash dispatch already running when revocation lands is
    # cancelled by the watchdog instead of completing.
    monkeypatch.setattr(dashboard_compat, "TURN_AUTH_WATCHDOG_SECONDS", 0.05)
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def slow_dispatch(command, **kwargs):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return SimpleNamespace(message="ran")

    monkeypatch.setattr(offline_app.commands, "dispatch", slow_dispatch)
    slash_task = asyncio.create_task(dashboard_compat._slash_exec(
        conn, {"session_id": conv_id, "command": "status"}
    ))
    await asyncio.wait_for(started.wait(), timeout=5)

    # Revoke-all from another device: principal snapshot is now stale
    # (epoch moved, device row revoked), conn not in the live registry.
    other = TestClient(api_module.api)
    _login(other)
    assert other.post("/api/auth/sessions/revoke-all").status_code == 200
    assert conn.closed is False
    with pytest.raises(dashboard_compat._RpcError, match="command stopped"):
        await asyncio.wait_for(slash_task, timeout=5)
    assert cancelled == [True]
    monkeypatch.setattr(offline_app.commands, "dispatch", fake_dispatch)

    with pytest.raises(dashboard_compat._RpcError, match="command not run"):
        await dashboard_compat._slash_exec(
            conn, {"session_id": conv_id, "command": "status"}
        )
    assert dispatched == []

    with pytest.raises(dashboard_compat._RpcError, match="revoked"):
        await dashboard_compat._create_session(conn, {"title": "nope"})
    rows = await db.fetchall(
        "SELECT id FROM conversations WHERE metadata LIKE '%nope%'"
    )
    assert rows == []

    with pytest.raises(dashboard_compat._RpcError, match="revoked"):
        await dashboard_compat._dispatch_rpc(
            conn, "session.title",
            {"session_id": conv_id, "title": "after"},
        )

    # REST patch/delete: simulate auth having passed just before the
    # revocation landed, so only the guard revalidation can stop them.
    async def stale_authenticate(request, cfg):
        return principal

    monkeypatch.setattr(dashboard_compat, "_authenticate", stale_authenticate)

    class _FakeRequest:
        headers: dict = {}
        cookies: dict = {}

        async def json(self):
            return {"title": "after"}

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as patch_exc:
        await dashboard_compat.patch_session(conv_id, _FakeRequest())
    assert patch_exc.value.status_code == 401
    with pytest.raises(HTTPException) as delete_exc:
        await dashboard_compat.delete_session(conv_id, _FakeRequest())
    assert delete_exc.value.status_code == 401

    record = await dashboard_compat._get_session_record(conv_id)
    assert record is not None
    assert json.loads(record["metadata"])["dashboard_title"] == "before"
