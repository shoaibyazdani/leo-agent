"""Tests that shared CLI and API entry points load ~/.config/leo/env (LEO_ENV_FILE)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from typer.testing import CliRunner

from leo.interfaces import api as api_mod
from leo.interfaces.cli import cli


def test_cli_callback_loads_env_file_for_subcommands(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "env"
    env_file.write_text("LEO_TEST_FROM_FILE=loaded_from_file\n", encoding="utf-8")
    monkeypatch.setenv("LEO_ENV_FILE", str(env_file))
    monkeypatch.delenv("LEO_TEST_FROM_FILE", raising=False)

    runner = CliRunner()
    result = runner.invoke(cli, ["task", "--help"])
    assert result.exit_code == 0
    assert os.environ.get("LEO_TEST_FROM_FILE") == "loaded_from_file"


def test_cli_callback_does_not_override_explicit_export(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "env"
    env_file.write_text("LEO_TEST_EXPLICIT=from_file\n", encoding="utf-8")
    monkeypatch.setenv("LEO_ENV_FILE", str(env_file))
    monkeypatch.setenv("LEO_TEST_EXPLICIT", "from_shell")

    runner = CliRunner()
    result = runner.invoke(cli, ["task", "--help"])
    assert result.exit_code == 0
    assert os.environ.get("LEO_TEST_EXPLICIT") == "from_shell"


def test_api_lifespan_loads_env_file(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "env"
    env_file.write_text("LEO_TEST_API_ENV=loaded_in_api\n", encoding="utf-8")
    monkeypatch.setenv("LEO_ENV_FILE", str(env_file))
    monkeypatch.delenv("LEO_TEST_API_ENV", raising=False)

    fake_app = MagicMock()
    fake_app.start_background = AsyncMock()
    fake_app.shutdown = AsyncMock()

    async def _run() -> None:
        with patch.object(api_mod, "LeoApp", return_value=fake_app):
            async with api_mod.lifespan(api_mod.api):
                assert os.environ.get("LEO_TEST_API_ENV") == "loaded_in_api"

    asyncio.run(_run())
