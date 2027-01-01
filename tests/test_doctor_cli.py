"""Doctor diagnostics: pass/fail rows, exit codes, --fix and --json."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from leo import db
from leo.config import Settings
from leo.doctor import _models_check, run_diagnostics
from leo.interfaces import cli as cli_mod
from leo.models.catalog import ProbeResult

KEY_NAME = "UNIT_DOCTOR_KEY"


def _config(tmp_path: Any, *, data_dir: Any | None = None) -> Any:
    path = tmp_path / "leo.yaml"
    path.write_text(yaml.safe_dump({
        "paths": {"data": str(data_dir or (tmp_path / "data"))},
        "models": {
            "default": "or",
            "fallback": "mock",
            "providers": {
                "or": {
                    "kind": "openai-compatible",
                    "base_url": "https://example.invalid/v1",
                    "api_key_env": KEY_NAME,
                    "model": "model-a",
                },
                "mock": {"kind": "mock", "model": "mock-1"},
            },
        },
        "channels": {"policies": {"telegram": {"mode": "allowlist", "allow": ["12345"]}}},
    }))
    return path


def _clean_env(monkeypatch: Any) -> None:
    # An operator shell may point config at its own inference gateway; doctor
    # tests must stay deterministic.
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(name, raising=False)


def _healthy_environment(tmp_path: Any, monkeypatch: Any) -> tuple[Any, Any]:
    _clean_env(monkeypatch)
    path = _config(tmp_path)
    monkeypatch.setenv(KEY_NAME, "unit-doctor-key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unit-telegram-token")
    env_file = tmp_path / "env"
    env_file.write_text(
        f"{KEY_NAME}=unit-doctor-key\nTELEGRAM_BOT_TOKEN=unit-telegram-token\n",
        encoding="utf-8",
    )
    # `leo doctor` resolves the env file from LEO_ENV_FILE, falling back to
    # ~/.config/leo/env. Without this the keys check reads the operator's real
    # file on a dev box (passes) and a non-existent one on CI (fails).
    monkeypatch.setenv("LEO_ENV_FILE", str(env_file))
    asyncio.run(db.initialize(tmp_path / "data" / "leo.db"))
    return path, env_file


def test_doctor_reports_one_pass_row_per_check(tmp_path: Any, monkeypatch: Any) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    monkeypatch.setattr("leo.doctor._service_status", lambda: {"ok": True, "detail": "unit service active"})
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    for name in ("config", "keys", "provider", "models", "database", "service", "channels"):
        assert f"PASS {name}:" in result.output
    assert "8/8 checks passed" in result.output
    assert "unit-doctor-key" not in result.output


def test_doctor_names_failures_and_exits_nonzero(tmp_path: Any, monkeypatch: Any) -> None:
    _clean_env(monkeypatch)
    config = _config(tmp_path)
    env_file = tmp_path / "missing-env"
    monkeypatch.delenv(KEY_NAME, raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    # Point at the (absent) file so the operator's real ~/.config/leo/env cannot
    # supply the credentials this test asserts are missing.
    monkeypatch.setenv("LEO_ENV_FILE", str(env_file))
    monkeypatch.setattr("leo.doctor._service_status", lambda: {"ok": False, "detail": "unit service stopped"})
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(False, "authentication rejected (HTTP 401)"),
    )
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config)])
    assert result.exit_code == 1, result.output
    for name in ("keys", "provider", "database", "service", "channels"):
        assert f"FAIL {name}:" in result.output
    assert "authentication rejected" in result.output
    assert re.search(r"\d+/8 checks passed", result.output)


def test_doctor_fix_repairs_directories_and_restarts_service(tmp_path: Any, monkeypatch: Any) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    # Start with no database and a stopped service; both are safe to repair.
    (tmp_path / "data" / "leo.db").unlink()
    calls = {"status": 0, "restart": 0}

    def status() -> dict[str, Any]:
        calls["status"] += 1
        active = calls["status"] > 1
        return {"ok": active, "detail": "unit service active" if active else "unit service stopped"}

    def restart() -> dict[str, Any]:
        calls["restart"] += 1
        return {"ok": True, "detail": "unit service restarted"}

    monkeypatch.setattr("leo.doctor._service_status", status)
    monkeypatch.setattr("leo.doctor._restart_service", restart)
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config), "--fix"])
    assert result.exit_code == 0, result.output
    assert "PASS database:" in result.output and "(fixed)" in result.output
    assert "PASS service:" in result.output
    assert calls["restart"] == 1
    assert (tmp_path / "data" / "leo.db").is_file()


def test_doctor_reports_stale_default_that_runtime_repair_would_hide(
    tmp_path: Any, monkeypatch: Any
) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    data = yaml.safe_load(config.read_text())
    data["models"]["default"] = "ghost-provider"
    config.write_text(yaml.safe_dump(data))
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=env_file,
        probe=lambda *a, **k: ProbeResult(True, "key accepted"),
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    models = next(item for item in results if item.name == "models")
    assert not models.ok and "ghost-provider" in models.detail


def test_doctor_json_keeps_the_health_snapshot_shape(tmp_path: Any, monkeypatch: Any) -> None:
    payload = {
        "status": "ok", "version": "0.1.0", "db": str(tmp_path / "db"),
        "providers": {}, "default_provider": "mock", "catalog": [],
    }

    class FakeApp:
        async def health(self) -> dict[str, Any]:
            return payload

    monkeypatch.setattr(cli_mod, "ready", lambda: FakeApp())
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == payload
    assert "PASS" not in result.output


def test_doctor_checks_never_report_key_values(tmp_path: Any, monkeypatch: Any) -> None:
    config, _ = _healthy_environment(tmp_path, monkeypatch)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=tmp_path / "missing-env",
        probe=lambda *a, **k: ProbeResult(True, "key accepted"),
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    rendered = json.dumps([item.as_dict() for item in results])
    assert "unit-doctor-key" not in rendered
    assert "unit-telegram-token" not in rendered


def test_doctor_env_file_option_reads_that_file(tmp_path: Any, monkeypatch: Any) -> None:
    """`--env-file` wins over the default path, so onboard can hand doctor
    the exact file it just wrote."""
    _clean_env(monkeypatch)
    config = _config(tmp_path)
    env_file = tmp_path / "custom-env"
    env_file.write_text(
        f"{KEY_NAME}=file-only-key\nTELEGRAM_BOT_TOKEN=unit-telegram-token\n",
        encoding="utf-8",
    )
    monkeypatch.delenv(KEY_NAME, raising=False)
    monkeypatch.setenv("LEO_ENV_FILE", str(tmp_path / "missing-default-env"))
    monkeypatch.setattr("leo.doctor._service_status", lambda: {"ok": True, "detail": "unit service active"})
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )
    asyncio.run(db.initialize(tmp_path / "data" / "leo.db"))
    cli_mod._state.clear()
    result = CliRunner().invoke(
        cli_mod.cli, ["doctor", "--config", str(config), "--env-file", str(env_file)]
    )
    assert result.exit_code == 0, result.output
    assert "PASS keys:" in result.output
    assert "8/8 checks passed" in result.output


def test_doctor_keys_pass_from_process_env_without_an_env_file(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A shell/CI export is authoritative; a missing default file must not
    turn a healthy setup into a keys FAIL."""
    _clean_env(monkeypatch)
    config = _config(tmp_path)
    monkeypatch.setenv(KEY_NAME, "unit-doctor-key")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "unit-telegram-token")
    monkeypatch.setenv("LEO_ENV_FILE", str(tmp_path / "missing-default-env"))
    monkeypatch.setattr("leo.doctor._service_status", lambda: {"ok": True, "detail": "unit service active"})
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )
    asyncio.run(db.initialize(tmp_path / "data" / "leo.db"))
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config)])
    assert result.exit_code == 0, result.output
    assert "PASS keys:" in result.output
    assert "8/8 checks passed" in result.output


