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
    assert body["theme"]["name"] == "leo"
    assert body["theme"]["styles"]["primary"]


async def test_connect_exposes_seed_derived_theme(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    offline_app.settings.display.seed_primary = "#ff0000"
    offline_app.settings.display.seed_background = "#000000"
    body = (await client.post("/tui/connect")).json()
    assert body["theme"]["name"] == "seed"
    assert body["theme"]["dark"] is True
    assert body["theme"]["styles"]["primary"].startswith("#")


async def test_connect_exposes_the_merged_ink_catalog(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    from leo.tui.strings import STRINGS

    offline_app.settings.display.language = "en-US"
    body = (await client.post("/tui/connect")).json()
    i18n = body["i18n"]
    assert i18n["language"] == "en"
    assert i18n["fallback"] == "en"
    assert i18n["languages"] == ["en"]
    ink = {key: value for key, value in STRINGS.items() if key.startswith("ink.")}
    assert i18n["strings"] == ink
    assert i18n["strings"]["ink.status.ready"]

    offline_app.settings.display.language = "zz-ZZ"
    unknown = (await client.post("/tui/connect")).json()
    assert unknown["i18n"]["language"] == "en"


async def test_rpc_discovery_ops(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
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

    skills = await rpc(client, "skills.list")
    assert skills["ok"]
    rows = skills["result"]["skills"]
    assert rows, "native skills are seeded, so the hub cannot be empty"
    assert {"name", "category", "description", "enabled", "status"} <= set(rows[0])
    assert all(isinstance(row["name"], str) and row["name"] for row in rows)

    from pathlib import Path
    from types import SimpleNamespace

    offline_app.settings.plugins.enabled = True
    offline_app.plugins = [
        SimpleNamespace(
            name="demo",
            version="1.0.0",
            description="Demo plugin",
            risk="low",
            tools=(),
            resolved_tools=("demo_tool",),
            channels=("telegram",),
            mcp_servers=("demo_mcp",),
            path=Path("/tmp/demo-plugin"),
        )
    ]
    offline_app.plugin_problems = [
        "warning: older manifest",
        "rejected: bad digest",
    ]
    plugins = await rpc(client, "plugins.list")
    assert plugins["ok"]
    body = plugins["result"]
    assert body["enabled"] is True
    assert body["warnings"] == ["warning: older manifest"]
    assert body["problems"] == ["rejected: bad digest"]
    assert body["plugins"] == [
        {
            "name": "demo",
            "version": "1.0.0",
            "description": "Demo plugin",
            "risk": "low",
            "tools": ["demo_tool"],
            "channels": ["telegram"],
            "mcp_servers": ["demo_mcp"],
            "path": "/tmp/demo-plugin",
        }
    ]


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


async def test_connect_and_mutating_rpc_reject_cross_site(
    client: httpx.AsyncClient,
) -> None:
    """A drive-by browser cannot allocate connections or start turns.

    CORS only hides the response from another origin; loopback POSTs still
    have their side effect, so the same origin guard as /approvals/.../resolve
    must front the mutating TUI routes.
    """
    evil_origin = await client.post(
        "/tui/connect", headers={"origin": "http://evil.example"}
    )
    assert evil_origin.status_code == 403
    cross_site = await client.post(
        "/tui/connect", headers={"sec-fetch-site": "cross-site"}
    )
    assert cross_site.status_code == 403

    connected = await client.post(
        "/tui/connect", headers={"origin": "http://test"}
    )
    assert connected.status_code == 200
    connection = connected.json()["connection_id"]
    blocked_turn = await client.post(
        "/tui/rpc",
        json={
            "id": "guard-1",
            "op": "prompt.submit",
            "params": {"message": "drive by"},
        },
        headers={
            "x-tui-connection": connection,
            "origin": "http://evil.example",
        },
    )
    assert blocked_turn.status_code == 403

    blocked_select = await client.post(
        "/tui/rpc",
        json={
            "id": "guard-2",
            "op": "models.select",
            "params": {"provider": "mock"},
        },
        headers={
            "x-tui-connection": connection,
            "origin": "http://evil.example",
        },
    )
    assert blocked_select.status_code == 403
    open_catalog = await client.post(
        "/tui/rpc",
        json={"id": "guard-3", "op": "models.catalog", "params": {}},
        headers={"origin": "http://evil.example"},
    )
    assert open_catalog.status_code == 200


async def test_rpc_resolves_command_approval_with_binding(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    from leo import db
    from leo.contracts import RiskLevel

    decision = await offline_app.permissions.authorize(
        "learning:engine", "learning.note", None, RiskLevel.HIGH
    )
    approval_id = decision.approval_id
    assert approval_id

    blind = await rpc(
        client,
        "approval.resolve",
        {"approval_id": approval_id, "approved": True},
    )
    assert blind["ok"] is False
    assert blind["error"]["detail"]["status"] == 409

    wrong = await rpc(
        client,
        "approval.resolve",
        {
            "approval_id": approval_id,
            "approved": True,
            "confirm_action": "not-the-action",
        },
    )
    assert wrong["ok"] is False
    assert wrong["error"]["detail"]["status"] == 409
    row = await db.fetchone("SELECT status FROM approvals WHERE id=?", (approval_id,))
    assert row["status"] == "pending"

    approved = await rpc(
        client,
        "approval.resolve",
        {
            "approval_id": approval_id,
            "approved": True,
            "confirm_action": "learning.note",
        },
    )
    assert approved["ok"] is True
    assert approved["result"]["allowed"] is True


async def test_rpc_schedule_choice_requires_shown_digest(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    card = await offline_app.permissions.create_schedule_card(
        kind="schedule_create",
        body='Schedule "Water" (every day at 8am): Drink water.',
        proposal_digest="tui-digest",
        requested_by="chat:web",
        conversation_id="conv-tui",
    )
    no_digest = await rpc(
        client,
        "approval.resolve",
        {"approval_id": card.approval_id, "choice": "once"},
    )
    assert no_digest["ok"] is False
    assert no_digest["error"]["detail"]["status"] == 409
    assert "choice and confirm_proposal_digest" in no_digest["error"]["message"]


async def test_rpc_approval_tell_steers_then_denies(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    from leo import db
    from leo.contracts import RiskLevel

    decision = await offline_app.permissions.authorize(
        "learning:engine",
        "learning.note",
        None,
        RiskLevel.HIGH,
        conversation_id="conv_tell",
    )
    approval_id = decision.approval_id

    wrong = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": approval_id,
            "instruction": "use a safer command",
            "conversation_id": "conv_tell",
            "confirm_action": "not-the-action",
        },
    )
    assert wrong["ok"] is False
    assert wrong["error"]["detail"]["status"] == 409
    assert await db.fetchone(
        "SELECT 1 FROM turn_steers WHERE conversation_id=?", ("conv_tell",)
    ) is None, "a refused tell must not queue a steer"

    mismatch = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": approval_id,
            "instruction": "use a safer command",
            "conversation_id": "conv_other",
            "confirm_action": "learning.note",
        },
    )
    assert mismatch["ok"] is False
    assert mismatch["error"]["detail"]["status"] == 409

    told = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": approval_id,
            "instruction": "use a safer command",
            "conversation_id": "conv_tell",
            "confirm_action": "learning.note",
        },
    )
    assert told["ok"], told
    assert told["result"]["steer"]["ok"] is True
    steer = await db.fetchone(
        "SELECT content FROM turn_steers WHERE conversation_id=? "
        "ORDER BY created_at DESC LIMIT 1",
        ("conv_tell",),
    )
    assert steer["content"] == "use a safer command"
    row = await db.fetchone("SELECT status FROM approvals WHERE id=?", (approval_id,))
    assert row["status"] == "denied"

    again = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": approval_id,
            "instruction": "again",
            "conversation_id": "conv_tell",
            "confirm_action": "learning.note",
        },
    )
    assert again["ok"] is False
    assert again["error"]["detail"]["status"] == 409
    count = await db.fetchone(
        "SELECT COUNT(*) AS count FROM turn_steers WHERE conversation_id=?",
        ("conv_tell",),
    )
    assert count["count"] == 1, "an already-denied card must not steer again"

    empty = await rpc(
        client,
        "approval.tell",
        {"approval_id": approval_id, "instruction": "   ", "conversation_id": "c"},
    )
    assert empty["ok"] is False
    assert empty["error"]["code"] == "missing_params"


