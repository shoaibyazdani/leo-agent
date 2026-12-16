// afterPack hook: electron-builder copies extraResources verbatim, which can
// drop the executable bit on POSIX. Restore it and leave an inventory line for
// the verification report. Signing of the nested backend tree is deliberately
// NOT done here: unsigned PR builds must stay unsigned, and the signed-release
// lane owns the deep-sign steps behind protected credentials.
'use strict';

const fs = require('node:fs');
const path = require('node:path');

exports.default = async function afterPack(context) {
  const resources = context.appOutDir
    ? (context.electronPlatformName === 'darwin'
        ? path.join(context.appOutDir, `${context.packager.appInfo.productFilename}.app`, 'Contents', 'Resources')
        : path.join(context.appOutDir, 'resources'))
    : null;
  if (!resources) return;
  const backendRoot = path.join(resources, 'backend', 'leo-backend');
  if (!fs.existsSync(backendRoot)) {
    console.log(`[after-pack] backend bundle missing at ${backendRoot}`);
    return;
  }
  const entries = fs.readdirSync(backendRoot).sort();
  console.log(`[after-pack] backend payload: ${entries.join(', ')}`);
  if (context.electronPlatformName !== 'win32') {
    for (const name of ['leo-backend']) {
      const target = path.join(backendRoot, name);
      if (fs.existsSync(target)) fs.chmodSync(target, 0o755);
    }
  }
};
