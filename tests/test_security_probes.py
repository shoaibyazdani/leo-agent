"""Security probes: each one must fail closed and say what to do.

Probes read the live state — settings, environment, database, file modes — and
report ``pass``/``warn``/``fail``/``error``. An unanswerable probe is ``error``,
never a pass: the whole point is that silence must not look like safety. The
fixture database is real, so the approvals probe asserts against actual rows.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from leo import db
from leo.config import Settings
from leo.security.probes import ProbeResult, run_security_probes, worst_status


def _real_settings(**overrides):
    settings = Settings()
    server = settings.server.model_copy(update=overrides.get("server", {}))
    security = settings.security.model_copy(update=overrides.get("security", {}))
    automation = settings.automation.model_copy(update=overrides.get("automation", {}))
    object.__setattr__(settings, "server", server)
    object.__setattr__(settings, "security", security)
    object.__setattr__(settings, "automation", automation)
    return settings


def _run(settings, tmp_path, env=None):
    return run_security_probes(settings, tmp_path / "leo.db", env=env)


def _by_name(results, name):
    return {r.name: r for r in results}[name]


# -- api exposure ------------------------------------------------------------

def test_loopback_bind_passes(tmp_path) -> None:
    settings = _real_settings(server={"host": "127.0.0.1"})
    result = _by_name(_run(settings, tmp_path, env={}), "api_exposure")
    assert result.status == "pass"


def test_non_loopback_without_token_fails(tmp_path) -> None:
    settings = _real_settings(server={"host": "0.0.0.0"})
    result = _by_name(_run(settings, tmp_path, env={}), "api_exposure")
    assert result.status == "fail"
    assert "LEO_API_TOKEN" in result.detail


def test_non_loopback_with_token_warns_about_transport(tmp_path) -> None:
    settings = _real_settings(server={"host": "0.0.0.0"})
    result = _by_name(
        _run(settings, tmp_path, env={"LEO_API_TOKEN": "x" * 32}), "api_exposure"
    )
    assert result.status == "warn"


# -- token strength ----------------------------------------------------------

def test_placeholder_token_fails(tmp_path) -> None:
    settings = _real_settings(server={"host": "0.0.0.0"})
    result = _by_name(
        _run(settings, tmp_path, env={"LEO_API_TOKEN": "changeme"}), "api_token_strength"
    )
    assert result.status == "fail"


def test_short_token_warns(tmp_path) -> None:
    settings = _real_settings(server={"host": "0.0.0.0"})
    result = _by_name(
        _run(settings, tmp_path, env={"LEO_API_TOKEN": "abc123"}), "api_token_strength"
    )
    assert result.status == "warn"


def test_strong_token_passes(tmp_path) -> None:
    settings = _real_settings(server={"host": "0.0.0.0"})
    result = _by_name(
        _run(settings, tmp_path, env={"LEO_API_TOKEN": os.urandom(24).hex()}),
        "api_token_strength",
    )
    assert result.status == "pass"


# -- pending approvals -------------------------------------------------------

@pytest.fixture()
async def db_env(tmp_path):
    db.set_db_path(tmp_path / "leo.db")
    await db.initialize()
    yield tmp_path / "leo.db"


async def test_no_approvals_passes(db_env) -> None:
    settings = _real_settings()
    result = _by_name(_run(settings, db_env.parent), "pending_approvals")
    assert result.status == "pass"


async def test_pending_approval_warns_with_count(db_env) -> None:
    await db.execute(
        "INSERT INTO approvals(id,created_at,status,action,risk) "
        "VALUES('apr_test1','2026-12-05T00:00:00+00:00','pending','shell','HIGH')"
    )
    settings = _real_settings()
    result = _by_name(_run(settings, db_env.parent), "pending_approvals")
    assert result.status == "warn"
    assert "pending=1" in result.detail


async def test_unreadable_database_is_error_not_pass(tmp_path) -> None:
    settings = _real_settings()
    result = _by_name(_run(settings, tmp_path), "pending_approvals")
    assert result.status == "error"


# -- allowed roots -----------------------------------------------------------

def test_default_root_slash_warns(tmp_path) -> None:
    # The shipped default is [Path("/")]: everything is allowed. That is a
    # finding, not a pass.
    settings = _real_settings(security={"allowed_roots": [Path("/")]})
    result = _by_name(_run(settings, tmp_path), "allowed_roots")
    assert result.status == "warn"


def test_home_scoped_roots_pass(tmp_path) -> None:
    settings = _real_settings(security={"allowed_roots": [Path.home() / "work"]})
    result = _by_name(_run(settings, tmp_path), "allowed_roots")
    assert result.status == "pass"


# -- schedule scripts --------------------------------------------------------

def test_scripts_disabled_passes(tmp_path) -> None:
    settings = _real_settings(automation={"allow_scripts": False})
    result = _by_name(_run(settings, tmp_path), "schedule_scripts")
    assert result.status == "pass"


def test_world_writable_script_fails(tmp_path) -> None:
    root = tmp_path / "scripts"
    root.mkdir()
    script = root / "nightly.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(script.stat().st_mode | stat.S_IWOTH)
    settings = _real_settings(
        automation={"allow_scripts": True, "scripts_root": root}
    )
    result = _by_name(_run(settings, tmp_path), "schedule_scripts")
    assert result.status == "fail"
    assert "world-writable" in result.detail


def test_owner_only_script_passes(tmp_path) -> None:
    root = tmp_path / "scripts"
    root.mkdir()
    script = root / "nightly.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(script.stat().st_mode & ~stat.S_IWGRP & ~stat.S_IWOTH)
    settings = _real_settings(
        automation={"allow_scripts": True, "scripts_root": root}
    )
    result = _by_name(_run(settings, tmp_path), "schedule_scripts")
    assert result.status == "pass"


def test_missing_scripts_root_is_error(tmp_path) -> None:
    settings = _real_settings(
        automation={"allow_scripts": True, "scripts_root": tmp_path / "nope"}
    )
    result = _by_name(_run(settings, tmp_path), "schedule_scripts")
    assert result.status == "error"


# -- aggregate ---------------------------------------------------------------

def test_worst_status_orders_fail_over_error_over_warn(tmp_path) -> None:
    assert worst_status([
        ProbeResult("a", "pass", ""), ProbeResult("b", "warn", ""),
    ]) == "warn"
    assert worst_status([
        ProbeResult("a", "error", ""), ProbeResult("b", "warn", ""),
    ]) == "error"
    assert worst_status([
        ProbeResult("a", "fail", ""), ProbeResult("b", "error", ""),
    ]) == "fail"


def test_probes_run_in_a_stable_order(tmp_path) -> None:
    settings = _real_settings()
    names = [r.name for r in _run(settings, tmp_path, env={})]
    assert names == [
        "api_exposure", "api_token_strength", "pending_approvals",
        "allowed_roots", "schedule_scripts",
    ]