async def test_rpc_approval_tell_on_a_schedule_card(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    from leo import db

    card = await offline_app.permissions.create_schedule_card(
        kind="schedule_create",
        body='Schedule "Water" (every day at 8am): Drink water.',
        proposal_digest="tell-digest",
        requested_by="chat:web",
        conversation_id="conv_tell_sched",
    )
    no_digest = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": card.approval_id,
            "instruction": "not at 8am",
            "conversation_id": "conv_tell_sched",
        },
    )
    assert no_digest["ok"] is False
    assert no_digest["error"]["detail"]["status"] == 409
    assert await db.fetchone(
        "SELECT 1 FROM turn_steers WHERE conversation_id=?",
        ("conv_tell_sched",),
    ) is None, "the digest check must happen before steering"

    await offline_app.permissions.present_schedule_card(
        card.approval_id, surface="tui"
    )
    await offline_app.permissions.acknowledge_schedule_card(
        card.approval_id, surface="tui"
    )
    told = await rpc(
        client,
        "approval.tell",
        {
            "approval_id": card.approval_id,
            "instruction": "not at 8am",
            "conversation_id": "conv_tell_sched",
            "confirm_proposal_digest": "tell-digest",
        },
    )
    assert told["ok"], told
    row = await db.fetchone(
        "SELECT status FROM approvals WHERE id=?", (card.approval_id,)
    )
    assert row["status"] == "denied"
    steer = await db.fetchone(
        "SELECT content FROM turn_steers WHERE conversation_id=?",
        ("conv_tell_sched",),
    )
    assert steer["content"] == "not at 8am"


