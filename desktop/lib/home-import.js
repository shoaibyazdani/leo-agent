// Import an existing LEO home (checkout install or earlier LEO_HOME) into the
// desktop-managed LEO_HOME. Never silent: the caller shows the source and the
// destination and requires an explicit confirmation, stops the backend first,
// and restarts it afterwards.
//
// Safety model:
// - Only the SQLite database is imported. Credentials, provider sign-in and
//   config files are never copied, read for secrets or logged; sign-in stays a
//   separate onboarding step.
// - The source is inspected (integrity_check + foreign_key_check) before the
//   current data is touched; a corrupt source is rejected.
// - The current target database is copied with VACUUM INTO into
//   <LEO_HOME>/backups/<timestamp>/ and verified with integrity_check,
//   foreign_key_check, a sha256 and a manifest. Any failure aborts with the
//   current data untouched.
// - The import itself is VACUUM INTO a temp file in the target directory,
//   verified (integrity, foreign keys, identical per-table row counts), then
//   atomically renamed over data/leo.db; stale -wal/-shm sidecars are removed
//   while the backend is stopped.
// - restoreBackup() is the tested, documented recovery path.
'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const DB_RELATIVE = path.join('data', 'leo.db');
const BACKUPS_DIRNAME = 'backups';
const SIDECARS = Object.freeze(['-wal', '-shm']);

// Where an old LEO install keeps its database, most specific first.
const SOURCE_LAYOUTS = Object.freeze([
  { layout: 'leo-home', relative: path.join('data', 'leo.db') },
  { layout: 'checkout', relative: path.join('.leo', 'data', 'leo.db') },
  { layout: 'direct', relative: 'leo.db' },
]);

// node:sqlite is loaded lazily: a runtime without it must still start the
// shell, and the import action reports a clear error instead.
function defaultSqlite() {
  return require('node:sqlite');
}

function isFile(file, fsModule = fs) {
  try { return fsModule.statSync(file).isFile(); } catch { return false; }
}

function failure(code, reason, extra = {}) {
  return { ok: false, code, reason, ...extra };
}

/**
 * Find the database inside a folder the user picked.
 * Accepts a LEO_HOME (data/leo.db), a checkout root (.leo/data/leo.db) or a
 * folder that directly contains leo.db.
 * @param {string} folder
 * @param {{fsModule?: typeof fs}} [options]
 */
function detectSourceDatabase(folder, { fsModule = fs } = {}) {
  if (!folder || typeof folder !== 'string') {
    return failure('invalid-folder', 'No folder was selected.');
  }
  let root;
  try {
    root = fsModule.realpathSync(folder);
  } catch {
    return failure('folder-missing', `The selected folder does not exist: ${folder}`);
  }
  const candidates = SOURCE_LAYOUTS
    .map(({ layout, relative }) => ({ layout, dbPath: path.join(root, relative) }))
    .filter(({ dbPath }) => isFile(dbPath, fsModule));
  if (!candidates.length) {
    return failure(
      'source-missing',
      'No LEO database found in that folder. Expected data/leo.db, .leo/data/leo.db or leo.db.',
    );
  }
  const chosen = candidates[0];
  return { ok: true, layout: chosen.layout, dbPath: chosen.dbPath, folder: root, candidates };
}

/**
 * True when both paths exist and refer to the same file (same resolved path or
 * same device+inode).
 * @param {string} a
 * @param {string} b
 * @param {{fsModule?: typeof fs}} [options]
 */
function sameFile(a, b, { fsModule = fs } = {}) {
  try {
    const ra = fsModule.realpathSync(a);
    const rb = fsModule.realpathSync(b);
    if (ra === rb) return true;
    const sa = fsModule.statSync(ra);
    const sb = fsModule.statSync(rb);
    return sa.dev === sb.dev && sa.ino === sb.ino;
  } catch {
    return false;
  }
}

/**
 * Streaming sha256 of a file.
 * @param {string} file
 * @param {{fsModule?: typeof fs}} [options]
 * @returns {Promise<string>}
 */
function sha256File(file, { fsModule = fs } = {}) {
  return new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256');
    const stream = fsModule.createReadStream(file);
    stream.on('data', (chunk) => hash.update(chunk));
    stream.on('error', reject);
    stream.on('end', () => resolve(hash.digest('hex')));
  });
}

/**
 * Read a database and report integrity, foreign keys, per-table row counts,
 * size and checksum. Never throws for a corrupt/unreadable file.
 * @param {string} file
 * @param {{sqlite?: any, fsModule?: typeof fs, readOnly?: boolean}} [options]
 */
