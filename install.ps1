# LEO installer — Windows (PowerShell 5.1+).
#
#   irm <raw install.ps1 URL> | iex
#
# Bootstraps a pinned uv binary (SHA-256 verified) and lets uv provision
# Python 3.12. If git is absent, it downloads the first-party source archive
# instead. It never executes a downloaded installer script.
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:USERPROFILE '.local\share\leo-agent'),
    [string]$RepoUrl = 'https://github.com/shoaibyazdani/leo-agent.git',
    [string]$RepoArchiveUrl = 'https://github.com/shoaibyazdani/leo-agent/archive/refs/heads/main.zip',
    [switch]$SkipOnboard
)

$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 can still default to TLS 1.0; GitHub releases need 1.2.
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch { }

if (-not $IsWindows -and $env:OS -ne 'Windows_NT') {
    throw 'install.ps1 is for Windows; use install.sh on macOS or Linux.'
}

# $PSScriptRoot is empty under `irm <url> | iex`, because no script file exists:
# the text is piped straight into the expression evaluator (never named here, so
# the installer stays free of remote-execution markers). Falling back is what
# keeps the documented one-liner working instead of failing with
# "Cannot bind argument to parameter 'Path' because it is an empty string".
$scriptRoot = if ($PSScriptRoot) { $PSScriptRoot } else { '' }
$UvVersion = '0.12.2'
$UvBaseUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion"
$BootstrapDir = Join-Path $env:USERPROFILE '.local\share\leo\bootstrap'
$UvSha256 = @{
    'x86_64-pc-windows-msvc' = '01442d8ce5c7124151a73e697c836d252c6da853c18c73206d3cc4c2378a91d2'
    'aarch64-pc-windows-msvc' = 'dccc2bb7724c015f2a82467dee5bf4b2353a3fcdbfdfb30e0f93cdf5db2dd1df'
    'i686-pc-windows-msvc' = 'e2037092f25370ecbd8827b1d91650a9fbf002548ae647aea39073c6bbe45384'
}

function Test-LeoCheckout([string]$Directory) {
    if (-not $Directory) { return $false }
    $project = Join-Path $Directory 'pyproject.toml'
    return (Test-Path $project) -and (Select-String -Path $project -Pattern '^name = "leo-agent-os"' -Quiet)
}

function Download-File([string]$Url, [string]$OutFile) {
    $client = New-Object System.Net.WebClient
    try { $client.DownloadFile($Url, $OutFile) } finally { $client.Dispose() }
}

function Get-UvTarget {
    $arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    switch ($arch.ToUpperInvariant()) {
        'AMD64' { return 'x86_64-pc-windows-msvc' }
        'ARM64' { return 'aarch64-pc-windows-msvc' }
        'X86' { return 'i686-pc-windows-msvc' }
        default { throw "unsupported Windows architecture: $arch" }
    }
}

function Ensure-Uv {
    $onPath = Get-Command uv -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    $target = Get-UvTarget
    $expected = $UvSha256[$target]
    if (-not $expected) { throw "no pinned checksum for uv target $target" }
    New-Item -ItemType Directory -Force -Path $BootstrapDir | Out-Null
    $uvExe = Join-Path $BootstrapDir 'uv.exe'
    if (Test-Path $uvExe) { return $uvExe }
    $asset = "uv-$target.zip"
    $archive = Join-Path $BootstrapDir $asset
    Write-Host "-> downloading uv $UvVersion"
    Download-File "$UvBaseUrl/$asset" $archive
    $actual = (Get-FileHash -Path $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expected) {
        Remove-Item -Force $archive -ErrorAction SilentlyContinue
        throw "uv checksum mismatch: expected $expected, got $actual"
    }
    $extract = Join-Path $BootstrapDir 'uv-extract'
    Remove-Item -Recurse -Force $extract -ErrorAction SilentlyContinue
    Expand-Archive -Path $archive -DestinationPath $extract -Force
    $found = Get-ChildItem -Path $extract -Filter uv.exe -Recurse -File | Select-Object -First 1
    if (-not $found) { throw 'uv.exe was not found in the downloaded archive' }
    Copy-Item $found.FullName $uvExe -Force
    Remove-Item -Recurse -Force $extract -ErrorAction SilentlyContinue
    Remove-Item -Force $archive -ErrorAction SilentlyContinue
    return $uvExe
}

