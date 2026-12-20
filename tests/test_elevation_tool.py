"""The run_as_admin tool: approval-shaped, protected prompt, never the password."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from leo.config import Settings
from leo.security.protected_input import (
    SecretValue,
    reset_protected_requester,
    set_protected_requester,
)
from leo.tools import elevation_tools
from leo.tools.elevation_tools import SPEC, run_as_admin


def _fake_sudo(tmp_path: Path) -> Path:
    binary = tmp_path / "sudo"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$#" -eq 1 ] && [ "$1" = "-k" ]; then exit 0; fi\n'
        'if [ "$1" != "-k" ] || [ "$2" != "-S" ]; then echo "unexpected: $@" >&2; exit 9; fi\n'
        "IFS= read -r pw || exit 1\n"
        'if [ "$pw" != "correct-horse" ]; then echo "Sorry, try again." >&2; exit 1; fi\n'
        "shift 5\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return binary


@pytest.fixture
def elevation_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    _fake_sudo(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    settings = Settings()
    return {
        "settings": settings,
        "agent_depth": 0,
        "turn_context": {"surface": "tui"},
        "allowed_roots": [str(tmp_path)],
    }


def _install(password: str = "correct-horse"):
    secret = SecretValue(password)

    async def requester(*, prompt: str, purpose: str) -> SecretValue:
        assert "sudo" in prompt
        assert purpose == "sudo"
        return secret

    return secret, set_protected_requester(requester)


@pytest.fixture(autouse=True)
def clean_requester():
    token = set_protected_requester(None)
    yield
    reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
def test_spec_is_a_gated_privilege_tool() -> None:
    assert SPEC.name == "run_as_admin"
    assert SPEC.risk.value == "high"
    assert SPEC.consume_approval is True
    assert SPEC.secret_scan is True
    assert SPEC.requires_operator_prompt is True
    assert "terminal:execute" in SPEC.permissions
    assert SPEC.timeout_seconds > 300


def test_operator_prompt_gate_needs_a_requester_and_no_delegation() -> None:
    from leo.contracts import ToolCall
    from leo.tools.executor import _operator_prompt_available

    call = ToolCall(name="run_as_admin")
    assert _operator_prompt_available(call) is False

    async def requester(*, prompt: str, purpose: str) -> SecretValue:
        return SecretValue("x")

    token = set_protected_requester(requester)
    try:
        assert _operator_prompt_available(call) is True
        call.agent_depth = 1
        assert _operator_prompt_available(call) is False
    finally:
        reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_refuses_without_a_protected_channel(elevation_ctx: dict) -> None:
    from leo.security.elevation import ElevationUnavailable

    with pytest.raises(ElevationUnavailable):
        await run_as_admin({"command": "true"}, elevation_ctx)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_refuses_on_a_chat_channel(elevation_ctx: dict) -> None:
    from leo.security.elevation import ElevationUnavailable

    elevation_ctx["turn_context"] = {"surface": "whatsapp"}
    _, token = _install()
    try:
        with pytest.raises(ElevationUnavailable):
            await run_as_admin({"command": "true"}, elevation_ctx)
    finally:
        reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_refuses_inside_delegated_work(elevation_ctx: dict) -> None:
    from leo.security.elevation import ElevationUnavailable

    elevation_ctx["agent_depth"] = 2
    _, token = _install()
    try:
        with pytest.raises(ElevationUnavailable):
            await run_as_admin({"command": "true"}, elevation_ctx)
    finally:
        reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_runs_one_command_and_destroys_the_password(
    elevation_ctx: dict,
) -> None:
    secret, token = _install()
    try:
        result = await run_as_admin(
            {"command": "printf 'admin output'"}, elevation_ctx
        )
    finally:
        reset_protected_requester(token)
    assert result["elevated"] is True
    assert result["exit_code"] == 0
    assert "admin output" in result["stdout"]
    assert "correct-horse" not in repr(result)
    # The handler overwrote the value it was given.
    assert len(secret) == 0


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_wrong_password_is_a_permission_error(elevation_ctx: dict) -> None:
    _, token = _install("wrong")
    try:
        with pytest.raises(PermissionError):
            await run_as_admin({"command": "true"}, elevation_ctx)
    finally:
        reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_cancelled_prompt_is_a_permission_error(elevation_ctx: dict) -> None:
    from leo.security.protected_input import ProtectedInputCancelled

    async def requester(*, prompt: str, purpose: str) -> SecretValue:
        raise ProtectedInputCancelled("declined")

    token = set_protected_requester(requester)
    try:
        with pytest.raises(PermissionError):
            await run_as_admin({"command": "true"}, elevation_ctx)
    finally:
        reset_protected_requester(token)


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_hardline_command_is_refused_before_the_prompt(
    elevation_ctx: dict,
) -> None:
    asked = False

    async def requester(*, prompt: str, purpose: str) -> SecretValue:
        nonlocal asked
        asked = True
        return SecretValue("correct-horse")

    token = set_protected_requester(requester)
    try:
        with pytest.raises(PermissionError):
            await run_as_admin({"command": "rm -rf /"}, elevation_ctx)
    finally:
        reset_protected_requester(token)
    assert asked is False


def test_register_adds_the_tool() -> None:
    class Registry:
        def __init__(self) -> None:
            self.names: list[str] = []

        def register(self, spec, handler) -> None:  # noqa: ANN001
            self.names.append(spec.name)

    registry = Registry()
    assert elevation_tools.register(registry) == ["run_as_admin"]
    assert registry.names == ["run_as_admin"]
