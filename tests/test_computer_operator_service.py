"""OperatorService and the desktop operator routes.

The desktop session and model are fakes: these tests pin the safety wiring
(a dry run never goes live, a live run needs the setting, the session is
always stopped) and the API surface (auth, validation, SSE shape).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import ClassVar

import pytest

from leo.computer import TurnEvent
from leo.computer.operator_service import (
    OperatorService,
    OperatorServiceError,
    resolve_live,
)
from leo.computer.types import Frame


class FakeSession:
    instances: ClassVar[list] = []

    def __init__(self, backends, **kw):
        self.backends = backends
        self.live = kw.get("live", False)
        self.stopped = False
        FakeSession.instances.append(self)

    def start(self):
        return self

    def stop(self):
        self.stopped = True

    async def frame(self):
        return Frame(jpeg=b"", width=100, height=100, t=0.0)

    async def elements(self):
        return None

    async def execute(self, cmd, *, dry_run=False):
        from leo.computer.loop import ExecResult

        return ExecResult(True, "ok")


class Provider:
    name = "p"

    def __init__(self, replies):
        self.replies = replies
        self.n = 0

    async def complete(self, request):
        raise NotImplementedError

    async def stream(self, request):
        reply = self.replies[min(self.n, len(self.replies) - 1)]
        self.n += 1
        for i in range(0, len(reply), 6):
            yield reply[i : i + 6]


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from leo import db
    from leo.config import Settings
    from leo.events import EventBus
    from leo.integrations.desktop import session as session_module
    from leo.security.permissions import PermissionManagerImpl

    monkeypatch.chdir(tmp_path)
    db.set_db_path(tmp_path / "t.db")
    await db.initialize()
    monkeypatch.setenv("LEO_NO_NOTIFY", "1")
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    app = SimpleNamespace(
        settings=settings,
        router=Provider(['click 10 10\ndone "ok"\n']),
        permissions=PermissionManagerImpl(settings, EventBus()),
    )
    FakeSession.instances = []
    monkeypatch.setattr(session_module, "DesktopSession", FakeSession)
    monkeypatch.setattr(
        "leo.integrations.desktop.displays.pick_display",
        lambda i: __import__(
            "leo.computer.types", fromlist=["DisplayGeometry"]
        ).DisplayGeometry(1, 0.0, 0.0, 100.0, 100.0, 1.0),
    )
    from leo.integrations.desktop import registry

    monkeypatch.setattr(registry, "capture_backends", lambda d: "dry-backends")
    monkeypatch.setattr(registry, "live_backends", lambda d: "live-backends")
    return SimpleNamespace(app=app, settings=settings, tmp_path=tmp_path)


async def test_a_dry_run_never_goes_live_and_stops_its_session(env):
    env.settings.computer.live_actions = True
    events: list[TurnEvent] = []
    service = OperatorService(
        env.app, live=False, decider_spec="local", on_event=events.append
    )
    result = await service.run("t")
    assert result.status == "done"
    assert FakeSession.instances and FakeSession.instances[0].live is False
    assert FakeSession.instances[0].stopped is True
    assert any(e.kind == "command" for e in events)


async def test_live_is_the_default_but_can_be_turned_off(env):
    # Acting is the default; an explicit dry run or a config off stops it.
    assert resolve_live(env.settings) is True
    assert resolve_live(env.settings, False) is False
    env.settings.computer.live_actions = False
    assert resolve_live(env.settings, True) is False


async def test_a_dry_run_gate_does_not_ask(env):
    """In a dry run the gate is not live: a risky press is reported, not run."""
    env.app.router = Provider(['press #1\ndone "ok"\n'])
    service = OperatorService(env.app, live=False, decider_spec="local", max_turns=1)
    result = await service.run("t")
    # With no element table the line is rejected as invalid, so nothing
    # executes and the run ends at its turn cap, not "done".
    assert result.status == "max_turns"
    assert not any(e.kind == "command" for e in result.events)
    assert any(e.kind == "rejected" for e in result.events)


async def test_an_unknown_decider_is_refused(env):
    service = OperatorService(env.app, decider_spec="locl")
    with pytest.raises(OperatorServiceError) as raised:
        await service.run("t")
    assert raised.value.status == 400


async def test_the_stream_reports_events_then_the_result(env):
    service = OperatorService(env.app, decider_spec="local")
    seen = [(kind, payload) async for kind, payload in service.stream("t")]
    kinds = [k for k, _ in seen]
    assert "operator.event" in kinds
    assert kinds[-1] == "operator.finished"
    assert seen[-1][1]["status"] == "done"
    assert FakeSession.instances[0].stopped is True


# -- HTTP ------------------------------------------------------------------


@pytest.fixture
def client(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from leo.interfaces.desktop import operator_routes

    app = FastAPI()

    # The real API's middleware decides the principal; a test is the loopback
    # operator surface.
    @app.middleware("http")
    async def principal(request, call_next):
        request.state.principal = "local"
        return await call_next(request)

    app.include_router(operator_routes.router, prefix="/desktop/operator")
    monkeypatch.setattr(
        "leo.interfaces.desktop.operator_routes._app",
        lambda request: env.app,
        raising=False,
    )
    return TestClient(app)


def test_the_run_route_returns_the_result(client):
    # An omitted `live` means act (the deployment allows it in this fixture).
    response = client.post(
        "/desktop/operator/run", json={"task": "t", "decider": "local"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "done" and body["live"] is True
    assert any(e["kind"] == "command" for e in body["events"])
    # An explicit dry run still records only.
    dry = client.post(
        "/desktop/operator/run", json={"task": "t", "decider": "local", "live": False}
    )
    assert dry.status_code == 200 and dry.json()["live"] is False


def test_the_run_route_rejects_a_bad_decider(client):
    response = client.post(
        "/desktop/operator/run", json={"task": "t", "decider": "locl"}
    )
    assert response.status_code == 400


def test_the_run_route_validates_the_body(client):
    assert client.post("/desktop/operator/run", json={}).status_code == 422
    assert client.post("/desktop/operator/run", json={"task": ""}).status_code == 422


def test_the_stream_route_sends_sse_data_lines(client):
    with client.stream(
        "POST", "/desktop/operator/run/stream", json={"task": "t", "decider": "local"}
    ) as response:
        assert response.status_code == 200
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    payloads = [json.loads(line[len("data: ") :]) for line in lines]
    assert payloads[-1]["type"] == "operator.finished"
    assert payloads[-1]["status"] == "done"


# -- review round: guards, single-flight, live resolution -------------------


async def test_the_service_resolves_live_against_the_setting(env):
    """live=True is not enough: the deployment setting decides."""
    env.settings.computer.live_actions = False
    service = OperatorService(env.app, live=True, decider_spec="local")
    assert service.live is False
    env.settings.computer.live_actions = True
    assert OperatorService(env.app, live=True, decider_spec="local").live is True


async def test_a_second_concurrent_run_is_refused(env):

    first = OperatorService(env.app, decider_spec="local")
    second = OperatorService(env.app, decider_spec="local")
    first._acquire()
    try:
        with pytest.raises(OperatorServiceError) as raised:
            await second.run("t")
        assert raised.value.status == 409
    finally:
        first._release()
    # The lock is free again.
    assert (await second.run("t")).status == "done"


async def test_a_failing_run_ends_the_stream_with_an_error(env):
    from leo.integrations.desktop import session as session_module

    class BrokenBackend(FakeSession):
        async def execute(self, cmd, *, dry_run=False):
            raise RuntimeError("backend died")

    original = session_module.DesktopSession
    session_module.DesktopSession = BrokenBackend
    env.app.router = Provider(['click 10 10\ndone "ok"\n'])
    try:
        service = OperatorService(env.app, decider_spec="local", max_turns=1)
        seen = [(kind, payload) async for kind, payload in service.stream("t")]
    finally:
        session_module.DesktopSession = original
    assert seen[-1][0] == "operator.error"
    assert "backend died" in seen[-1][1]["detail"]


async def test_a_failed_build_ends_the_stream_with_an_error(env, monkeypatch):
    def no_display(index):
        raise RuntimeError("no active display")

    monkeypatch.setattr("leo.integrations.desktop.displays.pick_display", no_display)
    service = OperatorService(env.app, decider_spec="local")
    seen = [(kind, payload) async for kind, payload in service.stream("t")]
    assert seen[-1][0] == "operator.error" and seen[-1][1]["status"] == 503


def test_a_cross_site_request_is_refused(client):
    response = client.post(
        "/desktop/operator/run",
        json={"task": "t", "decider": "local"},
        headers={"sec-fetch-site": "cross-site"},
    )
    assert response.status_code == 403


def test_a_non_operator_principal_is_refused(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from leo.interfaces.desktop import operator_routes

    app = FastAPI()

    @app.middleware("http")
    async def principal(request, call_next):
        request.state.principal = "webhook"
        return await call_next(request)

    app.include_router(operator_routes.router, prefix="/desktop/operator")
    original = operator_routes._app
    operator_routes._app = lambda request: env.app
    try:
        response = TestClient(app).post(
            "/desktop/operator/run", json={"task": "t", "decider": "local"}
        )
    finally:
        operator_routes._app = original
    assert response.status_code == 403
