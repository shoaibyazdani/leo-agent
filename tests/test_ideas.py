"""Ideas inbox: store CRUD, cap/dedupe, accept path, API auth and generation.

Everything runs offline against the isolated SQLite database from conftest and
scripted in-process providers; no network or real model is involved.
"""

from __future__ import annotations

import json

import httpx
import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.contracts import ModelResponse
from leo.core import LeoApp
from leo.ideas import (
    IdeaGenerator,
    IdeaRecord,
    IdeaService,
    IdeaStore,
    normalize_title,
    parse_ideas,
)
from leo.interfaces import api as api_module


def make_idea(**overrides: object) -> IdeaRecord:
    values: dict[str, object] = {
        "origin": "memory",
        "title": "Try a local index",
        "pitch": "Search is slow on a large transcript",
        "prompt": "Build a local full-text index over the transcript",
    }
    values.update(overrides)
    return IdeaRecord(**values)


def idea_reply(*titles: str, origin: str = "memory") -> str:
    return json.dumps(
        {
            "ideas": [
                {
                    "title": title,
                    "pitch": f"Why: {title}",
                    "prompt": f"Do this: {title}",
                    "origin": origin,
                }
                for title in titles
            ]
        }
    )


class ScriptedProvider:
    """Minimal ModelProvider double: one scripted reply per complete()."""

    name = "scripted"

    def __init__(self, replies: list[object]) -> None:
        self.replies = list(replies)
        self.requests: list[object] = []

    async def complete(self, request: object) -> ModelResponse:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return ModelResponse(content=str(reply), model="scripted-1", provider="scripted")

    async def stream(self, request: object):
        yield ""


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


# ------------------------------------------------------------------- store


async def test_store_crud_round_trip() -> None:
    store = IdeaStore()
    record = await store.insert(make_idea(metadata={"source": "test"}))
    fetched = await store.get(record.id)
    assert fetched is not None
    assert fetched.title == "Try a local index"
    assert fetched.status == "new"
    assert fetched.metadata == {"source": "test"}
    assert await store.count_open() == 1
    assert {normalize_title(fetched.title)} == await store.title_keys()

    updated = await store.update(
        record.id, status="dismissed", metadata={"preference": "not_interested"}
    )
    assert updated is not None and updated.status == "dismissed"
    assert updated.metadata == {"preference": "not_interested"}
    assert await store.count_open() == 0
    assert [idea.id for idea in await store.list(status="dismissed")] == [record.id]
    assert await store.list(status="new") == []
    assert await store.get(record.id) is not None

    assert await store.delete(record.id) is True
    assert await store.get(record.id) is None


async def test_store_update_rejects_unknown_columns() -> None:
    store = IdeaStore()
    record = await store.insert(make_idea())
    with pytest.raises(ValueError):
        await store.update(record.id, id="other")


# ------------------------------------------------------- service decisions


async def test_add_enforces_cap_and_normalized_title_dedupe() -> None:
    settings = Settings()
    settings.ideas.max_open = 1
    service = IdeaService(settings)
    first = await service.add(
        title="Write the runbook", pitch="Operators need one", prompt="Write it"
    )
    assert first.status == "new"
    with pytest.raises(ValueError, match="similar idea"):
        await service.add(
            title="write the RUNBOOK!", pitch="Again", prompt="Write it again"
        )
    with pytest.raises(ValueError, match="full"):
        await service.add(title="Another idea", pitch="Pitch", prompt="Prompt")


async def test_dismiss_records_preference_and_snooze_is_bounded() -> None:
    service = IdeaService(Settings())
    idea = await service.add(
        title="Adopt a cat", pitch="Company", prompt="Research cat adoption"
    )
    dismissed = await service.dismiss(idea.id, reason="not now")
    assert dismissed.status == "dismissed"
    assert dismissed.metadata["preference"] == "not_interested"
    assert dismissed.metadata["title_key"] == normalize_title("Adopt a cat")
    assert dismissed.metadata["reason"] == "not now"
    # Dismiss is idempotent and accepted ideas cannot be dismissed.
    assert (await service.dismiss(idea.id)).status == "dismissed"

    second = await service.add(title="Plan the trip", pitch="Time off", prompt="Plan it")
    snoozed = await service.snooze(second.id, minutes=30)
    assert snoozed.status == "snoozed"
    assert snoozed.metadata["snooze_minutes"] == 30
    assert snoozed.metadata["snoozed_until"]


# ---------------------------------------------------------------- generation


async def test_generation_inserts_up_to_the_cap() -> None:
    settings = Settings()
    settings.ideas.max_open = 2
    provider = ScriptedProvider([idea_reply("First idea", "Second idea", "Third idea")])
    generator = IdeaGenerator(settings, provider)

    report = await generator.generate()
    assert report["status"] == "ok"
    assert len(report["created"]) == 2
    assert report["open"] == 2
    assert report["max_open"] == 2
    assert await IdeaStore().count_open() == 2
    # A full inbox is capped before any model call is spent.
    second = await generator.generate()
    assert second["status"] == "capped"
    assert len(provider.requests) == 1