def test_doctor_json_rejects_report_only_options(tmp_path: Any) -> None:
    cli_mod._state.clear()
    for extra in (["--config", str(tmp_path / "leo.yaml")], ["--env-file", str(tmp_path / "env")]):
        result = CliRunner().invoke(cli_mod.cli, ["doctor", "--json", *extra])
        assert result.exit_code == 2, result.output
        assert "does not accept" in result.stdout


# --------------------------------------------------------------------------- provider vs catalog


def test_catalog_404_is_not_reported_as_provider_unavailable(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """A metadata 404 must not fail the provider row nor suggest a model switch."""
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=env_file,
        probe=lambda *a, **k: ProbeResult(
            True, "catalog endpoint unavailable (HTTP 404)", ()
        ),
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    provider = next(item for item in results if item.name == "provider")
    assert provider.ok
    assert "catalog metadata unavailable" in provider.detail
    assert "not a model failure" in provider.detail
    # The working default is kept: no suggestion to switch model/provider.
    assert "switch" not in provider.detail.lower()
    assert "fallback" not in provider.detail.lower()
    assert "unavailable" in provider.detail and "HTTP 404" in provider.detail


def test_authentication_rejection_still_fails_the_provider_row(
    tmp_path: Any, monkeypatch: Any
) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=env_file,
        probe=lambda *a, **k: ProbeResult(False, "authentication rejected (HTTP 401)"),
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    provider = next(item for item in results if item.name == "provider")
    assert not provider.ok
    assert "authentication rejected" in provider.detail


def test_doctor_provider_probe_passes_configured_gateway_headers(
    tmp_path: Any, monkeypatch: Any
) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    data = yaml.safe_load(config.read_text())
    data["models"]["providers"]["or"]["extra_headers"] = {"User-Agent": "leo-agent-os/0.1.0"}
    data["models"]["providers"]["or"]["extra_header_env"] = {
        "x-opencode-session": "LEO_OPENCODE_SESSION"
    }
    config.write_text(yaml.safe_dump(data))
    monkeypatch.setenv("LEO_OPENCODE_SESSION", "unit-session-id")
    captured: list[dict[str, Any]] = []

    def fake_probe(*args: Any, **kwargs: Any) -> ProbeResult:
        captured.append({"args": args, "kwargs": kwargs})
        return ProbeResult(True, "key accepted")

    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=env_file,
        probe=fake_probe,
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    provider = next(item for item in results if item.name == "provider")
    assert provider.ok, provider.detail
    assert len(captured) == 1
    assert captured[0]["kwargs"]["extra_headers"] == {
        "User-Agent": "leo-agent-os/0.1.0",
        "x-opencode-session": "unit-session-id",
    }


def test_doctor_provider_probe_reports_missing_header_env_by_name(
    tmp_path: Any, monkeypatch: Any
) -> None:
    config, env_file = _healthy_environment(tmp_path, monkeypatch)
    data = yaml.safe_load(config.read_text())
    data["models"]["providers"]["or"]["extra_headers"] = {"User-Agent": "leo-agent-os/0.1.0"}
    data["models"]["providers"]["or"]["extra_header_env"] = {
        "x-opencode-session": "LEO_OPENCODE_SESSION"
    }
    config.write_text(yaml.safe_dump(data))
    monkeypatch.delenv("LEO_OPENCODE_SESSION", raising=False)
    called = {"count": 0}

    def fake_probe(*args: Any, **kwargs: Any) -> ProbeResult:
        called["count"] += 1
        return ProbeResult(True, "key accepted")

    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=env_file,
        probe=fake_probe,
        service=lambda: {"ok": True, "detail": "unit service active"},
    )
    provider = next(item for item in results if item.name == "provider")
    assert not provider.ok
    assert "LEO_OPENCODE_SESSION" in provider.detail
    assert called["count"] == 0


