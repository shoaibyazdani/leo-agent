<#
.SYNOPSIS
Sign a LEO-owned Windows payload executable with Authenticode + RFC3161 timestamp.

Called before electron-builder so the bundled Python backend executable
(desktop/resources/backend/leo-backend/leo-backend.exe), which electron-builder
does not sign itself, carries the same publisher signature as the Electron app,
the NSIS uninstaller and the installer. Fails loudly if the certificate or
signtool is missing; never reports success without signing.

.PARAMETER File
Executable to sign.

.PARAMETER CertificatePath
PFX/P12 code-signing certificate path (also env WINDOWS_CSC_PATH).

.PARAMETER CertificatePassword
Certificate password (also env WINDOWS_CSC_KEY_PASSWORD).

.PARAMETER TimestampUrl
RFC3161 timestamp server (also env WINDOWS_TIMESTAMP_URL; default DigiCert).
#>
param(
  [Parameter(Mandatory = $true)][string]$File,
  [string]$CertificatePath = $env:WINDOWS_CSC_PATH,
  [string]$CertificatePassword = $env:WINDOWS_CSC_KEY_PASSWORD,
  [string]$TimestampUrl = $env:WINDOWS_TIMESTAMP_URL
)

$ErrorActionPreference = 'Stop'

function Find-SignTool {
  $roots = @(
    (Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'),
    (Join-Path $env:ProgramFiles 'Windows Kits\10\bin')
  ) | Where-Object { $_ -and (Test-Path $_) }
  foreach ($root in $roots) {
    $candidate = Get-ChildItem -Path $root -Filter 'signtool.exe' -Recurse -ErrorAction SilentlyContinue |
      Where-Object { $_.FullName -match '\\x64\\signtool\.exe$' } |
      Sort-Object FullName -Descending |
      Select-Object -First 1
    if ($candidate) { return $candidate.FullName }
  }
  $onPath = Get-Command signtool.exe -ErrorAction SilentlyContinue
  if ($onPath) { return $onPath.Source }
  return $null
}

if (-not (Test-Path -LiteralPath $File)) {
  throw "Payload executable not found: $File"
}
if (-not $CertificatePath) { throw "WINDOWS_CSC_PATH / -CertificatePath is required; refusing to sign without a certificate." }
if (-not (Test-Path -LiteralPath $CertificatePath)) { throw "Signing certificate not found: $CertificatePath" }
if (-not $CertificatePassword) { throw "WINDOWS_CSC_KEY_PASSWORD / -CertificatePassword is required." }
if (-not $TimestampUrl) { $TimestampUrl = 'http://timestamp.digicert.com' }

$signtool = Find-SignTool
if (-not $signtool) { throw "signtool.exe not found (install the Windows SDK)." }

$filePath = (Resolve-Path -LiteralPath $File).Path
Write-Host "Signing payload: $filePath"
Write-Host "  certificate: $CertificatePath"
Write-Host "  timestamp:   $TimestampUrl"
& $signtool sign /fd SHA256 /td SHA256 /tr $TimestampUrl /f $CertificatePath /p $CertificatePassword $filePath
if ($LASTEXITCODE -ne 0) { throw "signtool sign failed for $filePath (exit $LASTEXITCODE)" }

& $signtool verify /pa /v $filePath
if ($LASTEXITCODE -ne 0) { throw "signtool verify failed for $filePath (exit $LASTEXITCODE)" }

$sig = Get-AuthenticodeSignature -LiteralPath $filePath
if ([string]$sig.Status -ne 'Valid') { throw "Authenticode status for $filePath is $($sig.Status), expected Valid" }
if ($null -eq $sig.TimeStamperCertificate) { throw "No timestamp on $filePath" }
Write-Host "Signed and verified: $filePath ($($sig.SignerCertificate.Subject))"
