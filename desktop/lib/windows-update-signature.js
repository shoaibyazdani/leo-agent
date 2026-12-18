'use strict';

const { execFile } = require('node:child_process');
const { promisify } = require('node:util');
const path = require('node:path');

const POWERSHELL_CODE = [
  "$ErrorActionPreference = 'Stop'",
  "$sig = Get-AuthenticodeSignature -LiteralPath $env:LEO_UPDATE_FILE",
  "if ($null -eq $sig.SignerCertificate) { throw 'No signing certificate' }",
  "@{ status = [int]$sig.Status; subject = $sig.SignerCertificate.Subject;",
  "name = $sig.SignerCertificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false) }",
  "| ConvertTo-Json -Compress",
].join(' ');

async function verifyWindowsUpdate(publishers, file, run = promisify(execFile)) {
  if (!process.env.SystemRoot || !Array.isArray(publishers) || !publishers.length) {
    return 'Windows signature verification is not configured.';
  }
  try {
    const executable = path.win32.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
    const { stdout, stderr } = await run(executable, [
      '-NoProfile', '-NonInteractive', '-EncodedCommand',
      Buffer.from(POWERSHELL_CODE, 'utf16le').toString('base64'),
    ], {
      env: { ...process.env, LEO_UPDATE_FILE: file },
      windowsHide: true,
      timeout: 20_000,
    });
    if (stderr) return 'Windows signature verification did not complete cleanly.';
    const { status, subject, name } = JSON.parse(stdout);
    if (status === 0 && publishers.some((publisher) =>
      typeof publisher === 'string' && publisher.trim()
      && (publisher === subject || publisher === name))) return null;
    return 'The update does not have a valid signature from the pinned publisher.';
  } catch {
    return 'Windows signature verification failed.';
  }
}

module.exports = { verifyWindowsUpdate };