async def test_rpc_cancels_a_live_run(
    client: httpx.AsyncClient,
    offline_app: LeoApp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    async def hanging(*args, **kwargs):  # noqa: ANN002, ANN003 - engine-shaped
        yield {"type": "run.started", "run_id": "run_engine", "seq": 0}
        await asyncio.sleep(3600)

    monkeypatch.setattr(offline_app, "ask_stream", hanging)
    connection = (await client.post("/tui/connect")).json()["connection_id"]
    submitted = await rpc(
        client,
        "prompt.submit",
        {"message": "slow turn"},
        connection=connection,
    )
    assert submitted["ok"], submitted
    run_id = submitted["result"]["run_id"]

    cancelled = await rpc(
        client, "prompt.cancel", {"run_id": run_id}, connection=connection
    )
    assert cancelled["ok"] is True
    assert cancelled["result"]["status"] == "cancelling"

    for _ in range(5):
        await asyncio.sleep(0)
    live = tui_routes._HUB.get(connection)
    assert live is not None
    assert run_id not in live.tasks


async def test_session_resume_hydrates_a_bounded_feed(
    client: httpx.AsyncClient,
) -> None:
    """Resume carries the transcript tail; tool rows stay bounded and paged."""
    from leo import db
    from leo.contracts import utcnow

    conversation_id = "conv_tui_feed"
    stamp = utcnow()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (conversation_id, "cli", "feed test", stamp, stamp),
    )
    for role, content in (
        ("user", "read the big file"),
        ("assistant", "on it"),
        (
            "tool",
            json.dumps({
                "name": "read_file",
                "success": True,
                "output": {"text": "x" * 500_000},
            }),
        ),
    ):
        await db.execute(
            "INSERT INTO messages(conversation_id, role, content, metadata, created_at) "
            "VALUES(?,?,?,?,?)",
            (conversation_id, role, content, "{}", stamp),
        )

    resumed = await rpc(client, "session.resume", {"conversation_id": conversation_id})
    assert resumed["ok"], resumed
    feed = resumed["result"]["feed"]
    assert feed["conversation_id"] == conversation_id
    assert [message["role"] for message in feed["messages"]] == [
        "user",
        "assistant",
        "tool",
    ]
    tool_content = feed["messages"][2]["content"]
    assert "truncated" in tool_content
    assert len(tool_content) < 100_000
    latest_id = feed["latest_id"]

    incremental = await rpc(
        client,
        "session.feed",
        {"conversation_id": conversation_id, "after_id": latest_id},
    )
    assert incremental["ok"]
    assert incremental["result"]["feed"]["messages"] == []

    missing = await rpc(
        client, "session.resume", {"conversation_id": "conv_does_not_exist"}
    )
    assert missing["ok"] is False
    assert missing["error"]["code"] == "not_found"


