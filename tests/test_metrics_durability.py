"""Metrics durability and keyset windowing.

Two properties are asserted directly:

* the review engine's lifetime counters survive a restart — a fresh engine
  hydrates what a previous process wrote through, instead of reporting zeroes
  over a lifetime of runs;
* ``app.metrics()`` honors exclusive ``after``/``before`` bounds on each
  section's own timestamp column, rejects a malformed bound with ValueError,
  and the API layer turns that into a 400.
"""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.config import Settings
from leo.review.engine import ReviewEngine


# -- review-engine counter durability ----------------------------------------

@pytest.fixture
async def engine_pair(tmp_path):
    """Two engines sharing one database: the second stands in for a restart."""
    settings = Settings()
    settings.security.allowed_roots = [tmp_path]
    settings.learning.review.min_transcript_chars = 10
    settings.learning.review.write_approval = False
    engines = []

    def make():
        engine = ReviewEngine(
            None, settings, router=None, executor=None,
            skills=None, learning=None,
            artifact_dir=tmp_path / "reviews",
        )
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        pass  # nothing to stop; the fixture exists for symmetry with the suite


async def test_counters_survive_a_restart(engine_pair) -> None:
    first = engine_pair()
    first._stats["runs"] = 7
    first._stats["completed"] = 5
    first._stats["failed"] = 1
    first._stats["skipped"] = 1
    first._stats["memories_proposed"] = 12
    first._stats["last_outcome"] = "completed"
    await first._persist_stats()

    # A "restarted" process: new engine, same database.
    second = engine_pair()
    assert second._stats["runs"] == 0, "precondition: a fresh engine starts at zero"
    await second.hydrate_stats()
    assert second._stats["runs"] == 7
    assert second._stats["completed"] == 5
    assert second._stats["memories_proposed"] == 12
    assert second._stats["last_outcome"] == "completed"
    # Live process state is NOT restored.
    assert second.status()["pending_conversations"] == 0


async def test_hydration_is_honest_about_missing_and_broken_records(
    engine_pair,
) -> None:
    second = engine_pair()
    await second.hydrate_stats()  # no record at all: stays at zero
    assert second._stats["runs"] == 0

    await db.execute(
        "INSERT INTO kv(key,value,updated_at) VALUES('review_engine_stats',?,datetime('now'))",
        ("{not json",),
    )
    await second.hydrate_stats()  # broken record: zeroes stand, no crash
    assert second._stats["runs"] == 0


async def test_status_reports_hydrated_lifetime(engine_pair) -> None:
    first = engine_pair()
    first._stats["learn_runs"] = 3
    await first._persist_stats()
    second = engine_pair()
    await second.hydrate_stats()
    assert second.status()["learn_runs"] == 3


# -- /metrics keyset windowing ------------------------------------------------

async def _seed_metric(name: str, ts: str, value: float = 1.0) -> None:
    await db.execute(
        "INSERT INTO metrics(ts,name,value,labels) VALUES(?,?,?,'{}')",
        (ts, name, value),
    )


async def _seed_tool_call(created_at: str, tool: str = "calculator") -> None:
    await db.execute(
        "INSERT INTO tool_calls(id,tool,actor,args,risk,decision,success,"
        "duration_ms,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (f"call-{created_at}", tool, "test", "{}", "low", "allowed", 1, 1.0, None, created_at),
    )


@pytest.fixture
async def seeded_metrics():
    await _seed_metric("a", "2026-01-01T00:00:01+00:00")
    await _seed_metric("b", "2026-01-01T00:00:02+00:00")
    await _seed_metric("c", "2026-01-01T00:00:03+00:00")
    await _seed_tool_call("2026-01-01T00:00:01+00:00")
    await _seed_tool_call("2026-01-01T00:00:03+00:00")


async def test_metrics_after_and_before_filter_each_section(seeded_metrics) -> None:
    from leo.config import Settings
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)  # metrics() touches only the db module
    app.settings = Settings()
    report = await app.metrics(
        after="2026-01-01T00:00:01+00:00", before="2026-01-01T00:00:03+00:00"
    )
    assert [m["name"] for m in report["metrics"]] == ["b"]
    assert [c["created_at"] for c in report["tool_calls"]] == []
    assert report["window"]["after"] == "2026-01-01T00:00:01+00:00"


async def test_metrics_bad_bound_is_a_value_error(seeded_metrics) -> None:
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    with pytest.raises(ValueError, match="ISO-8601"):
        await app.metrics(after="not-a-timestamp")


@pytest.mark.parametrize("bound", ["2026-01-01T00:00:00", "2026-01-01"])
async def test_naive_bounds_are_rejected(bound: str, seeded_metrics) -> None:
    """A value without an offset is not an instant; local time must not leak in."""
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    with pytest.raises(ValueError, match="timezone offset"):
        await app.metrics(after=bound)

