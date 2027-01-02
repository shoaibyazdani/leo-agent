"""Offline provider endpoint regressions for versioned onboarding URLs."""

from __future__ import annotations

import json

import httpx
import pytest
import yaml

from leo.config import ModelProviderConfig, Settings
from leo.contracts import ChatMessage, ModelRequest
from leo.models.catalog import fetch_catalog
from leo.models.presets import PRESETS, add_provider, build_provider_entry
from leo.models.provider import build_provider

# Explicit expected API roots for the current preset inventory, independent of
# the code that joins them. The old GitHub Models host is covered for historical
# configuration compatibility, not as an assertion that service remains live.
ROOTS = {
    "anthropic": "https://api.anthropic.com/v1",
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "opencode-go": "https://opencode.ai/inference/go/anthropic/v1",
    "opencode-zen": "https://opencode.ai/zen/v1",
    "groq": "https://api.groq.com/openai/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "mistral": "https://api.mistral.ai/v1",
    "xai": "https://api.x.ai/v1",
    "together": "https://api.together.xyz/v1",
    "moonshot": "https://api.moonshot.cn/v1",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "perplexity": "https://api.perplexity.ai",
    "fireworks": "https://api.fireworks.ai/inference/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "cohere": "https://api.cohere.ai/compatibility/v1",
    "sambanova": "https://api.sambanova.ai/v1",
    "hyperbolic": "https://api.hyperbolic.xyz/v1",
    "novita": "https://api.novita.ai/v3/openai",
    "nebius": "https://api.studio.nebius.ai/v1",
    "lambda": "https://api.lambdalabs.com/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4",
    "minimax": "https://api.minimax.chat/v1",
    "yi": "https://api.lingyiwanwu.com/v1",
    "github-models": "https://models.inference.ai.azure.com",
    "vllm": "http://127.0.0.1:8000/v1",
    "llamacpp": "http://127.0.0.1:8080/v1",
    "ollama": "http://127.0.0.1:11434/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
    "openai-compatible": "https://compat.example.invalid/v1",
    "anthropic-compatible": "https://compat.example.invalid/v1",
}

_OPERATIONS = {
    "anthropic-compatible": "/messages",
    "openai-compatible": "/chat/completions",
    "openai-responses": "/responses",
}


