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


def test_cli_callback_skips_default_env_for_onboard_and_doctor(tmp_path: Path, monkeypatch) -> None:
    default_env = tmp_path / "default.env"
    default_env.write_text("OPENROUTER_API_KEY=from_default\n", encoding="utf-8")
    monkeypatch.setenv("LEO_ENV_FILE", str(default_env))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    runner = CliRunner()
    for subcmd in ("onboard", "doctor"):
        result = runner.invoke(cli, [subcmd, "--help"])
        assert result.exit_code == 0
        assert os.environ.get("OPENROUTER_API_KEY") is None