async function inspectDatabase(file, { sqlite = defaultSqlite(), fsModule = fs, readOnly = true } = {}) {
  let db;
  try {
    db = new sqlite.DatabaseSync(file, { readOnly });
  } catch (err) {
    return failure('unreadable', `Not a readable SQLite database: ${err && err.message ? err.message : err}`);
  }
  try {
    let integrity;
    let foreignKeys;
    const tables = {};
    try {
      integrity = db.prepare('PRAGMA integrity_check').all().map((row) => Object.values(row)[0]);
      foreignKeys = db.prepare('PRAGMA foreign_key_check').all();
      const rows = db.prepare(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
      ).all();
      for (const row of rows) {
        const name = String(row.name);
        const quoted = `"${name.replace(/"/g, '""')}"`;
        tables[name] = Number(db.prepare(`SELECT count(*) AS c FROM ${quoted}`).get().c);
      }
    } catch (err) {
      return failure('corrupt', `SQLite could not read this database: ${err && err.message ? err.message : err}`);
    }
    const integrityOk = integrity.length === 1 && integrity[0] === 'ok';
    const result = {
      ok: integrityOk && foreignKeys.length === 0,
      integrity,
      foreignKeyViolations: foreignKeys.length,
      tables,
      sizeBytes: fsModule.statSync(file).size,
      sha256: await sha256File(file, { fsModule }),
    };
    if (!integrityOk) return { ...result, ...failure('corrupt', 'integrity_check failed') };
    if (foreignKeys.length) {
      return { ...result, ...failure('foreign-key', `foreign_key_check found ${foreignKeys.length} violation(s)`) };
    }
    return result;
  } finally {
    try { db.close(); } catch { /* already closed */ }
  }
}

/**
 * If the source has WAL sidecars, work on a byte copy so SQLite can recover the
 * WAL without ever writing to the user's original database.
 * @param {string} dbPath
 * @param {string} stagingDir
 * @param {{fsModule?: typeof fs}} [options]
 */
function stageSource(dbPath, stagingDir, { fsModule = fs } = {}) {
  const hasSidecars = SIDECARS.some((suffix) => fsModule.existsSync(dbPath + suffix));
  if (!hasSidecars) return { dbPath, readOnly: true, staged: false };
  const staged = path.join(stagingDir, path.basename(dbPath));
  fsModule.copyFileSync(dbPath, staged);
  for (const suffix of SIDECARS) {
    if (fsModule.existsSync(dbPath + suffix)) fsModule.copyFileSync(dbPath + suffix, staged + suffix);
  }
  return { dbPath: staged, readOnly: false, staged: true };
}

/**
 * SQLite-consistent copy of `sourceDb` into `destDb` (VACUUM INTO). The
 * destination must not exist.
 */
function vacuumInto(sourceDb, destDb, { sqlite = defaultSqlite(), readOnly = true } = {}) {
  const db = new sqlite.DatabaseSync(sourceDb, { readOnly });
  try {
    // VACUUM INTO takes a literal, not a bound parameter; the path is ours.
    db.exec(`VACUUM INTO '${String(destDb).replace(/'/g, "''")}'`);
  } finally {
    try { db.close(); } catch { /* already closed */ }
  }
}

function timestampForDir(date) {
  return date.toISOString().replace(/[:.]/g, '-');
}

/**
 * Copy the current database to <backupsRoot>/<timestamp>/ and prove the copy
 * with integrity_check, foreign_key_check, sha256 and a manifest.
 * @param {{
 *   dbPath: string,
 *   backupsRoot: string,
 *   now?: () => Date,
 *   sqlite?: any,
 *   fsModule?: typeof fs,
 *   appVersion?: string,
 *   sourceDatabase?: string|null,
 *   reason?: string,
 * }} options
 */
