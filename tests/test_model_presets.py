"""Provider presets, the validated config writer, and the model_add tool."""

from __future__ import annotations

import json
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from leo.interfaces import cli as cli_mod
from leo.models.presets import PRESETS, add_provider, build_provider_entry


def test_presets_cover_major_providers() -> None:
    for name in ("anthropic", "openai", "openrouter", "groq", "deepseek",
                 "mistral", "xai", "together", "moonshot", "qwen", "gemini",
                 "ollama", "lmstudio"):
        assert name in PRESETS, name
    assert PRESETS["anthropic"]["kind"] == "anthropic-compatible"
    assert PRESETS["openrouter"]["kind"] == "openai-compatible"
    assert "vision" in PRESETS["openai"]["capabilities"]
    assert PRESETS["ollama"]["api_key_env"] is None


def test_opencode_preset_targets_the_inference_gateway() -> None:
    template = PRESETS["opencode-go"]
    assert template["kind"] == "anthropic-compatible"
    assert template["base_url"] == "https://opencode.ai/inference/go/anthropic"
    assert template["api_key_env"] == "ANTHROPIC_AUTH_TOKEN"
    entry = build_provider_entry("opencode-go", "some-model")
    assert entry["extra_header_env"] == {"x-opencode-session": "LEO_OPENCODE_SESSION"}
    assert entry["extra_headers"] == {"User-Agent": "leo-agent-os/0.1.0"}


def test_opencode_zen_preset_is_the_openai_compatible_surface() -> None:
    template = PRESETS["opencode-zen"]
    assert template["kind"] == "openai-compatible"
    assert template["base_url"] == "https://opencode.ai/zen/v1"
    assert template["api_key_env"] == "OPENCODE_ZEN_API_KEY"
    assert "vision" in template["capabilities"]


def test_opencode_is_a_friendly_alias_for_opencode_go() -> None:
    from leo.onboarding_wizard import _resolve_preset

    name, template = _resolve_preset("opencode")
    assert name == "opencode-go"
    assert template is PRESETS["opencode-go"]


def test_friendly_preset_aliases_are_listed_in_the_menu() -> None:
    from leo.interfaces.cli import _model_presets

    items = _model_presets()
    assert items["opencode"] is items["opencode-go"]
    assert items["go"] is items["opencode-go"]


def test_provider_groups_cover_every_preset_exactly_once() -> None:
    from leo.models.presets import PROVIDER_GROUPS, provider_label

    listed = [name for *_, members in PROVIDER_GROUPS for name in members]
    assert sorted(listed) == sorted(PRESETS)
    assert len(listed) == len(set(listed))
    assert all(provider_label(name) != name for name in PRESETS)