async def test_generation_dedupes_by_normalized_title() -> None:
    settings = Settings()
    settings.ideas.max_open = 5
    store = IdeaStore()
    await store.insert(make_idea(title="Write the runbook"))
    provider = ScriptedProvider([idea_reply("write the RUNBOOK!", "Fresh idea")])
    report = await IdeaGenerator(settings, provider, store=store).generate()
    assert report["status"] == "ok"
    assert [idea["title"] for idea in report["created"]] == ["Fresh idea"]
    assert await store.count_open() == 2


@pytest.mark.parametrize(
    "reply",
    [
        "not json at all",
        json.dumps({"ideas": "nope"}),
        json.dumps({"suggestions": []}),
    ],
)
async def test_generation_rejects_malformed_output_without_writing(reply: str) -> None:
    provider = ScriptedProvider([reply])
    report = await IdeaGenerator(Settings(), provider).generate()
    assert report["status"] == "failed"
    assert report["created"] == []
    assert await IdeaStore().list() == []


async def test_generation_is_disabled_by_config() -> None:
    settings = Settings()
    settings.ideas.enabled = False
    provider = ScriptedProvider([idea_reply("Never generated")])
    report = await IdeaGenerator(settings, provider).generate()
    assert report["status"] == "disabled"
    assert report["created"] == []
    assert provider.requests == []


def test_parse_ideas_drops_unsafe_or_off_contract_items() -> None:
    payload = json.dumps(
        {
            "ideas": [
                {"title": "ok", "pitch": "p", "prompt": "do it", "origin": "memory"},
                {"title": "bad origin", "pitch": "p", "prompt": "x", "origin": "web"},
                {"title": "extra", "pitch": "p", "prompt": "x", "origin": "goal", "x": 1},
                {"title": "", "pitch": "p", "prompt": "x", "origin": "event"},
                {
                    "title": "leak",
                    "pitch": "p",
                    "prompt": "use sk-abcdefghijklmnopqrstuvwxyz",
                    "origin": "memory",
                },
            ]
        }
    )
    assert parse_ideas(payload) == [
        {"title": "ok", "pitch": "p", "prompt": "do it", "origin": "memory"}
    ]


# --------------------------------------------------------------------- API


async def test_accept_routes_through_chat_machinery(offline_app: LeoApp) -> None:
    service = IdeaService(offline_app.settings)
    idea = await service.add(
        title="Say hello",
        pitch="Warm up the conversation",
        prompt="Say hello to the operator in one short sentence.",
    )
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/ideas/{idea.id}/accept")
        # Double accept is idempotent: no second conversation is started.
        again = await client.post(f"/ideas/{idea.id}/accept")
    assert response.status_code == 200
    body = response.json()
    conversation_id = body["conversation_id"]
    assert conversation_id
    assert body["idea"]["status"] == "accepted"
    assert again.json()["conversation_id"] == conversation_id

    row = await db.fetchone("SELECT status,conversation_id FROM ideas WHERE id=?", (idea.id,))
    assert row["status"] == "accepted" and row["conversation_id"] == conversation_id
    conversation = await db.fetchone(
        "SELECT id FROM conversations WHERE id=?", (conversation_id,)
    )
    assert conversation is not None
    messages = await db.fetchall(
        "SELECT role FROM messages WHERE conversation_id=?", (conversation_id,)
    )
    assert any(message["role"] == "user" for message in messages)


async def test_ideas_api_404_validation_and_auth(
    offline_app: LeoApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for action in ("accept", "dismiss", "snooze"):
            missing = await client.post(f"/ideas/idea_missing/{action}")
            assert missing.status_code == 404, (action, missing.text)
        assert (await client.get("/ideas?status=bogus")).status_code == 400
        assert (await client.get("/ideas?status=all")).status_code == 200

        monkeypatch.setenv("LEO_API_TOKEN", "test-token")
        unauthorized = await client.get("/ideas")
        assert unauthorized.status_code == 401
        authorized = await client.get(
            "/ideas", headers={"Authorization": "Bearer test-token"}
        )
        assert authorized.status_code == 200
        assert authorized.json() == {"ideas": []}


async def test_generate_route_uses_the_router_and_inserts(
    offline_app: LeoApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    async def fake_complete(request: object, **kwargs: object) -> ModelResponse:
        captured["request"] = request
        return ModelResponse(
            content=idea_reply("Generated from the route", origin="goal"),
            model="mock-1",
            provider="mock",
        )

    monkeypatch.setattr(offline_app.router, "complete", fake_complete)
    transport = httpx.ASGITransport(app=api_module.api)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/ideas/generate")
        listing = await client.get("/ideas?status=new")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["created"]) == 1
    assert body["created"][0]["origin"] == "goal"
    assert len(listing.json()["ideas"]) == 1
    assert captured["request"] is not None


# ------------------------------------------------------------------- tools


async def test_idea_tools_are_read_and_add_only() -> None:
    from leo.tools import ToolRegistry
    from leo.tools import idea_tools

    registry = ToolRegistry()
    names = idea_tools.register(registry)
    assert names == ["idea_list", "idea_add"]
    # Operator-only transitions are not model tools at all.
    assert not {"idea_accept", "idea_dismiss", "idea_snooze"} & set(names)
