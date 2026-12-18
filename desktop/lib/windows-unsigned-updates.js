'use strict';

const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const path = require('node:path');
const fs = require('node:fs');

const POWERSHELL = [
  "$ErrorActionPreference = 'Stop';",
  "$sig = Get-AuthenticodeSignature -LiteralPath $env:LEO_UPDATE_FILE;",
  "if ($sig.Status -eq [System.Management.Automation.SignatureStatus]::NotSigned",
  "    -and $null -eq $sig.SignerCertificate) { Write-Output 'LEO_NOT_SIGNED' }",
].join(' ');

async function isUnsignedWindowsExecutable(file, run = promisify(execFile)) {
  if (!process.env.SystemRoot) return false;
  const program = path.win32.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  try {
    const result = await run(program, [
      '-NoProfile', '-NonInteractive', '-EncodedCommand', Buffer.from(POWERSHELL, 'utf16le').toString('base64'),
    ], {
      env: { ...process.env, LEO_UPDATE_FILE: file },
      windowsHide: true, timeout: 20_000,
    });
    return !result.stderr && result.stdout.trim() === 'LEO_NOT_SIGNED';
  } catch {
    return false;
  }
}

async function markWindowsInstaller(file, assetURL) {
  // Preserve the Internet zone so ShellExecute can show the usual Windows
  // trust prompts. Don't launch if the volume cannot store the mark.
  const stream = file + ':Zone.Identifier';
  const contents = '[ZoneTransfer]\r\nZoneId=3\r\nHostUrl=' + assetURL + '\r\n';
  await fs.promises.writeFile(stream, contents, 'utf8');
  if (await fs.promises.readFile(stream, 'utf8') !== contents) throw new Error('Could not preserve Windows download provenance.');
}

module.exports = { isUnsignedWindowsExecutable, markWindowsInstaller };