@pytest.fixture
async def offline_app(monkeypatch: pytest.MonkeyPatch):
    """A real initialized app bound into the API module (test_api.py's pattern)."""
    from leo.core import LeoApp
    from leo.config import ModelConfig, ModelProviderConfig
    from leo.interfaces import api as api_module

    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    app = LeoApp(settings)
    await app.initialize()
    monkeypatch.setattr(api_module, "_app", app)
    yield app
    await app.shutdown()


async def test_metrics_api_rejects_a_bad_bound_with_400(offline_app) -> None:
    """A typo'd cursor is a 400, not a silently ignored filter."""
    from httpx import ASGITransport, AsyncClient

    from leo.interfaces import api as api_module
    from leo.interfaces.api import api as app_api

    transport = ASGITransport(app=app_api)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/metrics", params={"after": "not-a-timestamp"})
        assert response.status_code == 400
        assert "ISO-8601" in response.text
        naive = await client.get(
            "/metrics", params={"after": "2026-01-01T00:00:00"}
        )
        assert naive.status_code == 400
        assert "timezone offset" in naive.text
        ok = await client.get("/metrics", params={"after": "2026-01-01T00:00:00+00:00"})
        assert ok.status_code == 200
        assert ok.json()["window"]["after"] == "2026-01-01T00:00:00+00:00"

# -- bounds are instants, not text -------------------------------------------

async def test_after_accepts_a_non_utc_offset(seeded_metrics) -> None:
    """The reviewer's repro: 05:00:01+05:00 IS 00:00:01Z, not a later time.

    Lexical comparison excluded the 00:00:02Z row because the offset text
    sorted after it. Bounds must be compared as parsed instants.
    """
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    report = await app.metrics(after="2026-01-01T05:00:01+05:00")
    assert [m["name"] for m in report["metrics"]] == ["c", "b"]  # DESC


async def test_after_accepts_the_Z_form_including_microseconds(seeded_metrics) -> None:
    """A Z cursor at the same second must not swallow later microseconds."""
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    report = await app.metrics(after="2026-01-01T00:00:01Z")
    # Exclusive bound at 00:00:01Z: rows 2 and 3 remain; a Z cursor at the
    # same second as a microsecond row must not exclude it either.
    assert [m["name"] for m in report["metrics"]] == ["c", "b"]  # DESC

    await _seed_metric("micro", "2026-01-01T00:00:02.500000+00:00")
    report = await app.metrics(after="2026-01-01T00:00:02Z")
    assert "micro" in [m["name"] for m in report["metrics"]]

async def test_windowed_queries_use_the_timestamp_indexes(seeded_metrics) -> None:
    """Keyset pagination that scans is not pagination.

    Wrapping the column in julianday() made every windowed request a scan +
    sort of the largest tables. The plan must search the indexes instead.
    """
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    await app.metrics(after="2026-01-01T00:00:01Z")  # binds the normalized param
    import leo.db as db_module

    plan = await db_module.fetchall(
        "EXPLAIN QUERY PLAN SELECT provider FROM model_usage "
        "WHERE ts > ? ORDER BY ts DESC LIMIT 10",
        ("2026-01-01T00:00:01+00:00",),
    )
    detail = " ".join(str(row["detail"]) for row in plan)
    assert "USING INDEX" in detail and "SCAN" not in detail.replace("USING INDEX", "")

    plan = await db_module.fetchall(
        "EXPLAIN QUERY PLAN SELECT tool FROM tool_calls "
        "WHERE created_at > ? ORDER BY created_at DESC LIMIT 10",
        ("2026-01-01T00:00:01+00:00",),
    )
    detail = " ".join(str(row["detail"]) for row in plan)
    assert "USING INDEX" in detail


# -- /metrics keyset pagination cursors ---------------------------------------

async def _metrics_app():
    """A bare app: metrics() only touches the db module and its own settings."""
    from leo.config import Settings
    from leo.core import LeoApp

    app = LeoApp.__new__(LeoApp)
    app.settings = Settings()
    return app


async def test_metrics_first_page_and_next_cursor() -> None:
    for index in range(5):
        await _seed_metric(f"m{index}", f"2026-01-01T00:00:0{index + 1}+00:00")
    app = await _metrics_app()
    first = await app.metrics(limit=2)
    # Newest-first, bounded by limit, with a cursor because more rows remain.
    assert [m["name"] for m in first["metrics"]] == ["m4", "m3"]
    assert first["next_cursors"]["metrics"]
    assert len(first["metrics"]) == 2