async def test_clarify_respond_resolves_a_pending_request(
    client: httpx.AsyncClient,
) -> None:
    import asyncio

    from leo.interfaces import tui_routes

    connection_id = (await client.post("/tui/connect")).json()["connection_id"]
    connection = tui_routes._HUB.get(connection_id)
    assert connection is not None
    future = asyncio.get_running_loop().create_future()
    connection.requests["req_1"] = future
    reply = await rpc(
        client,
        "clarify.respond",
        {"request_id": "req_1", "answer": "yes"},
        connection=connection_id,
    )
    assert reply["ok"], reply
    assert await future == "yes"
    assert "yes" not in json.dumps(reply["result"])

    long_future = asyncio.get_running_loop().create_future()
    connection.requests["req_long"] = long_future
    too_long = await rpc(
        client,
        "clarify.respond",
        {"request_id": "req_long", "answer": "x" * 4001},
        connection=connection_id,
    )
    assert too_long["ok"] is False
    assert too_long["error"]["code"] == "answer_too_long"
    assert long_future.done() is False
    connection.requests.pop("req_long", None)

    missing = await rpc(
        client,
        "clarify.respond",
        {"request_id": "req_1"},
        connection=connection_id,
    )
    assert missing["ok"] is False
    assert missing["error"]["code"] == "not_found"


async def test_ask_operator_tool_uses_the_turn_requester() -> None:
    from leo.tools.operator_request_tools import (
        ask_operator,
        reset_operator_requester,
        set_operator_requester,
    )

    unavailable = await ask_operator({"question": "which?"})
    assert unavailable["success"] is False

    seen: dict = {}

    async def requester(*, question: str, options: list[str]) -> str:
        seen.update(question=question, options=options)
        return "the answer"

    token = set_operator_requester(requester)
    try:
        result = await ask_operator(
            {"question": "which?", "options": ["a", "b"]}
        )
    finally:
        reset_operator_requester(token)
    assert result == {"success": True, "answer": "the answer"}
    assert seen == {"question": "which?", "options": ["a", "b"]}


def test_operator_request_deadline_exceeds_the_request_timeout() -> None:
    from leo.tools.operator_request_tools import REQUEST_TIMEOUT_SECONDS, SPEC

    assert SPEC.timeout_seconds > REQUEST_TIMEOUT_SECONDS


async def test_operator_requester_publishes_cancellation() -> None:
    import asyncio

    from leo.interfaces import tui_routes

    class FakeConnection:
        def __init__(self) -> None:
            self.requests: dict = {}
            self.conversation_id = "conv_tell"
            self.closed = False
            self.published: list[tuple[str, dict]] = []

        def publish(self, op, data=None, **kwargs):  # noqa: ANN001
            self.published.append((op, dict(data or {})))

    connection = FakeConnection()
    requester = tui_routes._operator_requester(connection, "run_1")
    task = asyncio.create_task(requester(question="pick one", options=[]))
    await asyncio.sleep(0)
    assert connection.published[0][0] == "clarify.request"
    request_id = connection.published[0][1]["request_id"]
    assert request_id in connection.requests

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (
        "clarify.cancelled",
        {"request_id": request_id, "reason": "turn_cancelled", "secret": False},
    ) in connection.published
    assert request_id not in connection.requests


