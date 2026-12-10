"""Operator agent profile, pause admission and unified activity timeline."""

from __future__ import annotations

import math

import httpx
import pytest

from leo import db
from leo.agents import profile, timeline
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.core import LeoApp
from leo.interfaces import api as api_module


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


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_module.api), base_url="http://test"
    )


async def _count(table: str) -> int:
    row = await db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
    return int(row["n"])


# --- profile -----------------------------------------------------------------


async def test_operator_profile_is_seeded_once_and_idempotent() -> None:
    rows = await db.fetchall("SELECT * FROM agent_profile")
    assert len(rows) == 1
    assert rows[0]["id"] == "operator"
    assert rows[0]["paused"] == 0
    assert rows[0]["metadata"] == "{}"

    await profile.ensure_operator()
    await profile.ensure_operator()
    assert await _count("agent_profile") == 1


async def test_profile_update_validation() -> None:
    current = await profile.get_profile()
    assert current["paused"] is False
    assert current["avatar"] is None

    updated = await profile.update_profile({"name": "  Ada  ", "avatar": "🦉"})
    assert updated["name"] == "Ada"
    assert updated["avatar"] == "🦉"

    cleared = await profile.update_profile({"avatar": None})
    assert cleared["avatar"] is None
    assert cleared["name"] == "Ada"

    for bad in (
        {"name": "   "},
        {"name": "x" * (profile.MAX_NAME_CHARS + 1)},
        {"name": "bad\x00name"},
        {"avatar": "y" * (profile.MAX_AVATAR_CHARS + 1)},
        {"paused": True},
        {"name": 42},
    ):
        with pytest.raises(profile.AgentProfileError):
            await profile.update_profile(bad)
    # A rejected change never reaches the row.
    assert (await profile.get_profile())["name"] == "Ada"


async def test_patch_api_rejects_pause_flag_and_blank_name(offline_app: LeoApp) -> None:
    async with _client() as client:
        patched = await client.patch(
            "/agent/profile", json={"name": "Ops", "avatar": "🦉"}
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "Ops"

        extra = await client.patch("/agent/profile", json={"paused": True})
        assert extra.status_code == 422
        blank = await client.patch("/agent/profile", json={"name": "   "})
        assert blank.status_code == 400
        null_name = await client.patch("/agent/profile", json={"name": None})
        assert null_name.status_code == 400


# --- pause admission ---------------------------------------------------------


async def test_pause_blocks_new_turns_and_resume_restores(offline_app: LeoApp) -> None:
    audits_before = await _count("audit_log")
    paused = await profile.set_paused(True)
    assert paused["paused"] is True
    assert await profile.is_paused() is True
    # Idempotent: a second pause does not duplicate the audit entry.
    await profile.set_paused(True)
    assert await _count("audit_log") == audits_before + 1

    with pytest.raises(profile.AgentPausedError) as excinfo:
        await offline_app.ask("hello")
    assert excinfo.value.code == "agent_paused"

    # An interrupt command is not a turn: /stop stays admitted while paused.
    await offline_app.admit_turn("/stop")

    async with _client() as client:
        blocked = await client.post("/chat", json={"message": "hello"})
        assert blocked.status_code == 409
        assert "paused" in blocked.json()["detail"].lower()
        stream = await client.post("/chat/stream", json={"message": "hello"})
        assert stream.status_code == 409
        status = await client.get("/status")
        assert status.status_code == 200
        assert status.json()["agent_paused"] is True

    resumed = await profile.set_paused(False)
    assert resumed["paused"] is False
    answer = await offline_app.ask("hello")
    assert answer["status"] == "completed"
    async with _client() as client:
        ok = await client.post("/chat", json={"message": "hello"})
        assert ok.status_code == 200, ok.text
        assert (await client.get("/status")).json()["agent_paused"] is False


async def test_pause_does_not_kill_in_flight_work(offline_app: LeoApp) -> None:
    offline_app._start_run("run_pause_test", "conv_pause_test")
    await profile.set_paused(True)
    async with _client() as client:
        cancelled = await client.post("/runs/run_pause_test/cancel")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["cancelled"] is True


# --- unified activity --------------------------------------------------------


async def _seed_sources() -> None:
    await db.execute(
        "INSERT INTO tasks(id,objective,status,created_at,updated_at) VALUES(?,?,?,?,?)",
        ("task_a", "Audit the release", "running",
         "2026-12-09T10:00:00+00:00", "2026-12-09T10:05:00+00:00"),
    )
    await db.execute(
        "INSERT INTO agent_runs(id,agent_id,task_id,status,started_at,finished_at) "
        "VALUES(?,?,?,?,?,?)",
        ("run_a", "reviewer", "task_a", "completed",
         "2026-12-09T10:09:00+00:00", "2026-12-09T10:10:00+00:00"),
    )
    await db.execute(
        "INSERT INTO schedules(id,name,kind,expression,created_at,status,last_run_at) "
        "VALUES(?,?,?,?,?,?,?)",
        ("sched_a", "Morning brief", "cron", "0 9 * * *",
         "2026-12-09T09:00:00+00:00", "active", "2026-12-09T10:15:00+00:00"),
    )
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,action,risk,resource) "
        "VALUES(?,?,?,?,?,?)",
        ("appr_a", "2026-12-09T10:20:00+00:00", "pending", "shell.run", "high", "terminal"),
    )
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,resource,risk,decision) VALUES(?,?,?,?,?,?)",
        ("2026-12-09T10:25:00+00:00", "api", "agent.pause", "agent:operator", "low", "allowed"),
    )