def _reply(kind: str):
    if kind == "anthropic-compatible":
        return {
            "id": "msg_test", "model": "fixture",
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    if kind == "openai-responses":
        return {
            "id": "resp_test", "model": "fixture", "status": "completed",
            "output": [{"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}]}],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    return {
        "model": "fixture", "choices": [{"message": {"content": "ok"},
                                           "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


async def _complete_at(config: ModelProviderConfig, expected_url: str, monkeypatch):
    """Exercise the real adapter's wire request through a synthetic HTTP client."""
    if config.api_key_env:
        monkeypatch.setenv(config.api_key_env, "fixture-only-key")
    for env_name in config.extra_header_env.values():
        monkeypatch.setenv(env_name, "fixture-only-session")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        assert request.method == "POST"
        assert request.url == httpx.URL(expected_url)
        assert json.loads(request.content)["model"] == config.model
        return httpx.Response(200, json=_reply(config.kind), request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        provider = build_provider("fixture", config, client=client)
        response = await provider.complete(ModelRequest(messages=[ChatMessage(role="user", content="hello")]))
    assert seen == [httpx.URL(expected_url)]
    assert response.content == "ok"


def _catalog_at(config: ModelProviderConfig, expected_url: str, *, supported: bool = True):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        assert request.method == "GET"
        assert request.url == httpx.URL(expected_url)
        # Some providers do not support a catalog. Test routing only and keep
        # the existing unavailable-catalog result rather than inventing support.
        if not supported:
            return httpx.Response(404, request=request)
        return httpx.Response(200, json={"data": [{"id": "fixture"}]}, request=request)

    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False) as client:
        result = fetch_catalog(config.base_url, kind=config.kind, api_key="fixture-only-key", client=client)
    assert seen == [httpx.URL(expected_url)]
    assert result.ok and result.supported == supported
    assert result.models == (("fixture",) if supported else ())


def test_expected_roots_cover_all_picker_presets():
    assert set(ROOTS) == set(PRESETS)


@pytest.mark.parametrize("preset", sorted(ROOTS))
@pytest.mark.asyncio
async def test_picker_preset_posts_to_configured_api_root(preset, monkeypatch):
    extra = {"base_url": ROOTS[preset]} if not PRESETS[preset]["base_url"] else {}
    config = ModelProviderConfig.model_validate(build_provider_entry(preset, "fixture", **extra))
    await _complete_at(config, ROOTS[preset] + _OPERATIONS[config.kind], monkeypatch)


@pytest.mark.parametrize("preset", sorted(ROOTS))
def test_catalog_uses_same_api_root_as_picker_adapter(preset):
    extra = {"base_url": ROOTS[preset]} if not PRESETS[preset]["base_url"] else {}
    config = ModelProviderConfig.model_validate(build_provider_entry(preset, "fixture", **extra))
    _catalog_at(config, ROOTS[preset] + "/models", supported=preset != "perplexity")


@pytest.mark.parametrize("kind", list(_OPERATIONS))
@pytest.mark.parametrize(("base_url", "expected_root"), [
    ("https://custom.invalid", "https://custom.invalid/v1"),
    ("https://custom.invalid/", "https://custom.invalid/v1"),
    ("https://custom.invalid/v1", "https://custom.invalid/v1"),
    ("https://custom.invalid/v1/", "https://custom.invalid/v1"),
    ("https://custom.invalid/tenant/API", "https://custom.invalid/tenant/API/v1"),
    ("https://custom.invalid/tenant/v4/openai/", "https://custom.invalid/tenant/v4/openai"),
    ("https://custom.invalid/tenant/V2Beta/openai/", "https://custom.invalid/tenant/V2Beta/openai"),
    ("https://custom.invalid/tenant/rev1/", "https://custom.invalid/tenant/rev1/v1"),
    ("https://custom.invalid/tenant/v1proxy/", "https://custom.invalid/tenant/v1proxy/v1"),
    ("https://custom.invalid/v%31/", "https://custom.invalid/v%31"),
    ("https://custom.invalid/%76%31/", "https://custom.invalid/%76%31"),
    ("https://custom.invalid/prefix/v%32%62eta/openai/", "https://custom.invalid/prefix/v%32%62eta/openai"),
    ("https://custom.invalid/v1/..", "https://custom.invalid/v1"),
    ("https://custom.invalid/prefix%2Fv1%2Fopenai", "https://custom.invalid/prefix%2Fv1%2Fopenai/v1"),
    ("https://custom.invalid/prefix/v1%2Fopenai", "https://custom.invalid/prefix/v1%2Fopenai/v1"),
    ("https://custom.invalid/v1/../gateway", "https://custom.invalid/gateway/v1"),
    ("https://custom.invalid/tenant/v1/../v2", "https://custom.invalid/tenant/v2"),
    ("https://custom.invalid/v1/./gateway", "https://custom.invalid/v1/gateway"),
    ("http://[::1]:8000/custom/v2/", "http://[::1]:8000/custom/v2"),
])
@pytest.mark.asyncio
async def test_custom_root_compatibility(kind, base_url, expected_root, monkeypatch):
    config = ModelProviderConfig(kind=kind, model="fixture", base_url=base_url)
    await _complete_at(config, expected_root + _OPERATIONS[kind], monkeypatch)
    _catalog_at(config, expected_root + "/models")


@pytest.mark.parametrize("kind", list(_OPERATIONS))
@pytest.mark.parametrize(("base_url", "expected_root", "query"), [
    ("https://custom.invalid/tenant/v1/?api-version=2025-01-01&route=%2Fv1",
     "https://custom.invalid/tenant/v1", "?api-version=2025-01-01&route=%2Fv1"),
    ("https://custom.invalid/gateway/?route=/v1", "https://custom.invalid/gateway/v1", "?route=/v1"),
    ("https://custom.invalid/gateway%2Fv1/?flag=1", "https://custom.invalid/gateway%2Fv1/v1", "?flag=1"),
    ("https://custom.invalid/v%31/?route=%2Fv2", "https://custom.invalid/v%31", "?route=%2Fv2"),
    ("https://custom.invalid/v1/../gateway/?route=/v1", "https://custom.invalid/gateway/v1", "?route=/v1"),
])
@pytest.mark.asyncio
async def test_query_and_escaped_path_preserved(kind, base_url, expected_root, query, monkeypatch):
    config = ModelProviderConfig(kind=kind, model="fixture", base_url=base_url)
    await _complete_at(config, expected_root + _OPERATIONS[kind] + query, monkeypatch)
    _catalog_at(config, expected_root + "/models" + query)


@pytest.mark.parametrize(("preset", "base_url", "expected"), [
    ("openai-compatible", "https://local.example.invalid/gateway/v1/", "https://local.example.invalid/gateway/v1/chat/completions"),
    ("anthropic-compatible", "https://local.example.invalid/gateway/v1/", "https://local.example.invalid/gateway/v1/messages"),
])
@pytest.mark.asyncio
async def test_existing_saved_onboarding_config_needs_no_edit(preset, base_url, expected, tmp_path, monkeypatch):
    path = tmp_path / "leo.yaml"
    entry = build_provider_entry(preset, "fixture", base_url=base_url)
    add_provider("existing", entry, config_path=path, make_default=True)
    before = path.read_bytes()
    settings = Settings.model_validate(yaml.safe_load(before))
    await _complete_at(settings.models.providers["existing"], expected, monkeypatch)
    assert path.read_bytes() == before  # fix is runtime routing, not a migration


@pytest.mark.asyncio
async def test_perplexity_responses_keep_versioned_route(monkeypatch):
    config = ModelProviderConfig(kind="openai-responses", model="fixture", base_url="https://api.perplexity.ai")
    await _complete_at(config, "https://api.perplexity.ai/v1/responses", monkeypatch)
    _catalog_at(config, "https://api.perplexity.ai/v1/models")


@pytest.mark.asyncio
async def test_perplexity_lookalike_host_does_not_change_custom_default(monkeypatch):
    config = ModelProviderConfig(kind="openai-compatible", model="fixture", base_url="https://api.perplexity.ai.example.invalid")
    await _complete_at(config, "https://api.perplexity.ai.example.invalid/v1/chat/completions", monkeypatch)
    _catalog_at(config, "https://api.perplexity.ai.example.invalid/v1/models")


@pytest.mark.parametrize(("base_url", "expected"), [
    ("https://API.PERPLEXITY.AI:443/", "https://api.perplexity.ai"),
    ("https://api.perplexity.ai:8443/", "https://api.perplexity.ai:8443/v1"),
    ("https://api.perplexity.ai/custom/", "https://api.perplexity.ai/custom/v1"),
    ("https://api.perplexity.ai/v2/", "https://api.perplexity.ai/v2"),
])
@pytest.mark.asyncio
async def test_unversioned_chat_exception_is_limited_to_bare_https_origin(base_url, expected, monkeypatch):
    config = ModelProviderConfig(kind="openai-compatible", model="fixture", base_url=base_url)
    await _complete_at(config, expected + "/chat/completions", monkeypatch)
    _catalog_at(config, expected + "/models", supported=False)


@pytest.mark.asyncio
async def test_stream_uses_same_versioned_url_as_complete(monkeypatch):
    config = ModelProviderConfig(
        kind="openai-compatible", model="fixture",
        base_url="https://stream.example.invalid/v1beta/openai/?route=stream",
    )
    expected = httpx.URL("https://stream.example.invalid/v1beta/openai/chat/completions?route=stream")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == expected
        assert request.method == "POST"
        assert json.loads(request.content)["stream"] is True
        seen.append(request.url)
        events = [
            {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        body = "".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n"
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as client:
        provider = build_provider("fixture", config, client=client)
        chunks = [chunk async for chunk in provider.stream(ModelRequest(messages=[ChatMessage(role="user", content="hello")]))]
    assert "".join(chunks) == "ok"
    assert seen == [expected]
