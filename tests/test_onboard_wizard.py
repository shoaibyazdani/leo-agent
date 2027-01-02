"""Onboarding wizard: validation order, re-runs and the no-keys-in-YAML rule."""

from __future__ import annotations

import json
import stat
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from leo.config import Settings
from leo.doctor import _channels_check
from leo.interfaces import cli as cli_mod
from leo.models.catalog import CatalogResult, ProbeResult
from leo.onboarding_wizard import WizardAnswers, load_env_file, run_wizard, write_env_file

FAKE_KEY = "unit-key-123"


def _ok_probe(*args: Any, **kwargs: Any) -> ProbeResult:
    return ProbeResult(True, "key accepted", ("model-a", "model-b"))


def _installer(**kwargs: Any) -> dict[str, Any]:
    return {"ok": True, "detail": "unit service installed"}


def _answers(**overrides: Any) -> WizardAnswers:
    values: dict[str, Any] = {
        "preset": "openrouter",
        "api_key": FAKE_KEY,
        "model": "model-a",
        "install_service": True,
    }
    values.update(overrides)
    return WizardAnswers(**values)


def test_wizard_writes_config_env_and_channels_without_secrets_in_yaml(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(
            channels=["both"],
            channel_owners={"telegram": ["12345"], "whatsapp": ["+15551234567"]},
            telegram_token="telegram-unit-token",
            whatsapp_token="whatsapp-unit-token",
            whatsapp_phone_id="phone-id-123",
        ),
        config_path=config,
        env_file=env_file,
        probe=_ok_probe,
        service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["default"] == "openrouter"
    assert data["models"]["fallback"] == "openrouter-fallback-1"
    assert data["models"]["providers"]["openrouter"]["api_key_env"] == "OPENROUTER_API_KEY"
    assert data["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"
    assert data["models"]["vision"]["provider"] == "openrouter-vision"
    assert data["channels"]["policies"]["telegram"]["allow"] == ["12345"]
    assert data["channels"]["policies"]["whatsapp"]["allow"] == ["+15551234567"]
    for secret in (FAKE_KEY, "telegram-unit-token", "whatsapp-unit-token"):
        assert secret not in config.read_text()
    env = load_env_file(env_file)
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY
    assert env["TELEGRAM_BOT_TOKEN"] == "telegram-unit-token"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_wizard_creates_a_distinct_key_env_per_tier(tmp_path: Any) -> None:
    """R6: default, fallback and vision slots must not share one env name."""
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(), config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    providers = data["models"]["providers"]
    assert providers["openrouter"]["api_key_env"] == "OPENROUTER_API_KEY"
    assert (
        providers["openrouter-fallback-1"]["api_key_env"]
        == "OPENROUTER_FALLBACK_1_API_KEY"
    )
    assert providers["openrouter-vision"]["api_key_env"] == "OPENROUTER_VISION_API_KEY"
    env = load_env_file(env_file)
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY
    assert env["OPENROUTER_FALLBACK_1_API_KEY"] == FAKE_KEY
    assert env["OPENROUTER_VISION_API_KEY"] == FAKE_KEY
    assert FAKE_KEY not in config.read_text()


def test_explicit_per_tier_keys_are_written_separately(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(
            mode="advanced", model="model-a",
            fallback_models=["model-b"], vision_model="vision-1",
            fallback_key_envs=["FALLBACK_ONLY_KEY"],
            fallback_keys=["fallback-secret"],
            vision_key_env="VISION_ONLY_KEY", vision_key="vision-secret",
        ),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert (
        data["models"]["providers"]["openrouter-fallback-1"]["api_key_env"]
        == "FALLBACK_ONLY_KEY"
    )
    assert (
        data["models"]["providers"]["openrouter-vision"]["api_key_env"]
        == "VISION_ONLY_KEY"
    )
    env = load_env_file(env_file)
    assert env["FALLBACK_ONLY_KEY"] == "fallback-secret"
    assert env["VISION_ONLY_KEY"] == "vision-secret"
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY
    rendered = config.read_text()
    assert "fallback-secret" not in rendered and "vision-secret" not in rendered


def test_onboard_cli_accepts_per_tier_key_flags(tmp_path: Any, monkeypatch: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--yes", "--provider", "openrouter", "--model", "model-a",
        "--key", FAKE_KEY,
        "--fallback", "model-b", "--fallback-key-env", "CLI_FALLBACK_KEY",
        "--fallback-key", "cli-fallback-value",
        "--vision-model", "vision-1", "--vision-key-env", "CLI_VISION_KEY",
        "--vision-key", "cli-vision-value",
        "--config", str(config), "--env-file", str(env_file),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    data = yaml.safe_load(config.read_text())
    assert (
        data["models"]["providers"]["openrouter-fallback-1"]["api_key_env"]
        == "CLI_FALLBACK_KEY"
    )
    assert (
        data["models"]["providers"]["openrouter-vision"]["api_key_env"]
        == "CLI_VISION_KEY"
    )
    env = load_env_file(env_file)
    assert env["CLI_FALLBACK_KEY"] == "cli-fallback-value"
    assert env["CLI_VISION_KEY"] == "cli-vision-value"
    assert "cli-fallback-value" not in config.read_text()
    assert "cli-vision-value" not in result.stdout


def test_bad_key_is_rejected_before_any_write(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(api_key="unit-bad-key"),
        config_path=config,
        env_file=env_file,
        probe=lambda *a, **k: ProbeResult(False, "authentication rejected (HTTP 401)"),
        service_installer=_installer,
    )
    assert not result.ok
    assert "authentication rejected" in result.error
    assert not config.exists() and not env_file.exists()


def test_rerun_updates_existing_setup_and_preserves_unrelated_data(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    config.write_text(yaml.safe_dump({
        "app_name": "Custom LEO",
        "models": {
            "default": "mock",
            "providers": {"mock": {"kind": "mock", "model": "mock-1"}},
        },
    }))
    env_file = tmp_path / "env"
    env_file.write_text("UNRELATED=keep-me\nOPENROUTER_API_KEY=old-value\n")
    first = run_wizard(
        _answers(), config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert first.ok, first.error
    second = run_wizard(
        _answers(model="model-b"),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert second.ok, second.error
    data = yaml.safe_load(config.read_text())
    assert data["app_name"] == "Custom LEO"
    assert data["models"]["providers"]["mock"]["kind"] == "mock"
    assert data["models"]["providers"]["openrouter"]["model"] == "model-b"
    assert len(data["models"]["providers"]) == 4  # mock + primary + fallback + vision
    env = load_env_file(env_file)
    assert env["UNRELATED"] == "keep-me"
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY
    assert config.with_name("leo.yaml.bak-onboard").is_file()


def test_rerun_preserves_transport_details_on_every_tier(tmp_path: Any) -> None:
    """A re-run rebuilds slots from the preset; unknown fields must survive."""
    config = tmp_path / "leo.yaml"
    shared = {
        "kind": "openai-compatible",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "context_window": 1_000_000,
        "cost_per_million_input": 0.5,
        "cost_per_million_output": 1.5,
        "timeout_seconds": 42,
        "extra_headers": {"X-Gateway": "unit"},
    }
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "openrouter",
            "providers": {
                "openrouter": {**shared, "model": "model-a"},
                "openrouter-fallback-1": {**shared, "model": "model-b"},
                "openrouter-vision": {**shared, "model": "vision-1"},
            },
        },
    }))
    result = run_wizard(
        _answers(
            mode="advanced", model="model-a",
            fallback_models=["model-b"], vision_model="vision-1",
        ),
        config_path=config, env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    providers = yaml.safe_load(config.read_text())["models"]["providers"]
    for slot in ("openrouter", "openrouter-fallback-1", "openrouter-vision"):
        entry = providers[slot]
        assert entry["context_window"] == 1_000_000, slot
        assert entry["cost_per_million_input"] == 0.5, slot
        assert entry["timeout_seconds"] == 42, slot
        assert entry["extra_headers"] == {"X-Gateway": "unit"}, slot


def test_rerun_enables_a_previously_disabled_default_slot(tmp_path: Any) -> None:
    """Re-running onboard over a disabled slot enables it while keeping transport fields."""
    config = tmp_path / "leo.yaml"
    shared = {
        "kind": "openai-compatible",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "context_window": 1_000_000,
        "cost_per_million_input": 0.5,
        "cost_per_million_output": 1.5,
        "timeout_seconds": 42,
        "extra_headers": {"X-Gateway": "unit"},
        "enabled": False,
    }
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "openrouter",
            "providers": {
                "openrouter": {**shared, "model": "old"},
                "openrouter-fallback-1": {**shared, "model": "model-b"},
                "openrouter-vision": {**shared, "model": "vision-1"},
                "untouched": {"kind": "openai-compatible", "model": "other", "enabled": False},
            },
        },
    }))
    result = run_wizard(
        _answers(
            mode="advanced", model="model-a",
            fallback_models=["model-b"], vision_model="vision-1",
        ),
        config_path=config, env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    providers = data["models"]["providers"]
    for slot in (data["models"]["default"], data["models"]["fallback"], data["models"]["vision"]["provider"]):
        entry = providers[slot]
        assert entry["enabled"] is True, slot
        assert entry["timeout_seconds"] == 42, slot
        assert entry["extra_headers"] == {"X-Gateway": "unit"}, slot
    assert providers["untouched"]["enabled"] is False

def test_rerun_merges_operator_headers_into_a_preset_that_defines_its_own(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """opencode-go defines extra_headers; operator keys must still survive."""
    monkeypatch.delenv("LEO_OPENCODE_SESSION", raising=False)
    config = tmp_path / "leo.yaml"
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "opencode-go",
            "providers": {
                "opencode-go": {
                    "kind": "anthropic-compatible",
                    "model": "model-a",
                    "api_key_env": "ANTHROPIC_AUTH_TOKEN",
                    "extra_headers": {"user-agent": "operator/9", "X-Gateway": "unit"},
                    "extra_header_env": {
                        "X-OpenCode-Session": "OLD_SESSION",
                        "X-Gateway-Token": "GATEWAY_TOKEN",
                    },
                },
            },
        },
    }))
    result = run_wizard(
        _answers(preset="opencode-go"),
        config_path=config, env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    entry = yaml.safe_load(config.read_text())["models"]["providers"]["opencode-go"]
    # The preset's User-Agent wins even against the lowercase spelling,
    # and the stale X-OpenCode-Session env entry is dropped, not kept
    # alongside x-opencode-session; operator keys survive.
    assert entry["extra_headers"] == {
        "User-Agent": "leo-agent-os/0.1.0",
        "X-Gateway": "unit",
    }
    assert entry["extra_header_env"] == {
        "x-opencode-session": "LEO_OPENCODE_SESSION",
        "X-Gateway-Token": "GATEWAY_TOKEN",
    }


def test_opencode_preset_collects_and_keeps_its_session_header(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A fresh opencode-go install needs LEO_OPENCODE_SESSION to be routable."""
    monkeypatch.delenv("LEO_OPENCODE_SESSION", raising=False)
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    seen: dict[str, Any] = {}

    def probe(*args: Any, **kwargs: Any) -> ProbeResult:
        seen.update(kwargs)
        return ProbeResult(True, "key accepted", ("model-a",))

    first = run_wizard(
        _answers(preset="opencode-go"),
        config_path=config, env_file=env_file,
        probe=probe, service_installer=_installer,
    )
    assert first.ok, first.error
    env = load_env_file(env_file)
    session = env["LEO_OPENCODE_SESSION"]
    assert session
    assert seen["extra_headers"]["x-opencode-session"] == session
    assert seen["extra_headers"]["User-Agent"].startswith("leo-agent-os/")
    data = yaml.safe_load(config.read_text())
    assert data["models"]["providers"]["opencode-go"]["extra_header_env"] == {
        "x-opencode-session": "LEO_OPENCODE_SESSION"
    }
    assert session not in config.read_text()

    # A re-run keeps the same stable session id instead of minting a new one.
    second = run_wizard(
        _answers(preset="opencode-go"),
        config_path=config, env_file=env_file,
        probe=probe, service_installer=_installer,
    )
    assert second.ok, second.error
    assert load_env_file(env_file)["LEO_OPENCODE_SESSION"] == session


def test_onboard_advanced_menus_keep_the_full_catalog_and_many_fallbacks(
    tmp_path: Any, monkeypatch: Any
) -> None:
    catalog_models = tuple(f"m-{i}" for i in range(25)) + ("none-model",)
    monkeypatch.setattr(
        "leo.models.catalog.fetch_catalog",
        lambda *a, **k: CatalogResult(True, models=catalog_models, detail="unit"),
    )
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    seen: dict[str, tuple[str, ...]] = {}
    answers = iter([
        catalog_models[0], "m-1", "m-2", "done", "none-model", "none",
    ])

    def fake_select(prompt: str, options: tuple[str, ...], default: str = None, **_: Any) -> str:
        if prompt.startswith("Setup mode"):
            return default
        seen[prompt] = tuple(options)
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--provider", "openrouter", "--key", FAKE_KEY,
        "--mode", "advanced", "--config", str(config),
        "--env-file", str(tmp_path / "env"), "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    # Every catalog model is offered, not just the first 20.
    assert catalog_models[-1] in seen["Default model"]
    providers = yaml.safe_load(config.read_text())["models"]["providers"]
    assert providers["openrouter-fallback-1"]["model"] == "m-1"
    assert providers["openrouter-fallback-2"]["model"] == "m-2"
    # A vision id that merely starts with "none" is not the skip sentinel.
    assert providers["openrouter-vision"]["model"] == "none-model"


def test_quick_mode_also_offers_the_model_picker(tmp_path: Any, monkeypatch: Any) -> None:
    """The model list is a first-class step, not an advanced-only extra."""
    catalog_models = ("m-0", "m-1")
    monkeypatch.setattr(
        "leo.models.catalog.fetch_catalog",
        lambda *a, **k: CatalogResult(True, models=catalog_models, detail="unit"),
    )
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    seen: dict[str, tuple[str, ...]] = {}
    answers = iter(["m-1", "done", "none (use default)", "none"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        if prompt.startswith("Setup mode"):
            return default
        seen[prompt] = tuple(options)
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--provider", "openrouter", "--key", FAKE_KEY, "--mode", "quick",
        "--config", str(config), "--env-file", str(tmp_path / "env"),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    assert seen["Default model"] == catalog_models
    assert yaml.safe_load(config.read_text())["models"]["providers"]["openrouter"]["model"] == "m-1"


def test_channel_without_token_is_rejected_before_writes(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    result = run_wizard(
        _answers(channels=["telegram"]),
        config_path=config, env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert not result.ok and "bot token" in result.error
    assert not config.exists()


def test_advanced_mode_honours_explicit_vision_and_fallback(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    result = run_wizard(
        _answers(
            mode="advanced", model="model-a",
            fallback_models=["model-b", "model-a"], vision_model="vision-1",
        ),
        config_path=config, env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["providers"]["openrouter-vision"]["model"] == "vision-1"
    assert "vision" in data["models"]["providers"]["openrouter-vision"]["capabilities"]
    assert data["models"]["fallback"] == "openrouter-fallback-1"


def test_onboard_cli_noninteractive_flow(tmp_path: Any, monkeypatch: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "cli-unit-token")
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--yes", "--provider", "openrouter", "--model", "model-a",
        "--key", FAKE_KEY, "--config", str(config), "--env-file", str(env_file),
        "--channel", "telegram", "--telegram-owner", "12345",
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert yaml.safe_load(config.read_text())["channels"]["policies"]["telegram"]["allow"] == ["12345"]
    assert FAKE_KEY not in config.read_text()
    assert FAKE_KEY not in result.stdout
    assert load_env_file(env_file)["OPENROUTER_API_KEY"] == FAKE_KEY


def test_onboard_cli_rejects_bad_key_without_writing(tmp_path: Any, monkeypatch: Any) -> None:
    config = tmp_path / "leo.yaml"
    monkeypatch.setattr(
        "leo.onboarding_wizard.probe_provider",
        lambda *a, **k: ProbeResult(False, "authentication rejected (HTTP 401)"),
    )
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--yes", "--provider", "openrouter", "--model", "model-a",
        "--key", "bad-unit-key", "--config", str(config),
        "--env-file", str(tmp_path / "env"), "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 1, result.output
    assert "authentication rejected" in result.stdout
    assert "bad-unit-key" not in result.stdout
    assert not config.exists()


def test_rerun_without_a_fallback_preserves_existing_routing(tmp_path: Any) -> None:
    """B3: a re-run that names no fallback keeps the working fallback."""
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    first = run_wizard(
        _answers(mode="advanced", fallback_models=["model-b"]),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert first.ok, first.error
    before = yaml.safe_load(config.read_text())
    assert before["models"]["fallback"] == "openrouter-fallback-1"
    assert before["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"

    second = run_wizard(
        _answers(mode="advanced", model="model-a"),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert second.ok, second.error
    after = yaml.safe_load(config.read_text())
    assert after["models"]["fallback"] == "openrouter-fallback-1"
    assert after["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"


def test_quick_rerun_keeps_the_existing_fallback(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    first = run_wizard(
        _answers(), config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert first.ok, first.error
    assert yaml.safe_load(config.read_text())["models"]["fallback"] == "openrouter-fallback-1"

    second = run_wizard(
        _answers(), config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert second.ok, second.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["fallback"] == "openrouter-fallback-1"
    assert data["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"


def test_wizard_reports_only_the_routed_fallback(tmp_path: Any) -> None:
    """S1: extra fallback slots are configured but the output says so."""
    result = run_wizard(
        _answers(mode="advanced", fallback_models=["model-b", "model-a"]),
        config_path=tmp_path / "leo.yaml", env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    detail = next(step["detail"] for step in result.steps if step["step"] == "model")
    assert "fallback=model-b" in detail
    assert "1 extra slot(s) configured but not routed" in detail
    assert "fallback(s)=2" not in detail


def _configured_setup(tmp_path: Any) -> tuple[Any, Any]:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(), config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    return config, env_file


def test_configure_refuses_a_new_tier_when_the_primary_key_is_missing(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """S5: never write a slot whose key env has no value for doctor to flag."""
    config = tmp_path / "leo.yaml"
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "or",
            "providers": {
                "or": {
                    "kind": "openai-compatible",
                    "base_url": "https://example.invalid/v1",
                    "api_key_env": "ABSENT_KEY",
                    "model": "model-a",
                },
            },
        },
    }))
    env_file = tmp_path / "env"
    monkeypatch.delenv("ABSENT_KEY", raising=False)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "configure", "--fallback", "model-b",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert result.exit_code == 1, result.output
    assert "no key value" in result.stdout
    data = yaml.safe_load(config.read_text())
    assert "or-fallback-1" not in data["models"]["providers"]
    assert not config.with_name("leo.yaml.bak-configure").exists()


def test_rerun_migrates_a_preserved_fallback_to_a_per_tier_env(tmp_path: Any) -> None:
    """N7: pre-fix installs get a rotatable fallback env on re-run."""
    config = tmp_path / "leo.yaml"
    shared = {
        "kind": "openai-compatible",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "OPENROUTER_API_KEY",
    }
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "openrouter",
            "fallback": "openrouter-fallback-1",
            "providers": {
                "openrouter": {**shared, "model": "model-a"},
                "openrouter-fallback-1": {**shared, "model": "model-b"},
            },
        },
    }))
    env_file = tmp_path / "env"
    env_file.write_text("OPENROUTER_API_KEY=old-value\n")
    result = run_wizard(
        _answers(api_key=None),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["fallback"] == "openrouter-fallback-1"
    assert (
        data["models"]["providers"]["openrouter-fallback-1"]["api_key_env"]
        == "OPENROUTER_FALLBACK_1_API_KEY"
    )
    assert data["models"]["providers"]["openrouter"]["api_key_env"] == "OPENROUTER_API_KEY"
    env = load_env_file(env_file)
    assert env["OPENROUTER_FALLBACK_1_API_KEY"] == "old-value"


def test_advanced_rerun_migrates_a_preserved_vision_env(tmp_path: Any) -> None:
    """N8: vision analog of N7 for an Advanced re-run with no vision model."""
    config = tmp_path / "leo.yaml"
    shared = {
        "kind": "openai-compatible",
        "base_url": "https://example.invalid/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "capabilities": ["text", "vision"],
    }
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "openrouter",
            "providers": {
                "openrouter": {**shared, "model": "model-a"},
                "openrouter-vision": {**shared, "model": "vision-1"},
            },
            "vision": {"enabled": True, "provider": "openrouter-vision"},
        },
    }))
    env_file = tmp_path / "env"
    env_file.write_text("OPENROUTER_API_KEY=old-value\n")
    result = run_wizard(
        _answers(mode="advanced", api_key=None, vision_model=None),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["vision"]["provider"] == "openrouter-vision"
    assert (
        data["models"]["providers"]["openrouter-vision"]["api_key_env"]
        == "OPENROUTER_VISION_API_KEY"
    )
    env = load_env_file(env_file)
    assert env["OPENROUTER_VISION_API_KEY"] == "old-value"


def test_rerun_does_not_rewrite_the_default_entry_as_a_tier(tmp_path: Any) -> None:
    """N10: a preserved fallback/vision naming the default slot is not a tier."""
    config = tmp_path / "leo.yaml"
    config.write_text(yaml.safe_dump({
        "models": {
            "default": "openrouter",
            "fallback": "openrouter",
            "vision": {"enabled": True, "provider": "openrouter"},
            "providers": {
                "openrouter": {
                    "kind": "openai-compatible",
                    "base_url": "https://example.invalid/v1",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "model": "model-a",
                    "capabilities": ["text", "vision"],
                },
            },
        },
    }))
    env_file = tmp_path / "env"
    env_file.write_text("OPENROUTER_API_KEY=old-value\n")
    result = run_wizard(
        _answers(mode="advanced", api_key=None, vision_model=None),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert result.ok, result.error
    data = yaml.safe_load(config.read_text())
    assert data["models"]["default"] == "openrouter"
    assert data["models"]["fallback"] == "openrouter"
    assert data["models"]["providers"]["openrouter"]["api_key_env"] == "OPENROUTER_API_KEY"
    env = load_env_file(env_file)
    assert "OPENROUTER_VISION_API_KEY" not in env
    assert "OPENROUTER_FALLBACK_1_API_KEY" not in env


def test_configure_changes_one_model_without_the_wizard(tmp_path: Any) -> None:
    config, env_file = _configured_setup(tmp_path)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "configure", "--model", "model-z",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert result.exit_code == 0, result.output
    data = yaml.safe_load(config.read_text())
    assert data["models"]["providers"]["openrouter"]["model"] == "model-z"
    assert data["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"
    assert config.with_name("leo.yaml.bak-configure").is_file()


def test_configure_fallback_creates_its_own_key_env(tmp_path: Any) -> None:
    """A tier added later must not silently reuse the default's env name."""
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    first = run_wizard(
        _answers(mode="advanced", model="model-a"),
        config_path=config, env_file=env_file,
        probe=_ok_probe, service_installer=_installer,
    )
    assert first.ok, first.error
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "configure", "--fallback", "model-c",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert result.exit_code == 0, result.output
    data = yaml.safe_load(config.read_text())
    assert (
        data["models"]["providers"]["openrouter-fallback-1"]["api_key_env"]
        == "OPENROUTER_FALLBACK_1_API_KEY"
    )
    env = load_env_file(env_file)
    assert env["OPENROUTER_FALLBACK_1_API_KEY"] == FAKE_KEY
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY


def test_configure_key_can_use_a_per_slot_env(tmp_path: Any) -> None:
    """S2: a fallback/vision slot can carry its own key env."""
    config, env_file = _configured_setup(tmp_path)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "configure", "--provider", "openrouter-fallback-1",
        "--key", "tier-key-value", "--key-env", "OPENROUTER_FALLBACK_KEY",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert result.exit_code == 0, result.output
    data = yaml.safe_load(config.read_text())
    slot = data["models"]["providers"]["openrouter-fallback-1"]
    assert slot["api_key_env"] == "OPENROUTER_FALLBACK_KEY"
    assert "tier-key-value" not in config.read_text()
    env = load_env_file(env_file)
    assert env["OPENROUTER_FALLBACK_KEY"] == "tier-key-value"
    assert env["OPENROUTER_API_KEY"] == FAKE_KEY  # the primary slot keeps its key


def test_configure_channel_adds_and_removes_one_channel(tmp_path: Any, monkeypatch: Any) -> None:
    config, env_file = _configured_setup(tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unit-telegram-token")
    cli_mod._state.clear()
    added = CliRunner().invoke(cli_mod.cli, [
        "configure", "--channel", "telegram", "--telegram-owner", "12345",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert added.exit_code == 0, added.output
    data = yaml.safe_load(config.read_text())
    assert data["channels"]["policies"]["telegram"]["allow"] == ["12345"]

    removed = CliRunner().invoke(cli_mod.cli, [
        "configure", "--remove-channel", "telegram",
        "--config", str(config), "--env-file", str(env_file),
    ])
    assert removed.exit_code == 0, removed.output
    data = yaml.safe_load(config.read_text())
    assert "telegram" not in data["channels"]["policies"]
    # Unrelated routing survived both edits.
    assert data["models"]["providers"]["openrouter-fallback-1"]["model"] == "model-b"


def test_configure_requires_exactly_one_area(tmp_path: Any) -> None:
    config, _ = _configured_setup(tmp_path)
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "configure", "--model", "model-z", "--channel", "telegram", "--config", str(config),
    ])
    assert result.exit_code == 2, result.output
    assert "one area at a time" in result.stdout


def test_onboard_finishing_doctor_uses_the_same_env_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """B1(b): a custom --env-file is handed to the finishing doctor run."""
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "custom-env"
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    calls: dict[str, Any] = {}
    monkeypatch.setattr(cli_mod, "doctor", lambda **kwargs: calls.update(kwargs))
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--yes", "--provider", "openrouter", "--model", "model-a",
        "--key", FAKE_KEY, "--config", str(config), "--env-file", str(env_file),
        "--no-service",
    ])
    assert result.exit_code == 0, result.output
    assert calls["config"] == str(config)
    assert calls["env_file"] == str(env_file)


def test_write_env_file_drops_duplicate_lines_for_updated_name(tmp_path: Any) -> None:
    env_file = tmp_path / "env"
    env_file.write_text(
        "OPENROUTER_API_KEY=old-first\n"
        "OTHER=keep\n"
        "OPENROUTER_API_KEY=old-second\n"
    )
    write_env_file(env_file, {"OPENROUTER_API_KEY": "new-key"})
    lines = env_file.read_text().splitlines()
    assert [line for line in lines if line.startswith("OPENROUTER_API_KEY=")] == [
        "OPENROUTER_API_KEY=new-key"
    ]
    assert load_env_file(env_file) == {"OPENROUTER_API_KEY": "new-key", "OTHER": "keep"}
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_write_env_file_drops_export_duplicate_and_keeps_unrelated(tmp_path: Any) -> None:
    env_file = tmp_path / "env"
    env_file.write_text(
        "# rotated by hand\n"
        "export OPENROUTER_API_KEY=old-first\n"
        "OTHER=first\n"
        "export OPENROUTER_API_KEY=old-second\n"
        "OTHER=second\n"
    )
    write_env_file(env_file, {"OPENROUTER_API_KEY": "new-key"})
    text = env_file.read_text()
    assert text.count("OPENROUTER_API_KEY") == 1
    assert "# rotated by hand" in text
    # Duplicates of names that are not being updated are left alone.
    assert "OTHER=first" in text and "OTHER=second" in text
    assert load_env_file(env_file)["OPENROUTER_API_KEY"] == "new-key"
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600


def test_onboard_custom_provider_with_base_url_uses_override_for_catalog_and_config(
    tmp_path: Any, monkeypatch: Any
) -> None:
    seen_urls: list[str] = []
    catalog_models = ("custom-m0", "custom-m1")

    def fake_fetch(url: str, *a: Any, **k: Any) -> CatalogResult:
        seen_urls.append(url)
        return CatalogResult(True, models=catalog_models, detail="unit")

    monkeypatch.setattr("leo.models.catalog.fetch_catalog", fake_fetch)
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    seen_prompts: dict[str, tuple[str, ...]] = {}
    answers = iter(["custom-m1", "done", "none (use default)", "none"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        if prompt.startswith("Setup mode"):
            return default
        seen_prompts[prompt] = tuple(options)
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--provider", "openai-compatible",
        "--base-url", "https://example.invalid/v1",
        "--key", FAKE_KEY, "--mode", "quick",
        "--config", str(config), "--env-file", str(tmp_path / "env"),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    assert seen_urls == ["https://example.invalid/v1"]
    assert seen_prompts["Default model"] == catalog_models
    written = yaml.safe_load(config.read_text())["models"]["providers"]["openai-compatible"]
    assert written["base_url"] == "https://example.invalid/v1"
    assert written["model"] == "custom-m1"


def test_onboard_custom_provider_without_base_url_prompts_for_url(
    tmp_path: Any, monkeypatch: Any
) -> None:
    seen_urls: list[str] = []
    catalog_models = ("prompted-m0", "prompted-m1")

    def fake_fetch(url: str, *a: Any, **k: Any) -> CatalogResult:
        seen_urls.append(url)
        return CatalogResult(True, models=catalog_models, detail="unit")

    monkeypatch.setattr("leo.models.catalog.fetch_catalog", fake_fetch)
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    monkeypatch.setattr(cli_mod.typer, "prompt", lambda *a, **k: "https://custom.invalid/v1")
    answers = iter(["prompted-m0", "done", "none (use default)", "none"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        if prompt.startswith("Setup mode"):
            return default
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--provider", "openai-compatible",
        "--key", FAKE_KEY, "--mode", "quick",
        "--config", str(config), "--env-file", str(tmp_path / "env"),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    assert seen_urls == ["https://custom.invalid/v1"]
    written = yaml.safe_load(config.read_text())["models"]["providers"]["openai-compatible"]
    assert written["base_url"] == "https://custom.invalid/v1"


def test_onboard_builtin_provider_with_base_url_override_queries_override(
    tmp_path: Any, monkeypatch: Any
) -> None:
    seen_urls: list[str] = []

    def fake_fetch(url: str, *a: Any, **k: Any) -> CatalogResult:
        seen_urls.append(url)
        return CatalogResult(True, models=("m-0",), detail="unit")

    monkeypatch.setattr("leo.models.catalog.fetch_catalog", fake_fetch)
    monkeypatch.setattr("leo.onboarding_wizard.probe_provider", _ok_probe)
    answers = iter(["m-0", "done", "none (use default)", "none"])

    def fake_select(prompt: str, options: tuple[str, ...], default: Any = None, **_: Any) -> str:
        if prompt.startswith("Setup mode"):
            return default
        return next(answers)

    monkeypatch.setattr(cli_mod, "select_option", fake_select)
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--provider", "openrouter",
        "--base-url", "https://override.invalid/v1",
        "--key", FAKE_KEY, "--mode", "quick",
        "--config", str(config), "--env-file", str(tmp_path / "env"),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code == 0, result.output
    assert seen_urls == ["https://override.invalid/v1"]


def test_onboard_yes_custom_provider_without_base_url_fails_early_without_writes(
    tmp_path: Any,
) -> None:
    cli_mod._state.clear()
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = CliRunner().invoke(cli_mod.cli, [
        "onboard", "--yes", "--provider", "openai-compatible",
        "--model", "some-model", "--key", FAKE_KEY,
        "--config", str(config), "--env-file", str(env_file),
        "--no-service", "--skip-doctor",
    ])
    assert result.exit_code != 0
    assert "--base-url" in result.output
    assert not config.exists()
    assert not env_file.exists()


_CHANNEL_CREDENTIALS = {
    "telegram": {"telegram_token": "telegram-unit-token"},
    "whatsapp": {"whatsapp_token": "whatsapp-unit-token", "whatsapp_phone_id": "phone-id-123"},
}


def _onboard_channel(tmp_path: Any, channel: str, owners: list[str]) -> Any:
    return run_wizard(
        _answers(
            channels=[channel], channel_owners={channel: owners},
            **_CHANNEL_CREDENTIALS[channel],
        ),
        config_path=tmp_path / "leo.yaml", env_file=tmp_path / "env",
        probe=_ok_probe, service_installer=_installer,
    )


@pytest.mark.parametrize("channel", ["telegram", "whatsapp"])
@pytest.mark.parametrize("owners", [[], ["", "  "]])
def test_channel_without_an_allowlist_is_rejected_before_writes(
    tmp_path: Any, channel: str, owners: list[str]
) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    config.write_text("models: {}\n")
    env_file.write_text("UNRELATED=1\n")
    installs: list[dict[str, Any]] = []
    result = run_wizard(
        _answers(
            channels=[channel], channel_owners={channel: owners},
            **_CHANNEL_CREDENTIALS[channel],
        ),
        config_path=config, env_file=env_file, probe=_ok_probe,
        service_installer=lambda **kwargs: installs.append(kwargs) or {"ok": True},
    )
    assert not result.ok
    assert result.error == f"{channel} needs an allowlist; pass --{channel}-owner"
    assert config.read_text() == "models: {}\n"
    assert env_file.read_text() == "UNRELATED=1\n"
    assert not installs


@pytest.mark.parametrize("channel", ["telegram", "whatsapp"])
def test_rerun_preserves_then_replaces_the_allowlist(tmp_path: Any, channel: str) -> None:
    config = tmp_path / "leo.yaml"

    def allow() -> list[str]:
        return yaml.safe_load(config.read_text())["channels"]["policies"][channel]["allow"]

    for owners, expected in (
        (["12345"], ["12345"]),
        ([], ["12345"]),
        (["67890"], ["67890"]),
    ):
        result = _onboard_channel(tmp_path, channel, owners)
        assert result.ok, result.error
        assert allow() == expected
        settings = Settings.model_validate(yaml.safe_load(config.read_text()))
        # The doctor row never reports the allowlist as empty.
        with pytest.MonkeyPatch.context() as env:
            for name, value in load_env_file(tmp_path / "env").items():
                env.setenv(name, value)
            passed, detail = _channels_check(settings, lambda: False).run()
        assert passed and "empty allowlist" not in detail, detail


@pytest.mark.parametrize("channel", ["telegram", "whatsapp"])
@pytest.mark.parametrize(
    ("allow", "expected"),
    [("[12345]", ["12345"]), ("'12345'", None), ("null", None), ("['']", None)],
)
def test_rerun_handles_a_hand_edited_allowlist(
    tmp_path: Any, channel: str, allow: str, expected: list[str] | None
) -> None:
    config = tmp_path / "leo.yaml"
    original = f"channels:\n  policies:\n    {channel}:\n      allow: {allow}\n"
    config.write_text(original)
    result = _onboard_channel(tmp_path, channel, [])
    if expected is None:
        assert not result.ok and "needs an allowlist" in result.error
        assert config.read_text() == original
    else:
        assert result.ok, result.error
        data = yaml.safe_load(config.read_text())
        assert data["channels"]["policies"][channel]["allow"] == expected


@pytest.mark.parametrize("bad_env", ["my_key", "M", "_KEY"])
def test_onboard_rejects_invalid_primary_key_env_before_writing_or_probing(
    tmp_path: Any, bad_env: str
) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    original_config = "providers:\n  default: {}\n"
    original_env = "EXISTING_KEY=keep\n"
    config.write_text(original_config)
    env_file.write_text(original_env)
    probed: list[str] = []

    def _fail_probe(*args: Any, **kwargs: Any) -> ProbeResult:
        probed.append("called")
        return _ok_probe(*args, **kwargs)

    result = run_wizard(
        _answers(api_key_env=bad_env),
        config_path=config,
        env_file=env_file,
        probe=_fail_probe,
        service_installer=_installer,
    )
    assert not result.ok
    assert "api_key_env" in result.error
    assert probed == []
    assert config.read_text() == original_config
    assert env_file.read_text() == original_env


def test_onboard_accepts_valid_custom_primary_key_env(tmp_path: Any) -> None:
    config = tmp_path / "leo.yaml"
    env_file = tmp_path / "env"
    result = run_wizard(
        _answers(api_key_env="CUSTOM_KEY"),
        config_path=config,
        env_file=env_file,
        probe=_ok_probe,
        service_installer=_installer,
    )
    assert result.ok, result.error
    assert load_env_file(env_file)["CUSTOM_KEY"] == FAKE_KEY