# --------------------------------------------------------------------------- channels


def _whatsapp_config(tmp_path: Any) -> Any:
    path = tmp_path / "leo.yaml"
    path.write_text(yaml.safe_dump({
        "paths": {"data": str(tmp_path / "data")},
        "models": {"default": "mock", "providers": {"mock": {"kind": "mock", "model": "mock-1"}}},
        "channels": {"policies": {"whatsapp": {"mode": "allowlist", "allow": ["12345"]}}},
    }))
    return path


def test_whatsapp_bridge_in_use_does_not_require_the_cloud_token(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """The linked bridge is the transport; the Cloud token is the other adapter."""
    monkeypatch.delenv("WHATSAPP_CLOUD_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
    config = _whatsapp_config(tmp_path)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=tmp_path / "missing-env",
        probe=lambda *a, **k: ProbeResult(True, "offline"),
        service=lambda: {"ok": True, "detail": "unit service active"},
        bridge=lambda: True,
    )
    channels = next(item for item in results if item.name == "channels")
    assert channels.ok
    assert "missing WHATSAPP_CLOUD_TOKEN" not in channels.detail


def test_whatsapp_cloud_token_is_still_required_without_a_bridge(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.delenv("WHATSAPP_CLOUD_TOKEN", raising=False)
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "123")
    config = _whatsapp_config(tmp_path)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=tmp_path / "missing-env",
        probe=lambda *a, **k: ProbeResult(True, "offline"),
        service=lambda: {"ok": True, "detail": "unit service active"},
        bridge=lambda: False,
    )
    channels = next(item for item in results if item.name == "channels")
    assert not channels.ok
    assert "missing WHATSAPP_CLOUD_TOKEN" in channels.detail


