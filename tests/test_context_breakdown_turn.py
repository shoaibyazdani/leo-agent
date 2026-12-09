"""A real chat turn persists its breakdown and keeps it on the final row."""

from __future__ import annotations

import json

import pytest

from leo import db
from leo.config import ModelConfig, ModelProviderConfig, Settings
from leo.core import LeoApp
from leo.models.breakdown import PARTS


@pytest.mark.asyncio
async def test_ask_records_one_labelled_breakdown_per_turn() -> None:
    settings = Settings()
    settings.models = ModelConfig(
        default="mock", providers={"mock": ModelProviderConfig(kind="mock", model="mock-1")}
    )
    app = LeoApp(settings)
    await app.initialize()
    try:
        await app.ask("Summarise the release notes.", channel="test")
        rows = await db.fetchall(
            "SELECT * FROM context_breakdowns ORDER BY id DESC"
        )
        assert len(rows) == 1
        row = rows[0]
        assert row["conversation_id"]
        # A successful turn is finalized as completed, so it counts in p95.
        assert row["outcome"] == "completed"
        assert row["total_tokens"] > 0
        parts = json.loads(row["parts"])
        assert set(parts) == set(PARTS)
        assert row["total_tokens"] == sum(parts.values())
        metadata = json.loads(row["metadata"])
        # Always labelled as a local estimate, never a provider count.
        assert metadata["estimated"] is True
        assert "characters/4" in metadata["method"]
        assert "not a provider tokenizer count" in metadata["method"]
        # The tool-spec part is real: the full catalogue is advertised.
        assert parts["tool_specs"] > 0
        assert metadata["tools_sent"] > 0

        final = await db.fetchone(
            "SELECT metadata FROM messages WHERE role='assistant' ORDER BY id DESC LIMIT 1"
        )
        stored = json.loads(final["metadata"])
        assert stored["context_breakdown"]["estimated"] is True
        assert stored["context_breakdown"]["total"] == row["total_tokens"]
    finally:
        await app.shutdown()