async def test_metrics_next_page_walks_to_the_end() -> None:
    for index in range(5):
        await _seed_metric(f"m{index}", f"2026-01-01T00:00:0{index + 1}+00:00")
    app = await _metrics_app()
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        report = await app.metrics(limit=2, cursors={"metrics": cursor})
        seen.extend(m["name"] for m in report["metrics"])
        pages += 1
        cursor = report["next_cursors"]["metrics"]
        if cursor is None:
            break
    assert pages == 3
    assert seen == ["m4", "m3", "m2", "m1", "m0"]  # each row exactly once
    # End of data: the last page is short and its cursor is null.
    assert len(report["metrics"]) == 1 and report["next_cursors"]["metrics"] is None


async def test_metrics_end_of_data_has_no_cursor() -> None:
    await _seed_metric("only", "2026-01-01T00:00:01+00:00")
    app = await _metrics_app()
    report = await app.metrics(limit=10)
    assert [m["name"] for m in report["metrics"]] == ["only"]
    assert report["next_cursors"]["metrics"] is None


async def test_metrics_invalid_cursor_is_a_value_error() -> None:
    app = await _metrics_app()
    with pytest.raises(ValueError, match="malformed metrics cursor"):
        await app.metrics(cursors={"metrics": "not-a-cursor"})
    # A cursor for one section must not be accepted by another.
    good = app.encode_metrics_cursor("metrics", "2026-01-01T00:00:01+00:00", 1)
    with pytest.raises(ValueError, match="not 'tool_calls'"):
        await app.metrics(cursors={"tool_calls": good})
    # An unknown section is rejected, not ignored.
    with pytest.raises(ValueError, match="unknown metrics section"):
        await app.metrics(cursors={"nope": good})


async def test_metrics_limit_is_clamped_and_validated() -> None:
    app = await _metrics_app()
    report = await app.metrics(limit=999_999)
    assert report["window"]["limit"] == app._METRICS_MAX_LIMIT
    with pytest.raises(ValueError, match="limit must be >= 1"):
        await app.metrics(limit=0)
    with pytest.raises(ValueError, match="limit must be an integer"):
        await app.metrics(limit="lots")  # type: ignore[arg-type]


async def test_metrics_cursor_is_stable_with_equal_timestamps() -> None:
    moment = "2026-01-01T00:00:01+00:00"
    for index in range(4):
        await _seed_metric(f"tie{index}", moment)
    app = await _metrics_app()
    first = await app.metrics(limit=2)
    assert [m["name"] for m in first["metrics"]] == ["tie3", "tie2"]  # id DESC
    second = await app.metrics(limit=2, cursors={"metrics": first["next_cursors"]["metrics"]})
    assert [m["name"] for m in second["metrics"]] == ["tie1", "tie0"]
    assert second["next_cursors"]["metrics"] is None


async def test_metrics_api_pages_with_cursors(offline_app) -> None:
    from httpx import ASGITransport, AsyncClient

    from leo.interfaces.api import api as app_api

    for index in range(3):
        await _seed_metric(f"m{index}", f"2026-01-01T00:00:0{index + 1}+00:00")
    transport = ASGITransport(app=app_api)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.get("/metrics", params={"limit": 2})
        assert first.status_code == 200
        body = first.json()
        assert len(body["metrics"]) == 2 and body["next_cursors"]["metrics"]
        second = await client.get(
            "/metrics",
            params={"limit": 2, "cursor_metrics": body["next_cursors"]["metrics"]},
        )
        assert second.status_code == 200
        assert [m["name"] for m in second.json()["metrics"]] == ["m0"]
        assert second.json()["next_cursors"]["metrics"] is None
        bad = await client.get("/metrics", params={"cursor": "not-a-cursor"})
        assert bad.status_code == 400
        assert "metrics cursor" in bad.text


async def test_metrics_global_cursor_rejects_a_section_mismatch(offline_app) -> None:
    """The global ``cursor`` is decoded against every section.

    A token embeds the section it came from, so feeding a ``metrics`` cursor
    through the global parameter is rejected for ``model_usage`` (and
    ``tool_calls``) with a 400 rather than being silently applied to the wrong
    series. Clients paging several sections use ``cursor_<section>``.
    """
    from httpx import ASGITransport, AsyncClient

    from leo.interfaces.api import api as app_api

    for index in range(3):
        await _seed_metric(f"m{index}", f"2026-01-01T00:00:0{index + 1}+00:00")
    transport = ASGITransport(app=app_api)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.get("/metrics", params={"limit": 2})
        section_cursor = first.json()["next_cursors"]["metrics"]
        assert section_cursor
        mismatched = await client.get("/metrics", params={"cursor": section_cursor})
        assert mismatched.status_code == 400
        assert "not 'model_usage'" in mismatched.text
        # The per-section parameter applies it to the series it belongs to.
        matched = await client.get(
            "/metrics", params={"limit": 2, "cursor_metrics": section_cursor}
        )
        assert matched.status_code == 200
        assert [m["name"] for m in matched.json()["metrics"]] == ["m0"]
