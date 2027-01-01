"""Static validation of the installers and README Quick Install section."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL_INSTALLER = (ROOT / "install.sh").read_text(encoding="utf-8")
PS_INSTALLER = (ROOT / "install.ps1").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
LEGACY = re.compile(r"openclaw|hermes", re.IGNORECASE)


def _code(text: str) -> str:
    """Drop comment-only lines so a quoted error is not mistaken for code."""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def test_launcher_exports_the_env_file_it_sources(tmp_path: Path) -> None:
    """A sourced file sets shell variables; the Python child needs them exported."""
    if not shutil.which("sh"):
        return
    env_file = tmp_path / "env"
    env_file.write_text("LEO_UNIT_EXPORTED=visible\n", encoding="utf-8")
    # The same fragment the installer writes into the launcher.
    script = (
        f'env_file="{env_file}"\n'
        'if [ -f "$env_file" ]; then\n'
        "    set -a\n"
        '    . "$env_file"\n'
        "    set +a\n"
        "fi\n"
        'exec "$@"\n'
    )
    result = subprocess.run(
        ["sh", "-c", script, "sh", "sh", "-c", 'echo "${LEO_UNIT_EXPORTED:-<unset>}"'],
        capture_output=True, text=True, env={},
    )
    assert result.stdout.strip() == "visible"


def test_shell_installer_parses_and_installs_then_onboards() -> None:
    if shutil.which("sh"):
        check = subprocess.run(
            ["sh", "-n", str(ROOT / "install.sh")], capture_output=True, text=True
        )
        assert check.returncode == 0, check.stderr
    for marker in (
        'uname -s', '--python 3.12', 'pip install --python',
        '.venv/bin/python -m pip install', 'cli init', 'onboard "$@"',
        'cd "\\$repo"', 'LEO_SKIP_ONBOARD', 'uv_base_url', 'sha256sum',
        'archive/refs/heads/main.tar.gz', 'LEO_ARCHIVE_URL',
        'http.lowSpeedLimit=1000', 'sleep 180', '--max-time 300',
        'refresh_checkout', 'reset --hard origin/main',
    ):
        assert marker in SHELL_INSTALLER, marker
    assert not re.search(r"(?:curl|wget)[^\n]*\|\s*(?:sh|bash)", _code(SHELL_INSTALLER))
    assert "iex" not in SHELL_INSTALLER.lower()


def test_shell_installer_selects_onboarding_input(tmp_path: Path) -> None:
    """Run the actual onboarding branch with both terminal probes simulated."""
    sh = shutil.which("sh")
    if not sh:
        return
    start = SHELL_INSTALLER.index("# The one-line pipe install")
    onboarding = SHELL_INSTALLER[start:].replace(
        "[ -t 0 ]", '[ "$LEO_TEST_DIRECT_TTY" = 1 ]'
    ).replace("/dev/tty", '"$LEO_TEST_TTY"')
    launcher = tmp_path / "launcher.sh"
    launcher.write_text(
        '#!/bin/sh\n'
        'printf "arg=<%s>\\n" "$@"\n'
        'IFS= read -r answer\n'
        'printf "input=<%s>\\n" "$answer"\n',
        encoding="utf-8",
        newline="\n",
    )
    launcher.chmod(0o700)
    terminal = tmp_path / "tty"
    terminal.write_text("controlling terminal\n", encoding="utf-8", newline="\n")
    for direct, controlling, skip, expected in (
        ("1", False, "0", "inherited stdin"),
        ("0", True, "0", "controlling terminal"),
        ("0", False, "0", None),
        ("1", False, "1", None),
        ("0", True, "1", None),
    ):
        result = subprocess.run(
            [sh, "-c", 'launcher="$1"; shift\n' + onboarding,
             "sh", launcher.as_posix(), "--example", "two words"],
            env={
                "LEO_TEST_DIRECT_TTY": direct,
                "LEO_TEST_TTY": (terminal if controlling else tmp_path / "missing").as_posix(),
                "LEO_SKIP_ONBOARD": skip,
            },
            input=b"inherited stdin\n", capture_output=True, timeout=10,
        )
        output = result.stdout.decode("utf-8")
        assert result.returncode == 0, result.stderr
        if expected is not None:
            assert "starting onboarding" in output
            assert "arg=<onboard>" in output
            assert "arg=<--example>" in output
            assert "arg=<two words>" in output
            assert f"input=<{expected}>" in output
        else:
            assert "onboarding skipped" in output
            assert "arg=<" not in output
            assert ("no terminal available" in output) == (skip == "0")


def test_powershell_installer_installs_and_onboards_without_remote_code() -> None:
    for marker in (
        'Windows_NT', 'pyproject.toml', '-m venv', '-m pip install -e .',
        'cli onboard', 'apply_env_file', 'SetEnvironmentVariable', 'SkipOnboard',
        'uv.exe', 'venv --python 3.12', 'pip install --python', 'Get-FileHash',
        'Expand-Archive', 'astral-sh/uv', 'archive/refs/heads/main.zip',
        'Ensure-Uv', 'Install-RepoFromArchive', 'http.lowSpeedLimit=1000',
        'Wait-Process -Timeout 180', 'Update-LeoCheckout', 'reset --hard origin/main',
    ):
        assert marker in PS_INSTALLER, marker
    code = _code(PS_INSTALLER)
    assert "Invoke-Expression" not in code
    assert "iex" not in code.lower()
    assert "System.Net.WebClient" in PS_INSTALLER
    # `irm <url> | iex` has no script file, so $PSScriptRoot is empty. Guard it
    # instead of handing the empty path to Join-Path (#165).
    assert "$scriptRoot = if ($PSScriptRoot)" in PS_INSTALLER
    assert "Test-LeoCheckout $PSScriptRoot" not in code
    assert "if (-not $Directory) { return $false }" in PS_INSTALLER
    assert PS_INSTALLER.count("@'") == 1 and PS_INSTALLER.count("\n'@") == 1  # balanced here-string
    assert not LEGACY.search(PS_INSTALLER)


def test_powershell_installer_parses_when_pwsh_is_available() -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        return
    command = (
        "$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile("
        f"'{ROOT / 'install.ps1'}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors.Count) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    check = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True,
    )
    assert check.returncode == 0, check.stderr


def test_installers_bootstrap_a_pinned_uv_binary() -> None:
    assert "0.12.2" in SHELL_INSTALLER and "0.12.2" in PS_INSTALLER
    for digest in (
        "d66e96b5f1ca3b99806eee283a8125d33a0bd669e6e6d9bc4ab7ffda63c41bf4",
        "01442d8ce5c7124151a73e697c836d252c6da853c18c73206d3cc4c2378a91d2",
        "a6e6506a9109801222d65d17461abf4ed13bdecc5d2b13af0495418a82972c6b",
    ):
        assert digest in SHELL_INSTALLER or digest in PS_INSTALLER, digest
    assert "sha256" in SHELL_INSTALLER.lower()
    assert "Get-FileHash" in PS_INSTALLER
    # The pin is the invariant; uv's verb changed to `venv --clear --python`.
    assert "venv --clear --python 3.12" in SHELL_INSTALLER
    assert "venv --python 3.12" in PS_INSTALLER


def test_readme_documents_both_one_command_installers() -> None:
    section = README.split("## Quick Install", 1)[1].split("## ", 1)[0]
    assert "install.sh | sh" in section
    assert "install.ps1 | iex" in section
    assert "leo onboard" in section
    assert "leo.yaml" in section and "0600" in section
    assert "uv" in section and "SHA-256" in section
    assert not LEGACY.search(section)