def test_whatsapp_undeterminable_adapter_is_reported_unknown_not_failed(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.delenv("WHATSAPP_CLOUD_TOKEN", raising=False)
    monkeypatch.delenv("WHATSAPP_PHONE_NUMBER_ID", raising=False)
    config = _whatsapp_config(tmp_path)
    results = run_diagnostics(
        cli_mod.Settings.load(str(config)),
        config_path=config, env_file=tmp_path / "missing-env",
        probe=lambda *a, **k: ProbeResult(True, "offline"),
        service=lambda: {"ok": True, "detail": "unit service active"},
        bridge=lambda: False,
    )
    channels = next(item for item in results if item.name == "channels")
    assert channels.ok
    assert channels.detail.startswith("WARN")
    assert "cannot tell which adapter" in channels.detail


# --------------------------------------------------------------------------- service scope


@pytest.mark.parametrize(
    ("restart_count", "restart_label"),
    [("3", "automatic restarts"), ("0", "automatic restarts"), ("1", "automatic restart")],
)
def test_doctor_service_row_finds_a_system_scope_unit(
    monkeypatch: Any, restart_count: str, restart_label: str
) -> None:
    """An active system unit must not be reported as "no service unit installed"."""
    from leo import service_control

    class FakeSystemd:
        def __call__(self, argv: list[str], **kwargs: Any) -> Any:
            if argv[:1] == ["systemctl"] and "show" in argv:
                return subprocess.CompletedProcess(
                    argv, 0,
                    "LoadState=loaded\nActiveState=active\nMainPID=4321\n"
                    "FragmentPath=/etc/systemd/system/leo-agent@user.service\n"
                    f"NRestarts={restart_count}\n",
                    "",
                )
            return subprocess.CompletedProcess(argv, 1, "", "unexpected")

    monkeypatch.setattr(service_control.subprocess, "run", FakeSystemd())
    monkeypatch.setattr(service_control.sys, "platform", "linux")
    monkeypatch.setenv("LEO_SERVICE_UNIT", "leo-agent@user.service")
    monkeypatch.delenv("LEO_SERVICE_SCOPE", raising=False)
    from leo.doctor import _service_status

    result = _service_status()
    assert result["ok"] is True
    assert result["scope"] == "system"
    assert result["restarts"] == restart_count
    assert "running" in result["detail"]
    assert f"{restart_count} {restart_label}" in result["detail"]
    assert "no service unit installed" not in result["detail"]


def test_doctor_service_passes_when_no_systemd_unit_is_installed(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """#583: an unknown systemd unit (scope=None) passes and --fix does not restart it."""
    from leo import service_control
    from leo.doctor import _service_status

    config, _ = _healthy_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(
        service_control,
        "status",
        lambda *a, **k: service_control.ServiceSnapshot(
            manager="systemd",
            name="leo.service",
            running=False,
            detail="inactive",
            extra={"scope": None, "restarts": "0"},
        ),
    )
    restarts = {"count": 0}
    monkeypatch.setattr(
        "leo.doctor._restart_service",
        lambda: (restarts.__setitem__("count", restarts["count"] + 1) or {"ok": True, "detail": "restarted"}),
    )
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )

    row = _service_status()
    assert row["ok"] is True
    assert row["active"] is False
    assert row["scope"] is None
    assert row["restarts"] is None
    assert "automatic restarts" not in row["detail"]
    assert "no unit named leo.service found" in row["detail"]

    cli_mod._state.clear()
    res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config), "--fix"])
    assert res.exit_code == 0, res.output
    assert "PASS service:" in res.output
    assert "no unit named leo.service found" in res.output
    assert restarts["count"] == 0