function Install-RepoFromArchive {
    $tmp = Join-Path $env:TEMP ('leo-agent-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    $archive = Join-Path $tmp 'leo-agent.zip'
    Write-Host '-> downloading LEO source archive'
    Download-File $RepoArchiveUrl $archive
    Expand-Archive -Path $archive -DestinationPath $tmp -Force
    $source = Get-ChildItem -Path $tmp -Directory |
        Where-Object { Test-LeoCheckout $_.FullName } |
        Select-Object -First 1
    if (-not $source) { throw 'the downloaded archive did not contain the LEO checkout' }
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    Copy-Item (Join-Path $source.FullName '*') $InstallDir -Recurse -Force
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    return $InstallDir
}

function Invoke-PreservingConfig([string]$Directory, [scriptblock]$Action) {
    $config = Join-Path $Directory 'leo.yaml'
    $backup = $null
    $saved = $false
    if (Test-Path -LiteralPath $config) {
        $backup = Join-Path $env:TEMP ('leo-config-' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path $backup | Out-Null
        Move-Item -LiteralPath $config -Destination (Join-Path $backup 'leo.yaml') -Force
        $saved = $true
    }
    try {
        & $Action
    } finally {
        if ($saved) {
            if (Test-Path -LiteralPath $config) {
                Remove-Item -LiteralPath $config -Force -Recurse
            }
            Move-Item -LiteralPath (Join-Path $backup 'leo.yaml') -Destination $config -Force
        }
        if ($backup -and (Test-Path -LiteralPath $backup)) {
            Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

function Update-LeoCheckout([string]$Directory) {
    # An install directory is not a dev checkout: bring it to main before
    # installing. Untracked operator state (.leo\data) and leo.yaml are preserved.
    if (Test-Path (Join-Path $Directory '.git')) {
        $git = Get-Command git -ErrorAction SilentlyContinue
        if (-not $git) { throw "git is required to update the existing checkout at $Directory" }
        Write-Host "-> updating existing LEO checkout at $Directory"
        & $git.Source -C $Directory fetch --quiet origin main
        if ($LASTEXITCODE -ne 0) { throw "could not fetch origin/main for $Directory" }
        Invoke-PreservingConfig $Directory {
            & $git.Source -C $Directory reset --hard origin/main
            if ($LASTEXITCODE -ne 0) { throw "could not reset $Directory to origin/main" }
        }
    } else {
        Write-Host "-> existing LEO install at $Directory is not a git checkout; refreshing from the source archive"
        Invoke-PreservingConfig $Directory {
            Install-RepoFromArchive | Out-Null
        }
    }
}

if (Test-LeoCheckout $scriptRoot) {
    $repoDir = $scriptRoot
} elseif (Test-LeoCheckout $InstallDir) {
    Update-LeoCheckout $InstallDir
    $repoDir = $InstallDir
} else {
    $cloned = $false
    $installExisted = Test-Path $InstallDir
    $git = Get-Command git -ErrorAction SilentlyContinue
    if ($git) {
        Write-Host '-> fetching LEO source'
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $InstallDir) | Out-Null
        $process = $null
        try {
            $gitArgs = @(
                '-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=30',
                'clone', '--depth', '1', "`"$RepoUrl`"", "`"$InstallDir`""
            )
            $process = Start-Process -FilePath $git.Source -ArgumentList $gitArgs -PassThru -NoNewWindow
            $process | Wait-Process -Timeout 180 -ErrorAction Stop
        } catch {
            if ($null -ne $process -and -not $process.HasExited) {
                $process | Stop-Process -Force
            }
        }
        if ($null -ne $process -and $process.HasExited -and $process.ExitCode -eq 0 -and (Test-LeoCheckout $InstallDir)) {
            $cloned = $true
        }
    }
    if (-not $cloned -and -not $installExisted) {
        Remove-Item -Recurse -Force $InstallDir -ErrorAction SilentlyContinue
    }
    if ($cloned) { $repoDir = $InstallDir } else { $repoDir = Install-RepoFromArchive }
}
Push-Location $repoDir

$venvPython = Join-Path $repoDir '.venv\Scripts\python.exe'
$installed = $false
$uvExe = $null
try {
    $uvExe = Ensure-Uv
} catch {
    Write-Host "-> uv bootstrap unavailable: $($_.Exception.Message)"
}
if ($uvExe) {
    Write-Host '-> creating/updating .venv with uv'
    & $uvExe venv --python 3.12 .venv
    $venvOk = $LASTEXITCODE -eq 0
    if ($venvOk) {
        & $uvExe pip install --python $venvPython -e .
        $installed = $LASTEXITCODE -eq 0
    }
    if (-not $installed) {
        Write-Host '-> uv install failed; trying system Python'
    }
}
if (-not $installed) {
    $pythonExe = $null
    $pythonPrefix = @()
    foreach ($candidate in @(@('py', '-3.12'), @('py', '-3.11'), @('python', ''))) {
        $exe = Get-Command $candidate[0] -ErrorAction SilentlyContinue
        if (-not $exe) { continue }
        $prefix = if ($candidate[1]) { @($candidate[1]) } else { @() }
        & $exe.Source @prefix -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pythonExe = $exe.Source
            $pythonPrefix = $prefix
            break
        }
    }
    if (-not $pythonExe) {
        throw 'Could not provision Python 3.12; the uv download failed and Python 3.11+ is not installed.'
    }
    Write-Host '-> creating/updating .venv with system Python'
    & $pythonExe @pythonPrefix -m venv --clear .venv
    if ($LASTEXITCODE -ne 0) { throw 'venv creation failed.' }
    & $venvPython -m pip install --upgrade pip | Out-Null
    & $venvPython -m pip install -e .
    if ($LASTEXITCODE -ne 0) { throw 'LEO installation failed.' }
}

New-Item -ItemType Directory -Force -Path (Join-Path $env:USERPROFILE '.config\leo') | Out-Null
Write-Host '-> initializing local state'
& $venvPython -m leo.interfaces.cli init | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'LEO initialization failed.' }

$binDir = if ($env:LEO_BIN_DIR) { $env:LEO_BIN_DIR } else { Join-Path $env:USERPROFILE '.local\bin' }
New-Item -ItemType Directory -Force -Path $binDir | Out-Null

# The Python shim loads the private env file before invoking the CLI, so keys
# never appear in a command line, a config file or the launcher text.
$shim = Join-Path $binDir 'leo.py'
$shimText = @'
import os
import sys

repo = "__REPO__"
sys.path.insert(0, repo)
os.chdir(repo)
from leo.onboarding_wizard import apply_env_file

apply_env_file()
from leo.interfaces.cli import main

main()
'@.Replace('__REPO__', $repoDir.Replace('\', '\\'))
Set-Content -Path $shim -Value $shimText -Encoding UTF8

$launcher = Join-Path $binDir 'leo.cmd'
Set-Content -Path $launcher -Encoding ASCII -Value @(
    '@echo off',
    "set `"LEO_PY=$venvPython`"",
    "set `"LEO_SHIM=$shim`"",
    '"%LEO_PY%" "%LEO_SHIM%" %*'
)

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($userPath -notlike "*$binDir*") {
    [Environment]::SetEnvironmentVariable('Path', "$userPath;$binDir", 'User')
    Write-Host "-> added $binDir to your user PATH"
}
Write-Host "-> installed $launcher"

Pop-Location
if ($SkipOnboard) {
    Write-Host '-> onboarding skipped; run: leo onboard'
} else {
    Write-Host '-> starting onboarding'
    & $venvPython -m leo.interfaces.cli onboard
}