async def test_activity_aggregates_existing_sources_newest_first() -> None:
    await _seed_sources()
    result = await timeline.unified_activity(limit=50)

    kinds = [item["kind"] for item in result["items"]]
    assert kinds == ["audit", "approval", "schedule", "agent_run", "task"]
    assert result["has_more"] is False and result["next_before"] is None
    for item in result["items"]:
        assert item["id"] == f"{item['kind']}:{item['source']['id']}"
        assert item["title"] and item["status"] and item["timestamp"]
        assert item["source"]["kind"] == item["kind"]

    task = next(item for item in result["items"] if item["kind"] == "task")
    assert task["title"] == "Audit the release"
    assert task["links"]["task_id"] == "task_a"
    assert task["links"]["href"] == "/tasks/task_a"
    run = next(item for item in result["items"] if item["kind"] == "agent_run")
    assert run["links"]["task_id"] == "task_a"
    assert run["links"]["agent_id"] == "reviewer"


async def test_activity_pagination_never_skips_or_repeats() -> None:
    # 9 audit rows plus same-timestamp ties in two other sources.
    for index in range(9):
        await db.execute(
            "INSERT INTO audit_log(ts,actor,action,risk,decision) VALUES(?,?,?,?,?)",
            (f"2026-12-09T11:0{index}:00+00:00", "api", f"event.{index}", "low", "allowed"),
        )
    tie = "2026-12-09T12:00:00+00:00"
    await db.execute(
        "INSERT INTO tasks(id,objective,status,created_at,updated_at) VALUES(?,?,?,?,?)",
        ("task_tie", "Tie task", "created", tie, tie),
    )
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,action,risk) VALUES(?,?,?,?,?)",
        ("appr_tie", tie, "pending", "shell.run", "high"),
    )
    total = 9 + 1 + 1
    seen: list[str] = []
    before: str | None = None
    pages = 0
    while True:
        page = await timeline.unified_activity(limit=3, before=before)
        seen.extend(item["id"] for item in page["items"])
        pages += 1
        if not page["has_more"]:
            assert page["next_before"] is None
            break
        assert page["next_before"]
        before = page["next_before"]
    assert len(seen) == len(set(seen)) == total
    assert pages == math.ceil(total / 3)
    assert "task:task_tie" in seen and "approval:appr_tie" in seen


async def test_activity_api_bounds_and_cursor_validation(offline_app: LeoApp) -> None:
    await db.execute(
        "INSERT INTO audit_log(ts,actor,action,risk,decision) VALUES(?,?,?,?,?)",
        ("2026-12-09T13:00:00+00:00", "api", "one", "low", "allowed"),
    )
    async with _client() as client:
        page = await client.get("/agent/activity", params={"limit": 1})
        assert page.status_code == 200, page.text
        body = page.json()
        assert len(body["items"]) == 1
        assert body["has_more"] is True and body["next_before"]

        next_page = await client.get(
            "/agent/activity", params={"limit": 1, "before": body["next_before"]}
        )
        assert next_page.status_code == 200
        assert next_page.json()["items"][0]["id"] != body["items"][0]["id"]

        assert (await client.get("/agent/activity", params={"limit": 0})).status_code == 400
        bad = await client.get("/agent/activity", params={"before": "not-a-cursor"})
        assert bad.status_code == 400
        huge = await client.get("/agent/activity", params={"before": "x" * 600})
        assert huge.status_code == 400

        # An ISO instant is accepted as "strictly older than this moment".
        older = await client.get(
            "/agent/activity", params={"before": "2026-12-09T12:00:00+00:00"}
        )
        assert older.status_code == 200 and older.json()["items"] == []
        newer = await client.get(
            "/agent/activity", params={"before": "2026-12-09T14:00:00Z"}
        )
        assert newer.status_code == 200
        assert [item["kind"] for item in newer.json()["items"]] == ["audit"]


# --- auth --------------------------------------------------------------------


async def test_agent_profile_routes_use_the_standard_api_auth(
    offline_app: LeoApp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEO_API_TOKEN", "profile-token")
    async with _client() as client:
        assert (await client.get("/agent/profile")).status_code == 401
        wrong = await client.get(
            "/agent/profile", headers={"authorization": "Bearer wrong"}
        )
        assert wrong.status_code == 401

        headers = {"authorization": "Bearer profile-token"}
        ok = await client.get("/agent/profile", headers=headers)
        assert ok.status_code == 200 and ok.json()["id"] == "operator"
        await client.get("/agent/activity", headers=headers)  # same auth surface
        paused = await client.post("/agent/profile/pause", headers=headers)
        assert paused.status_code == 200 and paused.json()["paused"] is True
        resumed = await client.post("/agent/profile/resume", headers=headers)
        assert resumed.status_code == 200 and resumed.json()["paused"] is False


async def test_paused_gateway_turn_is_refused_with_a_visible_reply(
    offline_app: LeoApp,
) -> None:
    """A paused agent answers the channel instead of going silent (issue #234)."""
    await profile.set_paused(True)
    payload = {
        "channel": "telegram",
        "reply_target": "42",
        "text": "what time is it in Lahore?",
        "conversation_id": "conv-paused",
        "message_id": 1,
    }
    sent: list[dict] = []

    async def fake_send(channel, target, text, **kwargs):
        sent.append({"channel": channel, "target": target, "text": text, **kwargs})
        return {"success": True}

    offline_app.gateway.send = fake_send
    result = await offline_app._gateway_reply(payload)

    assert result["success"] is True and result["delivered"] is True
    assert sent and sent[0]["channel"] == "telegram" and sent[0]["target"] == "42"
    assert "paused" in sent[0]["text"].lower()