def test_doctor_service_passes_when_manager_is_none(tmp_path: Any, monkeypatch: Any) -> None:
    """#583: manager='none' (e.g. Windows without desktop service) passes without failing doctor."""
    from leo import service_control
    from leo.doctor import _service_status

    config, _ = _healthy_environment(tmp_path, monkeypatch)
    monkeypatch.setattr(
        service_control,
        "status",
        lambda *a, **k: service_control.ServiceSnapshot(
            manager="none",
            name="",
            running=False,
            detail="no service manager on win32",
        ),
    )
    restarts = {"count": 0}
    monkeypatch.setattr(
        "leo.doctor._restart_service",
        lambda: (restarts.__setitem__("count", restarts["count"] + 1) or {"ok": True, "detail": "restarted"}),
    )
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )

    row = _service_status()
    assert row["ok"] is True
    assert row["active"] is False
    assert row["manager"] == "none"
    assert "no service manager on win32" in row["detail"]

    cli_mod._state.clear()
    res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config), "--fix"])
    assert res.exit_code == 0, res.output
    assert "PASS service:" in res.output
    assert restarts["count"] == 0


def test_doctor_service_still_fails_and_restarts_known_stopped_unit(
    tmp_path: Any, monkeypatch: Any
) -> None:
    """#583: a known systemd unit that is stopped still fails and --fix restarts it."""
    from leo import service_control
    from leo.doctor import _service_status

    config, _ = _healthy_environment(tmp_path, monkeypatch)
    state = {"running": False, "restarts": 0}
    monkeypatch.setattr(
        service_control,
        "status",
        lambda *a, **k: service_control.ServiceSnapshot(
            manager="systemd",
            name="leo.service",
            running=state["running"],
            pid=4321 if state["running"] else None,
            detail="active" if state["running"] else "inactive",
            extra={"scope": "user"},
        ),
    )

    def _restart() -> dict[str, Any]:
        state["restarts"] += 1
        state["running"] = True
        return {"ok": True, "detail": "service restarted"}

    monkeypatch.setattr("leo.doctor._restart_service", _restart)
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "key accepted"),
    )

    stopped = _service_status()
    assert stopped["ok"] is False
    assert "not running (user scope)" in stopped["detail"]

    cli_mod._state.clear()
    res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(config), "--fix"])
    assert res.exit_code == 0, res.output
    assert state["restarts"] == 1
    assert "PASS service:" in res.output and "(fixed)" in res.output


def test_doctor_service_distinguishes_launchd_not_loaded_from_loaded_stopped(
    monkeypatch: Any,
) -> None:
    """launchd not-loaded passes (no service installed); loaded-not-running still fails."""
    from leo import service_control
    from leo.doctor import _service_status

    monkeypatch.setattr(
        service_control,
        "status",
        lambda *a, **k: service_control.ServiceSnapshot(
            manager="launchd", name="com.leo.agent", running=False, detail="not loaded",
        ),
    )
    not_loaded = _service_status()
    assert not_loaded["ok"] is True
    assert "not loaded" in not_loaded["detail"]

    monkeypatch.setattr(
        service_control,
        "status",
        lambda *a, **k: service_control.ServiceSnapshot(
            manager="launchd", name="com.leo.agent", running=False, detail="loaded, not running",
        ),
    )
    loaded_stopped = _service_status()
    assert loaded_stopped["ok"] is False
    assert "not running" in loaded_stopped["detail"]


