"""Simulated device provider with real command, button and model routing."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from leo import codex_device as device
from leo.commands import create_registry
from leo.config import Settings
from leo.contracts import ModelRequest
from leo.core import LeoApp
from leo.gateway import device_login as login
from leo.gateway.callbacks import handle_tap
from leo.models import codex_device as provider
from leo.models.provider import ModelError
from leo.models.router import ModelRouter


class Fake(device.Server):
    def __init__(self):
        self.calls = []
        self.events = asyncio.Queue()
        self.connected = False
        self.link = "https://auth.openai.com/codex/device"

    async def rpc(self, method, **kwargs):
        self.calls.append((method, kwargs))
        if method == "account/read":
            return {"account": {"type": "chatgpt"} if self.connected else None}
        if method == "account/login/start":
            assert kwargs == {"type": "chatgptDeviceCode"}
            return {"loginId": "attempt", "verificationUrl": self.link, "userCode": "TEST-1234"}
        if method == "account/logout":
            self.connected = False
        if method == "account/rateLimits/read":
            return {"rateLimits": {"primary": {"usedPercent": 21, "windowDurationMins": 300}}}
        if method == "model/list":
            return {"data": [{"model": "test", "displayName": "Test"},
                             {"model": "hidden", "hidden": True}]}
        if method == "thread/start":
            assert kwargs["environments"] == [] and kwargs["approvalPolicy"] == "never"
            return {"thread": {"id": "t"}}
        if method == "turn/start":
            return {"turn": {"id": "run"}}
        return {}

    async def event(self):
        return await self.events.get()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = tmp_path / "leo.yaml"
    cfg.write_text("models:\n  default: mock\n  providers:\n    mock: {kind: mock, model: offline}\n"
                   "channels:\n  policies:\n    telegram: {allow: ['123']}\n")
    monkeypatch.setenv("LEO_CONFIG", str(cfg))
    monkeypatch.setenv("LEO_PATHS_DATA", str(tmp_path))
    monkeypatch.delenv("LEO_TELEGRAM_OWNER_ID", raising=False)
    monkeypatch.setattr(device, "_directory", lambda _: tmp_path)
    runtime = Fake()

    @asynccontextmanager
    async def server(data, *args, **kwargs):
        device.home(data).mkdir(exist_ok=True)
        yield runtime

    monkeypatch.setattr(login, "server", server)
    monkeypatch.setattr(provider, "server", server)
    adapter = SimpleNamespace(send=AsyncMock(return_value={"message_id": "44"}),
                              delete_message=AsyncMock(return_value=True),
                              answer_callback_query=AsyncMock())
    return Settings.load(), adapter, runtime


async def start(settings, adapter):
    app = SimpleNamespace(settings=settings, gateway=SimpleNamespace(adapters={"telegram": adapter}))
    result = await LeoApp._gateway_reply(app, {"text": "/chatgpt login", "channel": "telegram",
                                             "sender_id": "123", "reply_target": "123"})
    assert result["delivered"] and "TEST-1234" not in str(result)
    await asyncio.sleep(0)
    return login._pending.get(settings.paths.data.resolve())


async def tap(settings, adapter, button):
    return await handle_tap("telegram", {"data": button, "chat_id": "123", "sender_id": "123",
                                         "callback_id": "tap"}, settings=settings, permissions=None,
                            adapters={"telegram": adapter})


async def test_telegram_device_to_worker_and_logout(setup):
    settings, adapter, runtime = setup
    router = ModelRouter(settings)
    attempt = await start(settings, adapter)
    card = adapter.send.await_args
    assert card.kwargs["plain_text"] is False
    assert "🔑 `TEST-1234`" in card.args[1] and "⏳" in card.args[1]
    assert card.kwargs["reply_markup"]["inline_keyboard"][0][0]["url"] == runtime.link
    await login.handle(settings, adapter, "telegram", "123", "123", "/chatgpt login")
    assert "pending" in adapter.send.await_args.args[1]
    assert adapter.send.await_args.kwargs["plain_text"] is True
    await runtime.events.put(("account/login/completed", {"loginId": "other", "success": True}))
    await asyncio.sleep(0)
    assert not attempt.task.done()
    runtime.connected = True
    await runtime.events.put(("account/login/completed", {"loginId": "attempt", "success": True}))
    await asyncio.wait_for(attempt.task, 2)
    adapter.delete_message.assert_awaited_once_with("123", "44")
    assert "✅" in adapter.send.await_args.args[1]
    assert await tap(settings, adapter, "gpt:usage")
    assert "21%" in adapter.send.await_args.args[1]
    await tap(settings, adapter, "gpt:models")
    menu = adapter.send.await_args.kwargs["reply_markup"]["inline_keyboard"]
    assert len(menu) == 1 and menu[0][0]["callback_data"] == "mdl:leo-codex-test"
    app = SimpleNamespace(settings=settings, router=router)
    result = await create_registry().dispatch("/model leo-codex-test", app=app, surface="chat",
                                               principal="chat", channel="telegram")
    assert result.success and Settings.load().models.default == "leo-codex-test"
    request = ModelRequest(messages=[{"role": "user", "content": "hello"}], tools=[{"name": "read"}])
    for event in [
        ("thread/tokenUsage/updated", {"tokenUsage": {"total": {"inputTokens": 42, "outputTokens": 8}}}),
        ("item/completed", {"item": {"type": "agentMessage", "text": json.dumps({
            "answer": "", "calls": [{"name": "read", "arguments": "{}"}]})}}),
        ("turn/completed", {"turn": {"id": "run", "status": "completed"}}),
    ]:
        await runtime.events.put(event)
    result = await router.complete(request)
    assert result.usage.input_tokens == 42 and result.tool_calls[0]["name"] == "read"
    await tap(settings, adapter, "gpt:logout")
    with pytest.raises(ModelError, match="Reconnect"):
        await router.complete(request)
    assert not login._pending
    await router.aclose()


async def test_cancel_and_stale_button(setup):
    settings, adapter, runtime = setup
    attempt = await start(settings, adapter)
    await tap(settings, adapter, "gpt:cancel:old")
    assert not attempt.task.done()
    await tap(settings, adapter, "gpt:cancel:" + attempt.nonce)
    assert ("account/login/cancel", {"loginId": "attempt"}) in runtime.calls
    assert not login._pending
    adapter.delete_message.assert_awaited_once()
    assert "❌" in adapter.send.await_args.args[1]


@pytest.mark.parametrize(("sender", "target"), [("987", "987"), ("123", "-100"), ("", "123")])
async def test_no_device_prompt_for_groups_or_unknown_senders(setup, sender, target):
    settings, adapter, runtime = setup
    assert await login.handle(settings, adapter, "telegram", sender, target, "/chatgpt login")
    assert not runtime.calls and not login._pending
    result = await create_registry().dispatch("/chatgpt login", app=SimpleNamespace(settings=settings),
                                              surface="chat", principal="local", channel="telegram")
    assert not result.success and not login._pending


async def test_multi_user_allowlist_requires_owner(setup, monkeypatch):
    settings, adapter, runtime = setup
    settings.channels.policies["telegram"].allow.append("456")
    assert not login.owner(settings, "telegram", "123", "123")
    monkeypatch.setenv("LEO_TELEGRAM_OWNER_ID", "123")
    assert login.owner(settings, "telegram", "123", "123")
    assert not login.owner(settings, "telegram", "456", "456")


async def test_reject_untrusted_url(setup):
    settings, adapter, runtime = setup
    runtime.link = "https://auth.openai.com.example.org/"
    await start(settings, adapter)
    assert "TEST-1234" not in str(adapter.send.await_args)
    assert not login._pending


async def test_split_gateway_keeps_card_out_of_worker_queue(setup, monkeypatch):
    from leo.gateway import server as gateway
    from leo.integrations.messaging import NormalizedMessage

    settings, adapter, runtime = setup
    message = NormalizedMessage(channel="telegram", sender="Alice", sender_id="123",
                                conversation_ref="123", text="/chatgpt login")
    adapter.credential_env = ()
    adapter.poll = AsyncMock(return_value=[message])
    store = SimpleNamespace(admit=AsyncMock())
    monkeypatch.setattr(gateway, "polling_channels", lambda: ["telegram"])
    monkeypatch.setattr(gateway, "implements_polling", lambda a: True)
    task = asyncio.create_task(gateway.poll_loop(store, {"telegram": adapter}, interval=10))
    try:
        async with asyncio.timeout(3):
            while not adapter.send.await_count:
                await asyncio.sleep(0.01)
        assert "TEST-1234" in adapter.send.await_args.args[1]
        store.admit.assert_not_awaited()
        await login.handle(settings, adapter, "telegram", "123", "123", "/chatgpt cancel")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_terminal_and_other_verified_private_routes(setup):
    from leo.config import ChannelPolicyConfig

    settings, adapter, runtime = setup
    cfg = settings.channels.policies
    for channel, target in [("discord", "832"), ("slack", "D832"), ("whatsapp", "123")]:
        cfg[channel] = ChannelPolicyConfig(allow=["123"])
        assert login.owner(settings, channel, "123", target, True)
    assert not login.owner(settings, "slack", "123", "C832", True)
    assert not login.owner(settings, "discord", "123", "832", False)
    runtime.connected = True
    router = ModelRouter(settings)
    app = SimpleNamespace(settings=settings, router=router)
    result = await create_registry().dispatch("/chatgpt models", app=app, surface="cli", principal="local")
    assert "leo-codex-test" in result.message and "leo-codex-test" in router.providers
    await router.aclose()


async def test_expiration_erases_prompt_and_does_not_activate(setup):
    settings, adapter, runtime = setup
    attempt = await start(settings, adapter)
    await runtime.events.put(("account/login/completed", {"loginId": "attempt", "success": False}))
    await asyncio.wait_for(attempt.task, 2)
    adapter.delete_message.assert_awaited_once()
    assert "expired" in adapter.send.await_args.args[1]
    assert not login._pending and not device.catalog(settings.paths.data)


async def test_telegram_device_code_markdown_payload(setup, monkeypatch):
    import httpx

    from leo.integrations.messaging import TelegramAdapter

    settings, _, runtime = setup
    runtime.link += "?source=test_app"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={"ok": True, "result": {"message_id": 44}})
    adapter = TelegramAdapter(client=client)
    attempt = await start(settings, adapter)
    try:
        payload = client.post.await_args.kwargs["json"]
        assert payload["parse_mode"] == "Markdown"
        assert payload["text"].split("`")[1::2] == ["TEST-1234"]
        assert r"source=test\_app" in payload["text"]
        assert payload["reply_markup"]["inline_keyboard"][0][0]["url"] == runtime.link
    finally:
        await login.handle(settings, adapter, "telegram", "123", "123", "/chatgpt cancel")


async def test_worker_rebuilds_missing_device_catalog_and_routes_exact_model(setup, monkeypatch):
    settings, _, runtime = setup
    router = ModelRouter(settings)
    app = SimpleNamespace(settings=settings, router=router)
    runtime.connected = True
    root = device.home(settings.paths.data)
    root.mkdir(parents=True, exist_ok=True)
    (root / "auth.json").touch()
    slug = "gpt-6.1-sol"
    original = runtime.rpc

    async def rpc(method, **kwargs):
        if method == "model/list":
            return {"data": [{"model": slug}]}
        return await original(method, **kwargs)

    monkeypatch.setattr(runtime, "rpc", rpc)
    result = await create_registry().dispatch("/model leo-codex-" + slug, app=app, surface="chat",
                                               principal="chat", channel="telegram")
    assert result.success and Settings.load().models.default == "leo-codex-" + slug
    await runtime.events.put(("item/completed", {"item": {"type": "agentMessage", "text": "hello"}}))
    await runtime.events.put(("turn/completed", {"turn": {"id": "run", "status": "completed"}}))
    await router.complete(ModelRequest(messages=[{"role": "user", "content": "hello"}]))
    assert next(args for method, args in runtime.calls if method == "thread/start")["model"] == slug
    await router.aclose()


async def test_unavailable_device_selection_reports_unchanged_default(setup):
    settings, _, runtime = setup
    router = ModelRouter(settings)
    app = SimpleNamespace(settings=settings, router=router)
    result = await create_registry().dispatch("/model leo-codex-missing", app=app, surface="chat",
                                               principal="chat", channel="telegram")
    assert not result.success and "Default remains mock" in result.message
    assert settings.models.default == Settings.load().models.default == "mock"
    assert not runtime.calls
    await router.aclose()