async def test_protected_requester_uses_the_masked_clarify_envelope() -> None:
    import asyncio

    from leo.interfaces import tui_routes
    from leo.security.protected_input import SecretValue

    class FakeConnection:
        def __init__(self) -> None:
            self.requests: dict = {}
            self.conversation_id = "conv_secret"
            self.closed = False
            self.published: list[tuple[str, dict]] = []

        def publish(self, op, data=None, **kwargs):  # noqa: ANN001
            self.published.append((op, dict(data or {})))

    connection = FakeConnection()
    requester = tui_routes._protected_requester(connection, "run_s")
    task = asyncio.create_task(requester(prompt="sudo password", purpose="sudo"))
    await asyncio.sleep(0)
    op, data = connection.published[0]
    assert op == "clarify.request"
    assert data["secret"] is True
    assert data["options"] == []
    assert "sudo password" in data["question"]
    request_id = data["request_id"]
    connection.requests[request_id].set_result("hunter2")
    secret = await task
    assert isinstance(secret, SecretValue)
    assert bytes(secret.view()) == b"hunter2"
    secret.destroy()
    # Nothing published ever carried the answer.
    assert "hunter2" not in repr(connection.published)


async def test_protected_requester_cancels_on_an_empty_answer() -> None:
    import asyncio

    from leo.interfaces import tui_routes
    from leo.security.protected_input import ProtectedInputCancelled

    class FakeConnection:
        def __init__(self) -> None:
            self.requests: dict = {}
            self.conversation_id = None
            self.closed = False
            self.published: list[tuple[str, dict]] = []

        def publish(self, op, data=None, **kwargs):  # noqa: ANN001
            self.published.append((op, dict(data or {})))

    connection = FakeConnection()
    requester = tui_routes._protected_requester(connection, "run_s")
    task = asyncio.create_task(requester(prompt="password", purpose="sudo"))
    await asyncio.sleep(0)
    request_id = connection.published[0][1]["request_id"]
    connection.requests[request_id].set_result("")
    with pytest.raises(ProtectedInputCancelled):
        await task


async def test_line_mode_refuses_protected_input_without_touching_the_queue() -> None:
    import asyncio

    from leo.interfaces.tui import ChatTUI
    from leo.security.protected_input import ProtectedInputUnavailable

    class FakeApp:
        settings = None

    tui = ChatTUI(FakeApp())
    tui._lines = asyncio.Queue()
    tui._lines.put_nowait("a queued ordinary message")
    with pytest.raises(ProtectedInputUnavailable):
        await tui._prompt_secret(prompt="sudo password")
    # The competing interrupt watcher owns that queue; nothing was consumed.
    assert tui._lines.get_nowait() == "a queued ordinary message"


async def test_line_mode_does_not_advertise_a_protected_prompt() -> None:
    from leo.interfaces.tui import ChatTUI
    from leo.security.protected_input import protected_requester_available

    seen: list[bool] = []

    class FakeApp:
        settings = None

        async def ask_stream(self, *args, **kwargs):
            # The executor's protected-prompt gate reads this very check.
            seen.append(protected_requester_available())
            yield {"type": "run.finished", "status": "completed"}

    tui = ChatTUI(FakeApp())
    async for _event in tui._ask_events("hi"):
        pass
    assert seen == [False]
    assert tui._protected_prompt_available() is False