def _vision_settings(vision: dict[str, Any], providers: dict[str, Any] | None = None) -> Settings:
    return Settings.model_validate({
        "models": {
            "default": "main",
            "providers": providers or {"main": {"kind": "mock", "model": "m1"}},
            "vision": vision,
        },
    })


def test_doctor_models_check_fails_for_ghost_vision_slot(tmp_path: Any) -> None:
    settings = _vision_settings({"enabled": True, "provider": "ghost-vision"})
    ok, detail = _models_check(settings, tmp_path / "leo.yaml").run()
    assert not ok
    assert "vision=ghost-vision (not configured)" in detail


def test_doctor_models_check_fails_for_disabled_or_model_less_vision_slot(
    tmp_path: Any,
) -> None:
    providers = {
        "main": {"kind": "mock", "model": "m1"},
        "eyes-off": {"kind": "mock", "model": "m2", "enabled": False},
        "eyes-blank": {"kind": "mock", "model": ""},
    }
    ok, detail = _models_check(
        _vision_settings({"enabled": True, "provider": "eyes-off"}, providers),
        tmp_path / "leo.yaml",
    ).run()
    assert not ok and "vision=eyes-off (disabled)" in detail
    ok, detail = _models_check(
        _vision_settings({"enabled": True, "provider": "eyes-blank"}, providers),
        tmp_path / "leo.yaml",
    ).run()
    assert not ok and "vision=eyes-blank (no model id)" in detail


def test_doctor_models_check_ignores_disabled_or_off_vision(tmp_path: Any) -> None:
    for vision in (
        {"enabled": False, "provider": "ghost-vision"},
        {"enabled": True, "mode": "off", "provider": "ghost-vision"},
    ):
        ok, detail = _models_check(
            _vision_settings(vision), tmp_path / "leo.yaml"
        ).run()
        assert ok, detail
        assert "ghost-vision" not in detail


def test_doctor_models_check_passes_for_valid_vision_slot(tmp_path: Any) -> None:
    providers = {
        "main": {"kind": "mock", "model": "m1"},
        "eyes": {"kind": "mock", "model": "m2"},
    }
    ok, detail = _models_check(
        _vision_settings({"enabled": True, "provider": "eyes"}, providers),
        tmp_path / "leo.yaml",
    ).run()
    assert ok
    assert detail == "default=main, vision=eyes"


# --------------------------------------------------------------------------- invalid & missing config via CLI


def test_doctor_invalid_yaml_reports_fail_row_skips_dependents_and_redacts_contents(
    tmp_path: Any, monkeypatch: Any
) -> None:
    _clean_env(monkeypatch)
    bad = tmp_path / "bad.yaml"
    bad.write_text("models: [unclosed sk-canary-yaml-secret\n  bad: : :\n", encoding="utf-8")
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(bad)])
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output
    assert f"FAIL config: invalid config at {bad.resolve()}: ValueError" in result.output
    assert "invalid YAML" in result.output
    for name in ("keys", "provider", "models", "database", "service", "channels", "voice"):
        assert f"SKIP {name}: skipped (config could not be loaded)" in result.output
    assert "0/8 checks passed (7 skipped)" in result.output
    assert "sk-canary-yaml-secret" not in result.output


