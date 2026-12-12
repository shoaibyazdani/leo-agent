"""Exercise the real loopback redirect and router with simulated OpenAI services."""
import json
import os
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from leo import chatgpt as plan
from leo.commands import create_registry
from leo.config import Settings
from leo.contracts import ModelRequest
from leo.integrations.channels import ALL_ADAPTERS
from leo.models.provider import ModelError
from leo.models.router import ModelRouter


@pytest.fixture
def host(tmp_path, monkeypatch):
    root = tmp_path / "auth"
    root.mkdir()
    monkeypatch.setattr(plan, "_directory", lambda data: root)
    config = tmp_path / "leo.yaml"
    config.write_text("models:\n  default: mock\n  providers:\n    mock: {kind: mock, model: offline}\n")
    monkeypatch.setenv("LEO_CONFIG", str(config))
    return root


def connected(host):
    plan._save(host, dict(host="urn:uuid:test", client_id="issued", sub="user",
                          scope=plan.DIRECT, access_token="fixture-oauth-secret", refresh_token="renew",
                          expires=time.time() + 3600, models={"model-a": "Model A"}))


def test_local_login_refresh_and_revoke(host, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state = {}
    real_client = httpx.Client

    def browser(url):
        query = parse_qs(urlsplit(url).query)
        assert query["client_id"] == [plan.DYNAMIC]
        assert query["code_challenge_method"] == ["S256"]
        assert query["ext_agent_host_id"][0].startswith("urn:uuid:")
        state.update(query)

        def callback():
            with real_client(trust_env=False) as browser_client:
                redirect = query["redirect_uri"][0]
                assert browser_client.get(redirect + "?state=bad&code=fake").status_code == 400
                params = urlencode(dict(state=query["state"][0], code="one", client_id="issued"))
                assert browser_client.get(redirect + "?" + params).status_code == 200
        threading.Thread(target=callback, daemon=True).start()
        return True

    def upstream(req):
        path = req.url.path
        if path.endswith("openid-configuration"):
            return httpx.Response(200, json=dict(issuer=plan.AUTH, jwks_uri=plan.AUTH + "/keys",
                                                  revocation_endpoint=plan.AUTH + "/revoke"))
        if path == "/keys":
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            return httpx.Response(200, json={"keys": [dict(jwk, kid="key")]})
        if path == "/v1/models":
            assert req.headers["Authorization"] == "Bearer fixture-oauth-secret"
            return httpx.Response(200, json={"models": [
                dict(slug="model-a", display_name="Model A", visibility="list"),
                dict(slug="hidden", visibility="hidden"),
            ]})
        fields = parse_qs(req.content.decode())
        assert fields["client_id"] == ["issued"]
        if path == "/revoke":
            assert fields["token"] == ["rotated"]
            return httpx.Response(200)
        assert str(req.url) == plan.TOKEN
        if fields["grant_type"] == ["refresh_token"]:
            assert fields["refresh_token"] == ["renew"] and "scope" not in fields
            return httpx.Response(200, json=dict(access_token="next", refresh_token="rotated", expires_in=3600))
        assert fields["redirect_uri"] == state["redirect_uri"]
        assert fields["code"] == ["one"]
        identity = jwt.encode(dict(iss=plan.AUTH, aud="issued", sub="user", exp=int(time.time()) + 60,
                                   nonce=state["nonce"][0]), key, algorithm="RS256", headers={"kid": "key"})
        return httpx.Response(200, json=dict(id_token=identity, scope=plan.DIRECT, access_token="fixture-oauth-secret",
                                              refresh_token="renew", expires_in=3600))

    monkeypatch.setattr(plan.webbrowser, "open", browser)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(upstream)))
    assert plan.manage(host, "login") == ["chatgpt-model-a"]
    if os.name != "nt":
        assert (host / "session.json").stat().st_mode & 0o777 == 0o600
    assert "fixture-oauth-secret" not in Settings.load().model_dump_json()
    assert plan.manage(host, "token", model="model-a", rejected="fixture-oauth-secret") == "next"
    assert plan.manage(host, "logout") == []
    assert set(plan._read(host)) == {"host"}