async def test_interactive_secret_prompt_is_bounded_and_empty_declines() -> None:
    import asyncio
    from types import SimpleNamespace

    from leo.interfaces.tui_interactive import InteractiveTUI, _SecretPrompt
    from leo.security.protected_input import (
        MAX_SECRET_CHARS,
        ProtectedInputCancelled,
    )
    from leo.tui.keys import Key

    future = asyncio.get_running_loop().create_future()
    stub = SimpleNamespace(_secret=_SecretPrompt(question="pw", future=future))
    await InteractiveTUI._secret_key(
        stub, Key(kind="paste", text="x" * (MAX_SECRET_CHARS + 100))
    )
    assert len(stub._secret.buffer) == MAX_SECRET_CHARS
    await InteractiveTUI._secret_key(stub, Key(kind="key", name="enter"))
    capped = await future
    assert len(capped) == MAX_SECRET_CHARS
    capped.destroy()

    declined = asyncio.get_running_loop().create_future()
    stub = SimpleNamespace(_secret=_SecretPrompt(question="pw", future=declined))
    await InteractiveTUI._secret_key(stub, Key(kind="key", name="enter"))
    with pytest.raises(ProtectedInputCancelled):
        await declined

    keep = asyncio.get_running_loop().create_future()
    stub = SimpleNamespace(_secret=_SecretPrompt(question="pw", future=keep))
    await InteractiveTUI._secret_key(stub, Key(kind="text", text="hunter2"))
    await InteractiveTUI._secret_key(stub, Key(kind="key", name="enter"))
    secret = await keep
    assert bytes(secret.view()) == b"hunter2"
    secret.destroy()


async def test_rpc_model_catalog_and_select(
    client: httpx.AsyncClient,
    offline_app: LeoApp,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = tmp_path / "leo.yaml"
    config.write_text("models:\n  default: mock\n", encoding="utf-8")
    monkeypatch.setenv("LEO_CONFIG", str(config))

    catalog = await rpc(client, "models.catalog")
    assert catalog["ok"], catalog
    body = catalog["result"]
    assert body["current"] == "mock"
    assert body["providers"]["mock"]["model"] == "mock-1"
    assert any(row["members"] == ["mock"] for row in body["rows"])
    assert "medium" in body["efforts"]

    chosen = await rpc(
        client,
        "models.select",
        {"provider": "mock", "reasoning_effort": "high"},
    )
    assert chosen["ok"], chosen
    assert chosen["result"]["default_provider"] == "mock"
    assert chosen["result"]["persisted"] is True
    selection = await offline_app.reasoning_selection(None)
    assert selection["effort"] == "high"
    assert selection["effort_source"] == "global"
    assert "default: mock" in config.read_text(encoding="utf-8")

    # A per-provider config effort must not silently outrank the picker: the
    # session override is what the turn request actually carries.
    offline_app.settings.models.providers["mock"].reasoning_effort = "low"
    session_pick = await rpc(
        client,
        "models.select",
        {
            "provider": "mock",
            "reasoning_effort": "high",
            "conversation_id": "conv_picker",
        },
    )
    assert session_pick["ok"], session_pick
    session = await offline_app.reasoning_selection("conv_picker")
    assert session["effort"] == "high"
    assert session["effort_source"] == "session"
    reopened = await rpc(
        client, "models.catalog", {"conversation_id": "conv_picker"}
    )
    entry = reopened["result"]["providers"]["mock"]
    assert entry["effective_effort"] == "high"
    assert entry["effective_source"] == "session"

    cleared = await rpc(
        client,
        "models.select",
        {
            "provider": "mock",
            "reasoning_effort": "default",
            "conversation_id": "conv_picker",
        },
    )
    assert cleared["ok"], cleared
    after = await offline_app.reasoning_selection("conv_picker")
    assert after["effort_source"] != "session"
    reopened_after = await rpc(
        client, "models.catalog", {"conversation_id": "conv_picker"}
    )
    # "default (inherit)" clears only the session scope; the status line now
    # reports what remains, and the reopened catalog highlights it.
    remaining = reopened_after["result"]["providers"]["mock"]
    assert remaining["effective_effort"] == "high"
    assert remaining["effective_source"] == "global"

    bad_effort = await rpc(
        client, "models.select", {"provider": "mock", "reasoning_effort": "nope"}
    )
    assert bad_effort["ok"] is False
    assert bad_effort["error"]["detail"]["status"] == 400

    missing = await rpc(client, "models.select", {"provider": "no-such-model"})
    assert missing["ok"] is False
    assert missing["error"]["detail"]["status"] == 404


async def test_rpc_tasks_plan_for_a_conversation(
    client: httpx.AsyncClient, offline_app: LeoApp
) -> None:
    from leo import db
    from leo.tools import task_tools

    created = await task_tools._create(
        {"objective": "Ship it", "plan": ["read", "edit", "test"]},
        {
            "services": {"tasks": offline_app.tasks},
            "origin_context": {
                "channel": "cli",
                "target": "",
                "conversation_id": "conv_plan",
            },
        },
    )
    task_id = created["task_id"]
    reply = await rpc(client, "tasks.plan", {"conversation_id": "conv_plan"})
    assert reply["ok"], reply
    task = reply["result"]["task"]
    assert task["id"] == task_id
    assert task["plan"] == ["read", "edit", "test"]
    assert task["status"] == "created"

    # A finished task is a receipt, not a live panel.
    await db.execute("UPDATE tasks SET status='completed' WHERE id=?", (task_id,))
    empty = await rpc(client, "tasks.plan", {"conversation_id": "conv_plan"})
    assert empty["result"]["task"] is None

    unbound = await rpc(client, "tasks.plan")
    assert unbound["ok"] is False
    assert unbound["error"]["code"] == "conversation_required"


async def test_rpc_agents_tree_links_task_lineage(client: httpx.AsyncClient) -> None:
    from leo import db
    from leo.contracts import utcnow

    stamp = utcnow()
    for task_id, parent in (("t_root", ""), ("t_child", "t_root")):
        await db.execute(
            "INSERT INTO tasks(id,objective,status,owner_agent,created_at,updated_at,metadata) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                task_id,
                f"job {task_id}",
                "running",
                "planner",
                stamp,
                stamp,
                json.dumps({"parent_task_id": parent} if parent else {}),
            ),
        )
    for run_id, task_id in (("r_root", "t_root"), ("r_child", "t_child")):
        await db.execute(
            "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at,metadata) "
            "VALUES(?,?,?,?,?,?)",
            (run_id, "planner", task_id, "completed", stamp, "{}"),
        )

    tree = await rpc(client, "agents.tree", {"limit": 10})
    assert tree["ok"], tree
    nodes = {node["id"]: node for node in tree["result"]["nodes"]}
    assert nodes["r_root"]["task_id"] == "t_root"
    assert nodes["r_root"]["label"] == "job t_root"
    assert nodes["r_child"]["parent_task_id"] == "t_root"


