"""The protected secret channel and the sudo runner that consumes it."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from leo.security.elevation import (
    ElevationAuthError,
    run_elevated,
    sudo_available,
)
from leo.security.protected_input import (
    ProtectedInputCancelled,
    ProtectedInputUnavailable,
    SecretValue,
    request_secret,
    reset_protected_requester,
    set_protected_requester,
)


def _fake_sudo(tmp_path: Path, *, password: str = "correct-horse") -> Path:
    """A sudo stand-in: -k succeeds, -S reads one line and authenticates."""
    binary = tmp_path / "sudo"
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$#" -eq 1 ] && [ "$1" = "-k" ]; then exit 0; fi\n'
        'if [ "$1" != "-k" ] || [ "$2" != "-S" ]; then echo "unexpected: $@" >&2; exit 9; fi\n'
        "IFS= read -r pw || exit 1\n"
        f'if [ "$pw" != "{password}" ]; then echo "Sorry, try again." >&2; exit 1; fi\n'
        "shift 5\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return binary


@pytest.fixture
def fake_sudo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binary = _fake_sudo(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")
    return binary


def test_secret_value_has_no_renderable_form() -> None:
    secret = SecretValue("hunter2")
    assert repr(secret) == "[REDACTED]"
    assert str(secret) == "[REDACTED]"
    assert f"{secret}" == "[REDACTED]"
    assert "{}".format(secret) == "[REDACTED]"
    assert "%s" % secret == "[REDACTED]"
    assert bool(secret)
    assert len(secret) == 7
    assert bytes(secret.view()) == b"hunter2"
    secret.destroy()
    assert not bool(secret)
    assert bytes(secret.view()) == b""
    secret.destroy()  # idempotent


def test_secret_value_cannot_be_pickled_or_copied() -> None:
    import copy
    import pickle

    secret = SecretValue("hunter2")
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        copy.copy(secret)
    with pytest.raises(TypeError):
        copy.deepcopy(secret)


async def test_request_secret_fails_closed_without_a_channel() -> None:
    with pytest.raises(ProtectedInputUnavailable):
        await request_secret(prompt="password?")


async def test_request_secret_uses_the_installed_requester() -> None:
    seen: dict = {}

    async def requester(*, prompt: str, purpose: str) -> SecretValue:
        seen.update(prompt=prompt, purpose=purpose)
        return SecretValue("s3cret")

    token = set_protected_requester(requester)
    try:
        secret = await request_secret(prompt="sudo password", purpose="sudo")
    finally:
        reset_protected_requester(token)
    assert bytes(secret.view()) == b"s3cret"
    assert seen == {"prompt": "sudo password", "purpose": "sudo"}
    secret.destroy()


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_elevated_command_runs_and_password_is_not_kept(fake_sudo: Path) -> None:
    assert sudo_available()
    secret = SecretValue("correct-horse")
    result = await asyncio.to_thread(
        run_elevated,
        "printf 'ran as admin'",
        secret,
        cwd=str(fake_sudo.parent),
        timeout=30,
    )
    # The runner wipes the value as soon as it has written it.
    assert len(secret) == 0
    assert bool(secret) is False
    secret.destroy()
    assert result.exit_code == 0
    assert "ran as admin" in result.stdout
    assert "correct-horse" not in (result.stdout + result.stderr)
    assert "correct-horse" not in repr(result)
    assert result.as_dict()["elevated"] is True


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_a_wrong_password_runs_nothing(fake_sudo: Path, tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    secret = SecretValue("wrong")
    try:
        with pytest.raises(ElevationAuthError):
            await asyncio.to_thread(
                run_elevated,
                f"touch {marker}",
                secret,
                cwd=str(tmp_path),
                timeout=30,
            )
    finally:
        secret.destroy()
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_the_elevated_command_cannot_read_the_password(fake_sudo: Path) -> None:
    secret = SecretValue("correct-horse")
    result = await asyncio.to_thread(
        run_elevated, "cat", secret, cwd=str(fake_sudo.parent), timeout=30
    )
    secret.destroy()
    assert result.exit_code == 0
    assert result.stdout == ""


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_elevated_timeout_kills_the_command(fake_sudo: Path) -> None:
    import time

    secret = SecretValue("correct-horse")
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            await asyncio.to_thread(
                run_elevated,
                "sleep 30",
                secret,
                cwd=str(fake_sudo.parent),
                timeout=1,
            )
    finally:
        secret.destroy()
    assert time.monotonic() - started < 20


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
async def test_output_is_capped_while_streaming(fake_sudo: Path) -> None:
    from leo.security.elevation import MAX_OUTPUT_BYTES

    secret = SecretValue("correct-horse")
    result = await asyncio.to_thread(
        run_elevated, "seq 1 200000", secret, cwd=str(fake_sudo.parent), timeout=60
    )
    assert result.exit_code == 0
    assert result.truncated is True
    assert len(result.stdout) <= MAX_OUTPUT_BYTES


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
def test_echo_failure_refuses_the_elevation(
    fake_sudo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from leo.security import elevation

    class FakeTermios:
        error = OSError
        ECHO = 8
        ECHONL = 64
        TCSANOW = 0
        VEOF = 5

        @staticmethod
        def tcgetattr(fd: int) -> list:
            return [0, 0, 0, 0, 0, 0, [b"\x04"] * 32]

        @staticmethod
        def tcsetattr(fd: int, when: int, attrs: list) -> None:
            raise OSError("cannot set terminal attributes")

    monkeypatch.setattr(elevation, "termios", FakeTermios)
    with pytest.raises(elevation.ElevationUnavailable):
        run_elevated(
            "true",
            SecretValue("correct-horse"),
            cwd=str(fake_sudo.parent),
            timeout=10,
        )


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
def test_the_watchdog_is_killed_outright_after_a_normal_finish() -> None:
    """It traps TERM, so the normal stop must be KILL (pid reuse would linger)."""
    from leo.security.elevation import _elevated_script

    script = _elevated_script(3600)
    assert 'kill -KILL "$leo_watchdog"' in script
    assert 'kill "$leo_watchdog"' not in script


@pytest.mark.skipif(os.name != "posix", reason="sudo elevation is POSIX only")
def test_the_elevated_script_runs_one_command_and_exits() -> None:
    import subprocess

    from leo.security.elevation import _elevated_script

    script = _elevated_script(30)
    proc = subprocess.run(
        ["/bin/sh", "-c", script, "run_as_admin", "printf 'script ok'"],
        capture_output=True,
        timeout=20,
        start_new_session=True,  # never let a misfire signal the test's group
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == b"script ok"