def test_pick_provider_drills_into_a_group(monkeypatch: Any) -> None:
    from leo.models.presets import PROVIDER_GROUPS

    aggregators = next(m for gid, _l, _d, m in PROVIDER_GROUPS if gid == "aggregators")
    calls: list[tuple[str, tuple[str, ...]]] = []
    answers = iter([f"Aggregators ▸ (multi-provider APIs)", "OpenRouter"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        calls.append((prompt, tuple(options)))
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    assert cli_mod._pick_provider() == "openrouter"
    assert calls[0][0] == "Provider (Esc: back)"
    assert "Aggregators ▸ (multi-provider APIs)" in calls[0][1]
    assert calls[1][1] == tuple(
        __import__("leo.models.presets", fromlist=["provider_label"]).provider_label(n)
        for n in aggregators
    )


def test_pick_provider_escape_in_a_group_goes_back_to_the_list(monkeypatch: Any) -> None:
    answers = iter(["Aggregators ▸ (multi-provider APIs)", "", "Local servers ▸ (runs on this machine)", "Ollama"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    assert cli_mod._pick_provider() == "ollama"


def test_pick_provider_escape_at_the_top_returns_empty(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        cli_mod, "select_option", lambda *a, **k: ""
    )
    assert cli_mod._pick_provider() == ""


def test_pick_provider_marks_the_current_provider(monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        seen.setdefault(prompt, default)
        return default

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    assert cli_mod._pick_provider("groq") == "groq"
    assert seen["Provider (Esc: back)"].startswith("Aggregators")
    assert seen["Aggregators: choose a provider (Esc: back)"] == "Groq"



    with pytest.raises(ValueError, match="model id is required"):
        build_provider_entry("openrouter", "  ")
    with pytest.raises(ValueError, match="unknown preset"):
        build_provider_entry("nope", "m")
    with pytest.raises(ValueError, match="environment-variable NAME"):
        build_provider_entry("openrouter", "m", api_key_env="sk-live-secret-value-123456")
    entry = build_provider_entry("groq", "llama-3.3-70b", capabilities=["text", "tools"])
    assert entry["model"] == "llama-3.3-70b"
    assert entry["capabilities"] == ["text", "tools"]
    assert entry["base_url"].startswith("https://")


def test_add_provider_writes_validated_yaml_with_backup(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    config.write_text("models:\n  default: mock\n  providers:\n    mock:\n      kind: mock\n")
    entry = build_provider_entry("openrouter", "openrouter/auto")
    result = add_provider("or", entry, config_path=config, make_default=True)
    assert result["success"] is True and result["default"] is True
    data = yaml.safe_load(config.read_text())
    assert data["models"]["default"] == "or"
    assert data["models"]["providers"]["or"]["model"] == "openrouter/auto"
    # the pre-existing provider survived the merge
    assert data["models"]["providers"]["mock"]["kind"] == "mock"
    # a second write keeps a timestamped backup of the first
    add_provider("or2", build_provider_entry("groq", "m"), config_path=config)
    backups = list(tmp_path.glob("leo.yaml.bak-*"))
    assert backups, "the previous config must be backed up"


def test_add_provider_never_accepts_secret_values(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    with pytest.raises(ValueError, match="credential value"):
        add_provider(
            "leaky",
            {"kind": "openai-compatible", "model": "m",
             "base_url": "https://x.example/v1",
             "extra": "sk-proj-abcdefghijklmnopqrstuvwx"},
            config_path=config,
        )
    assert not config.exists()


def test_model_add_cli_and_presets_listing(tmp_path: Any) -> None:
    runner = CliRunner()
    presets = runner.invoke(cli_mod.cli, ["model", "presets"])
    assert presets.exit_code == 0
    assert "openrouter" in presets.stdout
    config = tmp_path / "leo.yaml"
    added = runner.invoke(cli_mod.cli, [
        "model", "add", "or",
        "--preset", "openrouter",
        "--model", "openrouter/auto",
        "--api-key-env", "OPENROUTER_API_KEY",
        "--config", str(config),
    ])
    assert added.exit_code == 0, added.output
    assert json.loads(added.stdout)["success"] is True
    assert yaml.safe_load(config.read_text())["models"]["providers"]["or"]["api_key_env"] == "OPENROUTER_API_KEY"


def test_bare_leo_prints_help_under_a_pipe() -> None:
    """"Bare leo opens the TUI only for a TTY; piped runs get help."""
    runner = CliRunner()
    result = runner.invoke(cli_mod.cli, [])
    assert result.exit_code == 0
    assert "Usage" in result.stdout


@pytest.mark.asyncio
async def test_model_add_tool_dry_run_previews_without_writing(tmp_path: Any) -> None:
    from leo.tools import model_config_tools

    class Registry:
        def __init__(self) -> None:
            self.specs: list[Any] = []

        def register(self, spec: Any, handler: Any) -> None:
            self.specs.append(spec)

    registry = Registry()
    names = model_config_tools.register(registry)
    assert names == ["model_add"]
    spec = registry.specs[0]
    assert spec.risk.value == "high"
    handler = model_config_tools._model_add
    preview = await handler(
        {"name": "or", "preset": "openrouter", "model": "openrouter/auto",
         "config_path": str(tmp_path / "leo.yaml")},
        {"dry_run": True},
    )
    assert preview["dry_run"] is True and "entry" in preview
    assert not (tmp_path / "leo.yaml").exists()