async def test_rpc_checkpoints_save_list_and_fork(
    client: httpx.AsyncClient,
) -> None:
    from leo import db
    from leo.contracts import utcnow

    conversation_id = "conv_tui_checkpoints"
    await _seed_conversation(
        conversation_id, [("user", "one"), ("assistant", "two")]
    )
    saved = await rpc(
        client,
        "checkpoint.save",
        {"conversation_id": conversation_id, "label": "first"},
    )
    assert saved["ok"], saved
    checkpoint = saved["result"]["checkpoint"]
    listed = await rpc(
        client, "checkpoint.list", {"conversation_id": conversation_id}
    )
    assert [row["id"] for row in listed["result"]["checkpoints"]] == [
        checkpoint["id"]
    ]

    await db.execute(
        "INSERT INTO messages(conversation_id, role, content, metadata, created_at) "
        "VALUES(?,?,?,?,?)",
        (conversation_id, "user", "three", "{}", utcnow()),
    )
    rewound = await rpc(
        client,
        "checkpoint.rewind",
        {
            "conversation_id": conversation_id,
            "checkpoint_id": checkpoint["id"],
        },
    )
    assert rewound["ok"], rewound
    forked = rewound["result"]["conversation_id"]
    assert forked != conversation_id
    copied = await db.fetchone(
        "SELECT COUNT(*) AS count FROM messages WHERE conversation_id=?",
        (forked,),
    )
    original = await db.fetchone(
        "SELECT COUNT(*) AS count FROM messages WHERE conversation_id=?",
        (conversation_id,),
    )
    assert copied["count"] == 2
    assert original["count"] == 3, "rewind forks, it never truncates"