@pytest.mark.parametrize("channel", [*ALL_ADAPTERS, "web", "desktop", "tui"])
async def test_shared_picker_and_switch(host, channel):
    settings = Settings.load()
    router = ModelRouter(settings)
    app = SimpleNamespace(router=router, settings=settings)
    connected(host)
    local = channel == "tui"
    kwargs = dict(app=app, channel=channel, surface="cli" if local else "chat",
                  principal="local" if local else "chat")
    registry = create_registry()
    try:
        listing = await registry.dispatch("/model", **kwargs)
        assert "chatgpt-model-a" in listing.message
        assert "fixture-oauth-secret" not in listing.model_dump_json()
        result = await registry.dispatch("/model chatgpt-model-a", **kwargs)
        assert result.success and settings.models.default == "chatgpt-model-a"
        assert Settings.load().models.default == settings.models.default
        request = ModelRequest(messages=[dict(role="user", content="hello")])
        assert [name for name, _ in router._rank(request, {})] == ["chatgpt-model-a"]
        plan._save(host, {"host": "same"})
        await router.reload_chatgpt()
        assert Settings.load().models.default == settings.models.default
        with pytest.raises(ModelError, match="Sign in"):
            await router.complete(request)
        result = await registry.dispatch("/model mock", **kwargs)
        assert result.success and settings.models.default == "mock"
    finally:
        await router.aclose()


@pytest.mark.parametrize("end", ["response.completed", "response.failed", "response.incomplete", "eof"])
async def test_stream_contract(host, end):
    connected(host)
    settings = Settings.load()
    router = ModelRouter(settings)
    request = ModelRequest(messages=[dict(role="user", content="hi")])
    assert [name for name, _ in router._rank(request, {})] == ["mock"]
    settings.models.default = "chatgpt-model-a"
    provider = router.providers[settings.models.default]
    await provider.aclose()

    def respond(req):
        assert str(req.url) == plan.RESOURCE + "/responses"
        assert req.headers["Authorization"] == "Bearer fixture-oauth-secret"
        body = json.loads(req.content)
        assert body["stream"] and not body["store"] and body["model"] == "model-a"
        events = [{"type": "response.output_text.delta", "delta": "hello"}]
        if end != "eof":
            events.append({"type": end, "response": {
                "status": end.split(".")[1], "usage": {"input_tokens": 5, "output_tokens": 2},
                "error": {"code": "subscription_sharing_usage_limit_exceeded"} if end == "response.failed" else None,
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "hello"}]},
                           {"type": "function_call", "call_id": "c", "name": "read", "arguments": "{}"}],
            }})
        return httpx.Response(200, text="".join("data: " + json.dumps(e) + "\n\n" for e in events))

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        if end == "response.completed":
            result = await router.complete(request)
            assert result.content == "hello" and result.usage.input_tokens == 5
            assert result.tool_calls[0]["id"] == "c"
            assert [chunk async for chunk in router.stream(request)] == ["hello"]
            assert router.last_stream_usage.output_tokens == 2
        else:
            with pytest.raises(ModelError, match="limit|incomplete|interrupted"):
                await router.complete(request)
    finally:
        await router.aclose()


async def test_plan_endpoint_is_local_and_never_returns_tokens(host, monkeypatch):
    from leo.interfaces import api as module

    settings = Settings.load()
    router = ModelRouter(settings)
    monkeypatch.delenv("LEO_API_TOKEN", raising=False)
    monkeypatch.setattr(module, "get_app", lambda: SimpleNamespace(settings=settings, router=router))
    actions = []

    def fake_manage(data, action):
        actions.append(action)
        connected(host)
        return ["chatgpt-model-a"]

    monkeypatch.setattr(plan, "manage", fake_manage)
    headers = {"X-LEO-Operator": "chatgpt"}
    url = "/models/chatgpt/login"
    try:
        for address in ["192.0.2.1", "127.0.0.1"]:
            transport = httpx.ASGITransport(app=module.api, client=(address, 5000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                assert (await client.post(url)).status_code == 403
                assert (await client.post(url, headers={**headers, "Origin": "https://example.com"})).status_code == 403
                response = await client.post(url, headers=headers)
                if address != "127.0.0.1":
                    assert response.status_code == 403
                    continue
                assert (await client.post("/models/chatgpt/token", headers=headers)).status_code == 404
                assert response.json() == {"models": ["chatgpt-model-a"]}
                assert "chatgpt-model-a" in router.providers
        assert actions == ["login"]
    finally:
        await router.aclose()


def test_missing_plan_scope_cannot_be_used(host):
    connected(host)
    record = plan._read(host)
    record["scope"] = "openid"
    plan._save(host, record)
    with pytest.raises(plan.PlanError, match="Sign in"):
        plan.manage(host, "token", model="model-a")


def test_offline_logout_still_removes_local_credentials(host, monkeypatch):
    connected(host)

    def offline(*args):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(plan, "_metadata", offline)
    with pytest.raises(plan.PlanError, match="Disconnected locally"):
        plan.manage(host, "logout")
    assert set(plan._read(host)) == {"host"}
