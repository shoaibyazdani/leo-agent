"""Static validation of the installers and README Quick Install section."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("source", ["git", "archive", "archive-symlink", "fresh", "failed-reset"])
def test_shell_installer_preserves_config_on_update(tmp_path: Path, source: str) -> None:
    sh = shutil.which("sh")
    if os.name == "nt" or not sh:
        pytest.skip("POSIX shell installer")
    install = tmp_path / "existing install"
    shipped = tmp_path / "shipped"
    shipped.mkdir()
    (shipped / "pyproject.toml").write_text('name = "leo-agent-os"\n', encoding="utf-8")
    (shipped / "leo.yaml").write_bytes(b"model: default\n")
    (shipped / "version.txt").write_bytes(b"updated\n")
    archive = tmp_path / "source.tar.gz"
    with tarfile.open(archive, "w:gz") as package:
        package.add(shipped, arcname="leo-main")
    custom = b"# operator settings\r\nmodel: custom\r\n"
    if source != "fresh":
        install.mkdir()
        shutil.copyfile(shipped / "pyproject.toml", install / "pyproject.toml")
        config = install / "leo.yaml"
        if source == "archive-symlink":
            config.symlink_to("../operator.yaml")
            config = tmp_path / "operator.yaml"
        config.write_bytes(custom)
        config.chmod(0o600)
        if source in {"git", "failed-reset"}:
            (install / ".git").mkdir()

    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in {
        "git": (
            'case "$3" in\n'
            '    fetch) exit 0 ;;\n'
            '    reset) cp "$TEST_SOURCE/leo.yaml" "$TEST_SOURCE/version.txt" "$2/"; '
            '[ "$TEST_SOURCE_KIND" != failed-reset ] ;;\n'
            '    *) exit 1 ;;\n'
            'esac\n'
        ),
        "curl": 'for out do :; done\ncp "$TEST_ARCHIVE" "$out"\n',
        "sleep": 'exit 0\n',
        "uv": (
            'if [ "$1" = venv ]; then\n'
            '    mkdir -p .venv/bin\n'
            '    printf "#!/bin/sh\\nexit 0\\n" > .venv/bin/python\n'
            '    chmod +x .venv/bin/python\n'
            'fi\n'
        ),
    }.items():
        stub = tools / name
        stub.write_text("#!/bin/sh\nset -eu\n" + body, encoding="utf-8")
        stub.chmod(0o700)
    installer = tmp_path / "install.sh"
    installer.write_text(SHELL_INSTALLER, encoding="utf-8")
    result = subprocess.run(
        [sh, str(installer)],
        env={
            "HOME": str(tmp_path),
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "LEO_INSTALL_DIR": str(install),
            "LEO_SKIP_ONBOARD": "1",
            "TEST_SOURCE": str(shipped),
            "TEST_SOURCE_KIND": source,
            "TEST_ARCHIVE": str(archive),
        },
        capture_output=True, text=True, timeout=15,
    )
    if source == "failed-reset":
        assert result.returncode != 0
        assert "could not reset" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert "onboarding skipped" in result.stdout
    assert (install / "version.txt").read_bytes() == b"updated\n"
    expected = b"model: default\n" if source == "fresh" else custom
    assert (install / "leo.yaml").read_bytes() == expected
    if source != "fresh":
        assert (install / "leo.yaml").stat().st_mode & 0o777 == 0o600
    if source == "archive-symlink":
        assert (install / "leo.yaml").readlink() == Path("../operator.yaml")
        assert (tmp_path / "operator.yaml").read_bytes() == custom
    assert not list(install.glob(".leo-config.*"))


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


@pytest.mark.parametrize("kind", ["git", "failed-reset", "archive", "failed-archive", "fresh"])
def test_powershell_installer_preserves_config_on_update(tmp_path: Path, kind: str) -> None:
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if os.name != "nt" and not pwsh:
        pytest.skip("PowerShell not available")
    if not pwsh:
        pytest.skip("PowerShell not available")

    install = tmp_path / "existing install"
    install.mkdir()
    shipped = tmp_path / "shipped"
    shipped.mkdir()
    (shipped / "pyproject.toml").write_bytes(b'name = "leo-agent-os"\n')
    (shipped / "leo.yaml").write_bytes(b"model: default\n")
    (shipped / "version.txt").write_bytes(b"updated\n")

    custom = b"# operator settings\r\nmodel: custom\r\n"
    if kind != "fresh":
        (install / "leo.yaml").write_bytes(custom)
    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    script_path = ROOT / "install.ps1"

    harness = tmp_path / "harness.ps1"
    harness.write_text(
        f"""
$ErrorActionPreference = 'Stop'
$env:TEMP = '{temp_root}'
$InstallDir = '{install}'
$ast = [System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$null, [ref]$null)
$funcs = $ast.FindAll({{ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -in @('Invoke-PreservingConfig', 'Update-LeoCheckout') }}, $false)
foreach ($f in $funcs) {{ Invoke-Expression $f.Extent.Text }}
$kind = '{kind}'
$shipped = '{shipped}'
function Install-RepoFromArchive {{
    Copy-Item (Join-Path $shipped '*') $InstallDir -Force
    if ($kind -eq 'failed-archive') {{ throw 'archive failed' }}
    return $InstallDir
}}
$failed = $false
try {{
    if ($kind -in @('archive', 'failed-archive', 'fresh')) {{
        Update-LeoCheckout $InstallDir
    }} else {{
        Invoke-PreservingConfig $InstallDir {{
            Copy-Item (Join-Path $shipped '*') $InstallDir -Force
            if ($kind -eq 'failed-reset') {{ throw 'reset failed' }}
        }}
    }}
}} catch {{
    $failed = $true
}}
if ($kind -in @('failed-reset', 'failed-archive') -and -not $failed) {{ throw 'expected failure' }}
if ($kind -notin @('failed-reset', 'failed-archive') -and $failed) {{ throw 'unexpected failure' }}
""",
        encoding="utf-8",
    )
    run = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        capture_output=True, text=True,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    expected = (shipped / "leo.yaml").read_bytes() if kind == "fresh" else custom
    assert (install / "leo.yaml").read_bytes() == expected
    if kind in {"archive", "git", "fresh"}:
        assert (install / "version.txt").read_bytes() == b"updated\n"
    assert list(temp_root.glob("leo-config-*")) == []