def test_doctor_invalid_value_and_non_mapping_root_report_fail_without_leaking(
    tmp_path: Any, monkeypatch: Any
) -> None:
    _clean_env(monkeypatch)
    bad_port = tmp_path / "badtype.yaml"
    bad_port.write_text("server:\n  port: not-a-number\n", encoding="utf-8")
    cli_mod._state.clear()
    port_res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(bad_port)])
    assert port_res.exit_code == 1, port_res.output
    assert "Traceback" not in port_res.output
    assert f"FAIL config: invalid config at {bad_port.resolve()}: ValidationError" in port_res.output
    assert "int_parsing" in port_res.output
    assert "not-a-number" not in port_res.output
    assert "0/8 checks passed (7 skipped)" in port_res.output

    bad_secret = tmp_path / "badsecret.yaml"
    bad_secret.write_text(
        "models:\n  providers:\n    or:\n      model: m\n      api_key_env: sk-canary-val-secret\n",
        encoding="utf-8",
    )
    cli_mod._state.clear()
    secret_res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(bad_secret)])
    assert secret_res.exit_code == 1, secret_res.output
    assert "Traceback" not in secret_res.output
    assert "FAIL config:" in secret_res.output
    assert "ValidationError" in secret_res.output
    assert "sk-canary-val-secret" not in secret_res.output

    non_map = tmp_path / "list.yaml"
    non_map.write_text("- item-a\n- sk-canary-list-secret\n", encoding="utf-8")
    cli_mod._state.clear()
    list_res = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(non_map)])
    assert list_res.exit_code == 1, list_res.output
    assert "Traceback" not in list_res.output
    assert (
        f"FAIL config: invalid config at {non_map.resolve()}: "
        "ValueError (config root must be a mapping)"
    ) in list_res.output
    assert "0/8 checks passed (7 skipped)" in list_res.output
    assert "sk-canary-list-secret" not in list_res.output


def test_doctor_fix_with_invalid_config_does_not_create_default_dirs(
    tmp_path: Any, monkeypatch: Any
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.chdir(tmp_path)
    bad = tmp_path / "bad.yaml"
    bad.write_text("server:\n  port: invalid\n", encoding="utf-8")
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(bad), "--fix"])
    assert result.exit_code == 1, result.output
    assert "FAIL config:" in result.output
    assert not (tmp_path / ".leo").exists()


def test_doctor_missing_config_still_runs_remaining_checks(
    tmp_path: Any, monkeypatch: Any
) -> None:
    _clean_env(monkeypatch)
    missing = tmp_path / "missing.yaml"
    monkeypatch.setenv("LEO_ENV_FILE", str(tmp_path / "missing-env"))
    monkeypatch.setattr("leo.doctor._service_status", lambda: {"ok": False, "detail": "stopped"})
    monkeypatch.setattr(
        "leo.doctor.probe_provider",
        lambda *a, **k: ProbeResult(True, "offline"),
    )
    cli_mod._state.clear()
    result = CliRunner().invoke(cli_mod.cli, ["doctor", "--config", str(missing)])
    assert result.exit_code == 1, result.output
    assert f"FAIL config: config file not found: {missing.resolve()}" in result.output
    assert "SKIP " not in result.output
    assert re.search(r"^\d+/8 checks passed$", result.output.strip().splitlines()[-1])


def test_doctor_security_handles_invalid_config_without_traceback(
    tmp_path: Any, monkeypatch: Any
) -> None:
    _clean_env(monkeypatch)
    monkeypatch.setenv("LEO_ENV_FILE", str(tmp_path / "missing-env"))
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("models: [unclosed sk-canary-sec-secret\n  bad: : :\n", encoding="utf-8")
    bad_val = tmp_path / "badtype.yaml"
    bad_val.write_text("server:\n  host: 0.0.0.0\n  port: not-a-number\n", encoding="utf-8")

    for path, expected in ((bad_yaml, "invalid YAML"), (bad_val, "ValidationError")):
        cli_mod._state.clear()
        res = CliRunner().invoke(cli_mod.cli, ["doctor", "--security", "--config", str(path)])
        assert res.exit_code == 1, res.output
        assert "Traceback" not in res.output
        assert "PASS " not in res.output
        assert f"ERROR config: invalid config at {path.resolve()}:" in res.output
        assert expected in res.output
        assert "sk-canary-sec-secret" not in res.output
        assert "not-a-number" not in res.output

    cli_mod._state.clear()
    json_res = CliRunner().invoke(
        cli_mod.cli, ["doctor", "--security", "--json", "--config", str(bad_yaml)]
    )
    assert json_res.exit_code == 1, json_res.output
    assert "Traceback" not in json_res.output
    payload = json.loads(json_res.stdout)
    assert payload["ok"] is False
    assert "invalid config at" in payload["error"]
    assert "sk-canary-sec-secret" not in json_res.output
