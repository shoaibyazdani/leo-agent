"""Tier-2 TUI gateway protocol: envelope, transport and launcher contracts."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.core import LeoApp
from leo.gateway.tui_protocol import (
    TUI_PROTOCOL_VERSION,
    TuiProtocolError,
    map_engine_event,
    parse_request,
)
from leo.interfaces import api as api_module
from leo.interfaces import tui_routes
from leo.tui import ink as ink_module


@pytest.fixture
async def offline_app(monkeypatch: pytest.MonkeyPatch) -> LeoApp:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    tui_routes._HUB._items.clear()
    yield app
    tui_routes._HUB._items.clear()
    await app.shutdown()


@pytest.fixture
async def client(offline_app: LeoApp) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


async def rpc(
    client: httpx.AsyncClient,
    op: str,
    params: dict | None = None,
    *,
    connection: str | None = None,
    request_id: str = "req-1",
) -> dict:
    headers = {"x-tui-connection": connection} if connection else {}
    response = await client.post(
        "/tui/rpc",
        json={"id": request_id, "op": op, "params": params or {}},
        headers=headers,
    )
    assert response.status_code == 200
    return response.json()


def test_parse_request_accepts_known_op() -> None:
    request = parse_request(
        {"id": "1", "op": "complete.slash", "params": {"query": "/he"}}
    )
    assert request.op == "complete.slash"
    assert request.protocol == TUI_PROTOCOL_VERSION


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"id": "1", "op": "nope", "params": {}}, "unknown_op"),
        ({"id": "1", "op": "prompt.submit", "params": {}}, "missing_params"),
        (
            {"id": "1", "op": "ping", "params": {}, "protocol": "999"},
            "unsupported_protocol",
        ),
        ({"id": "", "op": "ping", "params": {}}, "invalid_request"),
    ],
)
def test_parse_request_rejects(payload: dict, code: str) -> None:
    with pytest.raises(TuiProtocolError) as caught:
        parse_request(payload)
    assert caught.value.code == code


def test_map_engine_event_keeps_unknown_events() -> None:
    known = map_engine_event(
        {"type": "message.delta", "delta": "hi", "run_id": "run_1"}, seq=3
    )
    assert known.op == "message.delta"
    assert known.seq == 3
    assert known.data["delta"] == "hi"

    unknown = map_engine_event({"type": "brand.new", "value": 7}, seq=4)
    assert unknown.op == "event"
    assert unknown.data == {"type": "brand.new", "value": 7}


async def test_connect_returns_protocol_snapshot(client: httpx.AsyncClient) -> None:
    response = await client.post("/tui/connect")
    assert response.status_code == 200
    body = response.json()
    assert body["protocol"] == TUI_PROTOCOL_VERSION
    assert body["connection_id"]
    assert body["principal"] == "local"
    assert isinstance(body["commands"], list)
    assert body["approvals"] == {"approvals": [], "cards": []}


async def test_rpc_discovery_ops(client: httpx.AsyncClient) -> None:
    ping = await rpc(client, "ping")
    assert ping["ok"] and ping["result"]["protocol"] == TUI_PROTOCOL_VERSION

    catalog = await rpc(client, "commands.catalog")
    assert catalog["ok"]
    names = {entry["name"] for entry in catalog["result"]["commands"]}
    assert "help" in names

    sessions = await rpc(client, "session.list")
    assert sessions["ok"] and sessions["result"]["sessions"] == []

    completions = await rpc(client, "complete.slash", {"query": "/he"})
    assert completions["ok"]
    assert any(item["name"] == "help" for item in completions["result"]["items"])


async def test_complete_path_lists_names_only(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    (tmp_path / "alpha.txt").write_text("secret contents")
    (tmp_path / "beta").mkdir()
    reply = await rpc(client, "complete.path", {"query": str(tmp_path) + "/"})
    assert reply["ok"]
    names = {item["name"] for item in reply["result"]["items"]}
    assert {"alpha.txt", "beta"} <= names
    assert all("secret" not in json.dumps(item) for item in reply["result"]["items"])


async def test_rpc_validation_is_a_reply_not_a_500(client: httpx.AsyncClient) -> None:
    reply = await rpc(client, "complete.slash", {})
    assert reply["ok"] is False
    assert reply["error"]["code"] == "missing_params"

    bad = await client.post(
        "/tui/rpc", json={"id": "x", "op": "nope", "params": {}}
    )
    assert bad.status_code == 200
    assert bad.json()["error"]["code"] == "unknown_op"


async def test_prompt_submit_streams_engine_events(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    connected = (await client.post("/tui/connect")).json()
    connection = connected["connection_id"]
    submitted = await rpc(
        client,
        "prompt.submit",
        {"message": "hello from the protocol test"},
        connection=connection,
    )
    assert submitted["ok"], submitted
    run_id = submitted["result"]["run_id"]

    seen: list[dict] = []
    async with client.stream(
        "GET",
        f"/tui/stream?connection_id={connection}&max_seconds=10",
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            seen.append(event)
            if event["op"] == "run.finished":
                break

    ops = [event["op"] for event in seen]
    assert ops[0] == "hello"
    assert "run.started" in ops
    assert "run.finished" in ops
    assert any(event.get("run_id") == run_id for event in seen[1:])


async def test_prompt_submit_requires_a_connection(client: httpx.AsyncClient) -> None:
    reply = await rpc(client, "prompt.submit", {"message": "hi"})
    assert reply["ok"] is False
    assert reply["error"]["code"] == "connection_required"


def test_ink_launcher_reports_missing_pieces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LEO_NODE", raising=False)
    monkeypatch.setenv("PATH", "")
    missing_node = ink_module.ink_unavailable_reason(bundle=tmp_path / "bundle.mjs")
    assert missing_node and "Node.js" in missing_node
    assert ink_module.launch_ink(bundle=tmp_path / "bundle.mjs") is None
    assert "Node.js" in capsys.readouterr().err

    bundle = tmp_path / "index.mjs"
    missing_bundle = ink_module.ink_unavailable_reason(bundle=bundle, node="/bin/sh")
    assert missing_bundle and "npm --prefix ui-tui" in missing_bundle

    bundle.write_text("// built\n")
    assert ink_module.ink_unavailable_reason(bundle=bundle, node="/bin/sh") is None


def test_ink_launch_forwards_protocol_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = tmp_path / "index.mjs"
    bundle.write_text("// built\n")
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\nexit 7\n")
    node.chmod(0o755)
    captured: dict[str, str] = {}

    import subprocess

    real_run = subprocess.run

    def fake_run(argv, env=None, check=False):  # noqa: ANN001 - mirrors subprocess
        captured.update(env or {})
        return real_run(argv, env=env, check=check)

    monkeypatch.setattr(ink_module.subprocess, "run", fake_run)
    code = ink_module.launch_ink(
        "conv_123", url="http://127.0.0.1:9999/", model="m", provider="p",
        bundle=bundle, node=str(node),
    )
    assert code == 7
    assert captured["LEO_TUI_API_URL"] == "http://127.0.0.1:9999"
    assert captured["LEO_TUI_PROTOCOL"] == TUI_PROTOCOL_VERSION
    assert captured["LEO_TUI_CONVERSATION"] == "conv_123"