async function createVerifiedBackup({
  dbPath,
  backupsRoot,
  now = () => new Date(),
  sqlite = defaultSqlite(),
  fsModule = fs,
  appVersion = '',
  sourceDatabase = null,
  importSource = null,
  reason = 'pre-import',
} = {}) {
  if (!isFile(dbPath, fsModule)) {
    return failure('backup-source-missing', `There is no database to back up at ${dbPath}`);
  }
  const stamp = timestampForDir(now());
  let dir = path.join(backupsRoot, stamp);
  for (let n = 1; fsModule.existsSync(dir); n += 1) dir = path.join(backupsRoot, `${stamp}-${n}`);
  const backupDb = path.join(dir, 'leo.db');
  try {
    fsModule.mkdirSync(dir, { recursive: true, mode: 0o700 });
    // Read-write: a stopped backend may have left a WAL that SQLite must
    // recover before the copy; this never loses committed data.
    vacuumInto(dbPath, backupDb, { sqlite, readOnly: false });
    const info = await inspectDatabase(backupDb, { sqlite, fsModule });
    if (!info.ok) {
      fsModule.rmSync(dir, { recursive: true, force: true });
      return failure('backup-invalid', `The backup did not verify: ${info.reason}`);
    }
    fsModule.chmodSync(backupDb, 0o600);
    const manifest = {
      format: 1,
      reason,
      createdAt: now().toISOString(),
      appVersion: appVersion || null,
      // Provenance of the backed-up file itself, plus the import that
      // triggered it (they are different databases).
      sourceDatabase: sourceDatabase || dbPath,
      importSource: importSource || null,
      backupDatabase: backupDb,
      sha256: info.sha256,
      sizeBytes: info.sizeBytes,
      integrityCheck: info.integrity,
      foreignKeyViolations: info.foreignKeyViolations,
      tables: info.tables,
    };
    fsModule.writeFileSync(
      path.join(dir, 'manifest.json'),
      `${JSON.stringify(manifest, null, 2)}\n`,
      { mode: 0o600 },
    );
    return { ok: true, dir, database: backupDb, manifest };
  } catch (err) {
    try { fsModule.rmSync(dir, { recursive: true, force: true }); } catch { /* best effort */ }
    return failure('backup-failed', `Could not create a verified backup: ${err && err.message ? err.message : err}`);
  }
}

/**
 * Replace <leoHome>/data/leo.db with the selected source database.
 * The managed backend must be stopped by the caller.
 * @param {{
 *   sourceDb: string,
 *   leoHome: string,
 *   now?: () => Date,
 *   sqlite?: any,
 *   fsModule?: typeof fs,
 *   appVersion?: string,
 * }} options
 */
async function migrateDatabase({
  sourceDb,
  leoHome,
  now = () => new Date(),
  sqlite = defaultSqlite(),
  fsModule = fs,
  appVersion = '',
} = {}) {
  if (!leoHome) return failure('invalid-home', 'LEO_HOME is not configured.');
  const targetDb = path.join(leoHome, DB_RELATIVE);
  const backupsRoot = path.join(leoHome, BACKUPS_DIRNAME);
  if (!sourceDb || !isFile(sourceDb, fsModule)) {
    return failure('source-missing', `Source database not found: ${sourceDb || '(none)'}`);
  }
  if (sameFile(sourceDb, targetDb, { fsModule })) {
    return failure('same-path', 'The selected database is already the one in use; nothing was changed.');
  }

  let stagingDir;
  try {
    stagingDir = fsModule.mkdtempSync(path.join(os.tmpdir(), 'leo-import-'));
  } catch (err) {
    return failure('staging-failed', `Could not create a temporary directory: ${err && err.message ? err.message : err}`);
  }
  try {
    const staged = stageSource(sourceDb, stagingDir, { fsModule });
    const sourceInfo = await inspectDatabase(staged.dbPath, { sqlite, fsModule, readOnly: staged.readOnly });
    if (!sourceInfo.ok) {
      const walHint = staged.staged
        ? ' The source has WAL files; if the old LEO is still running, quit it first and try again.'
        : '';
      return failure(
        sourceInfo.code === 'foreign-key' ? 'source-foreign-key' : 'source-corrupt',
        `The source database was rejected: ${sourceInfo.reason}.${walHint} Nothing was changed.`,
      );
    }

    let backup = null;
    if (isFile(targetDb, fsModule)) {
      backup = await createVerifiedBackup({
        dbPath: targetDb,
        backupsRoot,
        now,
        sqlite,
        fsModule,
        appVersion,
        sourceDatabase: targetDb,
        importSource: sourceDb,
        reason: 'pre-import',
      });
      if (!backup.ok) {
        return failure('backup-failed', `${backup.reason}. The current data was not changed.`);
      }
    }

    const dataDir = path.dirname(targetDb);
    fsModule.mkdirSync(dataDir, { recursive: true, mode: 0o700 });
    const tempDb = path.join(dataDir, `.leo-import-${process.pid}-${now().getTime()}.tmp`);
    let replaced = false;
    try {
      try { fsModule.rmSync(tempDb, { force: true }); } catch { /* absent */ }
      vacuumInto(staged.dbPath, tempDb, { sqlite, readOnly: staged.readOnly });
      const tempInfo = await inspectDatabase(tempDb, { sqlite, fsModule });
      if (!tempInfo.ok) {
        return failure(
          'verify-failed',
          `The imported copy failed verification (${tempInfo.reason}); the current data was not changed.`,
          { backupDir: backup ? backup.dir : null },
        );
      }
      if (JSON.stringify(tempInfo.tables) !== JSON.stringify(sourceInfo.tables)) {
        return failure(
          'verify-failed',
          'The imported copy does not match the source row counts; the current data was not changed.',
          { backupDir: backup ? backup.dir : null },
        );
      }
      fsModule.chmodSync(tempDb, 0o600);
      // The backend is stopped: drop stale sidecars before the atomic rename
      // so SQLite never pairs the new database with an old WAL.
      for (const suffix of SIDECARS) {
        try { fsModule.rmSync(targetDb + suffix, { force: true }); } catch { /* best effort */ }
      }
      fsModule.renameSync(tempDb, targetDb);
      replaced = true;
      return {
        ok: true,
        target: targetDb,
        backupDir: backup ? backup.dir : null,
        backupManifest: backup ? backup.manifest : null,
        sourceSha256: sourceInfo.sha256,
        tables: tempInfo.tables,
      };
    } catch (err) {
      return failure(
        'migration-failed',
        `Import failed: ${err && err.message ? err.message : err}. ` +
          (backup ? `A verified backup is at ${backup.dir}.` : 'The current data was not changed.'),
        { backupDir: backup ? backup.dir : null },
      );
    } finally {
      if (!replaced) {
        try { fsModule.rmSync(tempDb, { force: true }); } catch { /* best effort */ }
      }
    }
  } finally {
    try { fsModule.rmSync(stagingDir, { recursive: true, force: true }); } catch { /* best effort */ }
  }
}