async def test_rpc_checkpoint_errors_are_truthful(
    client: httpx.AsyncClient,
) -> None:
    from leo import db
    from leo.contracts import utcnow

    missing = await rpc(
        client, "checkpoint.list", {"conversation_id": "conv_missing"}
    )
    assert missing["ok"] is False
    assert missing["error"]["code"] == "not_found"

    empty_id = "conv_tui_empty"
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (empty_id, "cli", "empty", utcnow(), utcnow()),
    )
    empty = await rpc(client, "checkpoint.save", {"conversation_id": empty_id})
    assert empty["ok"] is False
    assert empty["error"]["code"] == "empty_conversation"

    bad_rewind = await rpc(
        client,
        "checkpoint.rewind",
        {"conversation_id": empty_id, "checkpoint_id": 999},
    )
    assert bad_rewind["ok"] is False
    assert bad_rewind["error"]["code"] == "not_found"

    missing_rewind = await rpc(
        client,
        "checkpoint.rewind",
        {"conversation_id": "conv_missing", "checkpoint_id": 1},
    )
    assert missing_rewind["ok"] is False
    assert missing_rewind["error"]["message"] == "conversation not found"

    no_binding = await rpc(client, "checkpoint.list")
    assert no_binding["ok"] is False
    assert no_binding["error"]["code"] == "conversation_required"


async def _seed_conversation(conversation_id: str, contents: list[tuple[str, str]]) -> None:
    from leo import db
    from leo.contracts import utcnow

    stamp = utcnow()
    await db.execute(
        "INSERT INTO conversations(id, channel, subject, created_at, updated_at) "
        "VALUES(?,?,?,?,?)",
        (conversation_id, "cli", "feed test", stamp, stamp),
    )
    for role, content in contents:
        await db.execute(
            "INSERT INTO messages(conversation_id, role, content, metadata, created_at) "
            "VALUES(?,?,?,?,?)",
            (conversation_id, role, content, "{}", stamp),
        )


async def test_session_feed_pages_forward_oldest_first(
    client: httpx.AsyncClient,
) -> None:
    conversation_id = "conv_tui_pages"
    await _seed_conversation(
        conversation_id, [("user", f"m{index}") for index in range(1, 6)]
    )

    first = await rpc(
        client, "session.feed", {"conversation_id": conversation_id, "limit": 2}
    )
    assert first["ok"], first
    page = first["result"]["feed"]
    assert [message["content"] for message in page["messages"]] == ["m1", "m2"]
    assert page["has_more"] is True

    second = await rpc(
        client,
        "session.feed",
        {"conversation_id": conversation_id, "after_id": page["next_cursor"], "limit": 2},
    )
    page = second["result"]["feed"]
    assert [message["content"] for message in page["messages"]] == ["m3", "m4"]
    assert page["has_more"] is True

    third = await rpc(
        client,
        "session.feed",
        {"conversation_id": conversation_id, "after_id": page["next_cursor"], "limit": 2},
    )
    page = third["result"]["feed"]
    assert [message["content"] for message in page["messages"]] == ["m5"]
    assert page["has_more"] is False


async def test_session_feed_unknown_conversation(client: httpx.AsyncClient) -> None:
    reply = await rpc(client, "session.feed", {"conversation_id": "conv_missing"})
    assert reply["ok"] is False
    assert reply["error"]["code"] == "not_found"


async def test_session_feed_redacts_credentials_for_local_principal(
    client: httpx.AsyncClient,
) -> None:
    conversation_id = "conv_tui_redact"
    await _seed_conversation(
        conversation_id, [("assistant", "here is a key ghp_ABCDEFGHIJ")]
    )
    reply = await rpc(client, "session.feed", {"conversation_id": conversation_id})
    assert reply["ok"], reply
    content = reply["result"]["feed"]["messages"][0]["content"]
    assert "ghp_ABCDEFGHIJ" not in content
    assert "[REDACTED]" in content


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
