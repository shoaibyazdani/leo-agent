"""Connection pooling: reuse, per-path isolation, concurrency and teardown."""

from __future__ import annotations

import asyncio

import pytest

from leo import db


@pytest.fixture
async def env(tmp_path):
    db.set_db_path(tmp_path / "pool.db")
    await db.initialize()
    yield tmp_path
    await db.close_pool()


async def test_connection_is_reused(env):
    marker = object()
    async with db.connection() as conn:
        conn._pool_test_marker = marker  # type: ignore[attr-defined]
    async with db.connection() as conn:
        assert getattr(conn, "_pool_test_marker", None) is marker


async def test_transaction_connection_is_reused(env):
    marker = object()
    async with db.transaction() as conn:
        conn._tx_marker = marker  # type: ignore[attr-defined]
        await conn.execute(
            "INSERT INTO kv(key,value,updated_at) VALUES('pool-a','1','now')"
        )
    async with db.transaction() as conn:
        assert getattr(conn, "_tx_marker", None) is marker


async def test_connection_not_reused_across_paths(env, tmp_path):
    marker = object()
    async with db.connection() as conn:
        conn._path_marker = marker  # type: ignore[attr-defined]
    db.set_db_path(tmp_path / "other.db")
    await db.initialize()
    async with db.connection() as conn:
        assert getattr(conn, "_path_marker", None) is not marker


async def test_close_pool_forces_a_fresh_connection(env):
    marker = object()
    async with db.connection() as conn:
        conn._closed_marker = marker  # type: ignore[attr-defined]
    await db.close_pool()
    async with db.connection() as conn:
        assert getattr(conn, "_closed_marker", None) is not marker


async def test_concurrent_connections_are_distinct(env):
    started = asyncio.Event()
    release = asyncio.Event()
    seen: list[int] = []

    async def hold() -> None:
        async with db.connection() as conn:
            seen.append(id(conn))
            started.set()
            await release.wait()

    task = asyncio.create_task(hold())
    await started.wait()
    async with db.connection() as conn:
        seen.append(id(conn))
    release.set()
    await task
    assert len(set(seen)) == 2