/**
 * Recovery path: verify a backup against its manifest and restore it over
 * <leoHome>/data/leo.db. The managed backend must be stopped.
 * @param {{backupDir: string, leoHome: string, sqlite?: any, fsModule?: typeof fs}} options
 */
async function restoreBackup({ backupDir, leoHome, sqlite = defaultSqlite(), fsModule = fs } = {}) {
  if (!leoHome) return failure('invalid-home', 'LEO_HOME is not configured.');
  const backupDb = path.join(backupDir || '', 'leo.db');
  if (!backupDir || !isFile(backupDb, fsModule)) {
    return failure('backup-missing', `No leo.db in the backup directory: ${backupDir || '(none)'}`);
  }
  let manifest;
  try {
    manifest = JSON.parse(fsModule.readFileSync(path.join(backupDir, 'manifest.json'), 'utf8'));
  } catch {
    return failure('manifest-missing', 'The backup has no readable manifest.json; refusing to restore it.');
  }
  const info = await inspectDatabase(backupDb, { sqlite, fsModule });
  if (!info.ok) return failure('backup-corrupt', `The backup did not verify: ${info.reason}`);
  if (manifest && manifest.sha256 && manifest.sha256 !== info.sha256) {
    return failure('backup-checksum', 'The backup checksum does not match its manifest; refusing to restore it.');
  }
  const targetDb = path.join(leoHome, DB_RELATIVE);
  const tempDb = path.join(path.dirname(targetDb), `.leo-restore-${process.pid}-${Date.now()}.tmp`);
  try {
    fsModule.mkdirSync(path.dirname(targetDb), { recursive: true, mode: 0o700 });
    fsModule.copyFileSync(backupDb, tempDb);
    fsModule.chmodSync(tempDb, 0o600);
    for (const suffix of SIDECARS) {
      try { fsModule.rmSync(targetDb + suffix, { force: true }); } catch { /* best effort */ }
    }
    fsModule.renameSync(tempDb, targetDb);
    return { ok: true, restoredTo: targetDb, manifest };
  } catch (err) {
    try { fsModule.rmSync(tempDb, { force: true }); } catch { /* best effort */ }
    return failure('restore-failed', `Could not restore the backup: ${err && err.message ? err.message : err}`);
  }
}

module.exports = {
  DB_RELATIVE,
  BACKUPS_DIRNAME,
  SOURCE_LAYOUTS,
  detectSourceDatabase,
  sameFile,
  sha256File,
  inspectDatabase,
  createVerifiedBackup,
  migrateDatabase,
  restoreBackup,
};
