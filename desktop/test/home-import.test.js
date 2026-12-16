'use strict';

// Import-flow tests use node:sqlite (Node 24) to build real databases; no
// Electron and no backend process are needed.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { DatabaseSync } = require('node:sqlite');

const {
  detectSourceDatabase,
  sha256File,
  inspectDatabase,
  createVerifiedBackup,
  migrateDatabase,
  restoreBackup,
} = require('../lib/home-import');

function tempDir(prefix = 'leo-import-test-') {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function createDb(file, { conversations = 1, fkOrphan = false } = {}) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const db = new DatabaseSync(file);
  try {
    db.exec(`
      CREATE TABLE conversations (id INTEGER PRIMARY KEY, title TEXT NOT NULL);
      CREATE TABLE messages (
        id INTEGER PRIMARY KEY,
        conversation_id INTEGER NOT NULL REFERENCES conversations(id),
        body TEXT NOT NULL
      );
    `);
    for (let i = 0; i < conversations; i += 1) {
      db.prepare('INSERT INTO conversations(title) VALUES (?)').run(`c${i}`);
      db.prepare('INSERT INTO messages(conversation_id, body) VALUES (?, ?)').run(i + 1, `m${i}`);
    }
    if (fkOrphan) {
      db.exec('PRAGMA foreign_keys=OFF');
      db.prepare('INSERT INTO messages(conversation_id, body) VALUES (?, ?)').run(999, 'orphan');
    }
  } finally {
    db.close();
  }
}

function countRows(file, table = 'messages') {
  const db = new DatabaseSync(file, { readOnly: true });
  try {
    return Number(db.prepare(`SELECT count(*) AS c FROM "${table}"`).get().c);
  } finally {
    db.close();
  }
}

// Leave a genuine, un-checkpointed WAL next to a database: a crashed backend
// state. Committed rows live only in the -wal file.
function leaveWalBehind(dbPath) {
  const db = new DatabaseSync(dbPath);
  db.exec('PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0');
  db.prepare('INSERT INTO conversations(title) VALUES (?)').run('wal-only');
  db.prepare('INSERT INTO messages(conversation_id, body) VALUES (?, ?)').run(1, 'wal-only');
  const snapshot = `${dbPath}.snapshot`;
  fs.mkdirSync(snapshot, { recursive: true });
  for (const suffix of ['', '-wal', '-shm']) {
    if (fs.existsSync(dbPath + suffix)) {
      fs.copyFileSync(dbPath + suffix, path.join(snapshot, path.basename(dbPath) + suffix));
    }
  }
  db.close();
  for (const suffix of ['', '-wal', '-shm']) {
    const saved = path.join(snapshot, path.basename(dbPath) + suffix);
    if (fs.existsSync(saved)) fs.copyFileSync(saved, dbPath + suffix);
  }
  fs.rmSync(snapshot, { recursive: true, force: true });
}

test('detects the database in a LEO home, a checkout and a direct folder', () => {
  const root = tempDir('leo-detect-');
  const home = path.join(root, 'home');
  createDb(path.join(home, 'data', 'leo.db'));
  const homeResult = detectSourceDatabase(home);
  assert.equal(homeResult.ok, true);
  assert.equal(homeResult.layout, 'leo-home');

  const checkout = path.join(root, 'checkout');
  createDb(path.join(checkout, '.leo', 'data', 'leo.db'));
  assert.equal(detectSourceDatabase(checkout).layout, 'checkout');

  const direct = path.join(root, 'direct');
  createDb(path.join(direct, 'leo.db'));
  assert.equal(detectSourceDatabase(direct).layout, 'direct');

  const empty = path.join(root, 'empty');
  fs.mkdirSync(empty);
  const missing = detectSourceDatabase(empty);
  assert.equal(missing.ok, false);
  assert.equal(missing.code, 'source-missing');

  assert.equal(detectSourceDatabase(path.join(root, 'nope')).code, 'folder-missing');
  assert.equal(detectSourceDatabase('').code, 'invalid-folder');
});

test('a LEO home layout wins when several candidates exist', () => {
  const folder = path.join(tempDir('leo-detect-multi-'), 'f');
  createDb(path.join(folder, 'data', 'leo.db'));
  createDb(path.join(folder, 'leo.db'));
  const result = detectSourceDatabase(folder);
  assert.equal(result.layout, 'leo-home');
  assert.equal(result.candidates.length, 2);
});

test('imports a source database with a verified backup of the current one', async () => {
  const root = tempDir('leo-import-ok-');
  const leoHome = path.join(root, 'leo-home');
  const targetDb = path.join(leoHome, 'data', 'leo.db');
  createDb(targetDb, { conversations: 2 });
  leaveWalBehind(targetDb);
  // The WAL holds one extra message: the backup must include it.
  assert.equal(countRows(targetDb), 3);

  const sourceDb = path.join(root, 'old-home', 'data', 'leo.db');
  createDb(sourceDb, { conversations: 5 });

  const result = await migrateDatabase({
    sourceDb,
    leoHome,
    now: () => new Date('2026-01-02T03:04:05.678Z'),
  });
  assert.equal(result.ok, true, result.reason);
  assert.equal(countRows(targetDb, 'messages'), 5);
  assert.equal(fs.existsSync(`${targetDb}-wal`), false, 'stale WAL removed');
  assert.equal(fs.existsSync(`${targetDb}-shm`), false, 'stale SHM removed');
  // Windows has no POSIX mode bits to assert.
  if (process.platform !== 'win32') assert.equal(fs.statSync(targetDb).mode & 0o777, 0o600);

  assert.ok(result.backupDir, 'backup directory reported');
  assert.match(path.basename(result.backupDir), /^2026-01-02T03-04-05-678Z/);
  const backupDb = path.join(result.backupDir, 'leo.db');
  assert.equal(countRows(backupDb, 'messages'), 3, 'backup captured WAL rows too');
  const manifest = JSON.parse(fs.readFileSync(path.join(result.backupDir, 'manifest.json'), 'utf8'));
  assert.equal(manifest.format, 1);
  assert.equal(manifest.reason, 'pre-import');
  assert.equal(manifest.sourceDatabase, targetDb, 'manifest names the database that was backed up');
  assert.equal(manifest.importSource, sourceDb, 'import source kept as separate provenance');
  assert.equal(manifest.sha256, await sha256File(backupDb));
  assert.deepEqual(manifest.integrityCheck, ['ok']);
  assert.equal(manifest.foreignKeyViolations, 0);
  assert.equal(manifest.tables.messages, 3);
  if (process.platform !== 'win32') {
    assert.equal(fs.statSync(path.join(result.backupDir, 'manifest.json')).mode & 0o777, 0o600);
  }
});

test('rejects a corrupt source and leaves the current database untouched', async () => {
  const root = tempDir('leo-import-corrupt-');
  const leoHome = path.join(root, 'leo-home');
  const targetDb = path.join(leoHome, 'data', 'leo.db');
  createDb(targetDb, { conversations: 2 });
  const before = await sha256File(targetDb);

  const badSource = path.join(root, 'old', 'data', 'leo.db');
  fs.mkdirSync(path.dirname(badSource), { recursive: true });
  fs.writeFileSync(badSource, 'this is not a sqlite database');

  const result = await migrateDatabase({ sourceDb: badSource, leoHome });
  assert.equal(result.ok, false);
  assert.equal(result.code, 'source-corrupt');
  assert.equal(await sha256File(targetDb), before);
  assert.equal(fs.existsSync(path.join(leoHome, 'backups')), false, 'no backup before source validation');
});

test('rejects a source with foreign key violations', async () => {
  const root = tempDir('leo-import-fk-');
  const leoHome = path.join(root, 'leo-home');
  createDb(path.join(leoHome, 'data', 'leo.db'), { conversations: 1 });
  const sourceDb = path.join(root, 'old', '.leo', 'data', 'leo.db');
  createDb(sourceDb, { conversations: 1, fkOrphan: true });

  const result = await migrateDatabase({ sourceDb, leoHome });
  assert.equal(result.ok, false);
  assert.equal(result.code, 'source-foreign-key');
});

test('refuses to import the database that is already in use', async () => {
  const leoHome = path.join(tempDir('leo-import-same-'), 'leo-home');
  const targetDb = path.join(leoHome, 'data', 'leo.db');
  createDb(targetDb, { conversations: 1 });
  const before = await sha256File(targetDb);

  const result = await migrateDatabase({ sourceDb: targetDb, leoHome });
  assert.equal(result.ok, false);
  assert.equal(result.code, 'same-path');
  assert.equal(await sha256File(targetDb), before);
});

test('a missing source is reported, not migrated', async () => {
  const leoHome = path.join(tempDir('leo-import-missing-'), 'leo-home');
  const result = await migrateDatabase({ sourceDb: path.join(leoHome, 'nope.db'), leoHome });
  assert.equal(result.ok, false);
  assert.equal(result.code, 'source-missing');
});

test('inspectDatabase rejects garbage and reports a real database', async () => {
  const root = tempDir('leo-inspect-');
  const garbage = path.join(root, 'garbage.db');
  fs.writeFileSync(garbage, 'nope');
  const bad = await inspectDatabase(garbage);
  assert.equal(bad.ok, false);

  const good = path.join(root, 'good.db');
  createDb(good, { conversations: 1 });
  const info = await inspectDatabase(good);
  assert.equal(info.ok, true);
  assert.deepEqual(info.integrity, ['ok']);
  assert.equal(info.tables.messages, 1);
});

test('a failed backup verification leaves no backup directory behind', async () => {
  const root = tempDir('leo-backup-fail-');
  const dbPath = path.join(root, 'data', 'leo.db');
  fs.mkdirSync(path.dirname(dbPath), { recursive: true });
  fs.writeFileSync(dbPath, 'not a database');
  const backupsRoot = path.join(root, 'backups');

  const result = await createVerifiedBackup({ dbPath, backupsRoot });
  assert.equal(result.ok, false);
  assert.ok(['backup-failed', 'backup-invalid'].includes(result.code), result.code);
  assert.equal(fs.existsSync(backupsRoot) && fs.readdirSync(backupsRoot).length > 0, false);
});

test('restores a verified backup after an import (documented recovery path)', async () => {
  const root = tempDir('leo-recover-');
  const leoHome = path.join(root, 'leo-home');
  const targetDb = path.join(leoHome, 'data', 'leo.db');
  createDb(targetDb, { conversations: 2 });
  const sourceDb = path.join(root, 'old', 'data', 'leo.db');
  createDb(sourceDb, { conversations: 5 });

  const imported = await migrateDatabase({ sourceDb, leoHome });
  assert.equal(imported.ok, true, imported.reason);
  assert.equal(countRows(targetDb), 5);

  const restored = await restoreBackup({ backupDir: imported.backupDir, leoHome });
  assert.equal(restored.ok, true, restored.reason);
  assert.equal(countRows(targetDb), 2, 'pre-import data is back');
});

test('recovery refuses a tampered or unverifiable backup', async () => {
  const root = tempDir('leo-recover-bad-');
  const leoHome = path.join(root, 'leo-home');
  const targetDb = path.join(leoHome, 'data', 'leo.db');
  createDb(targetDb, { conversations: 2 });
  const sourceDb = path.join(root, 'old', 'data', 'leo.db');
  createDb(sourceDb, { conversations: 5 });
  const imported = await migrateDatabase({ sourceDb, leoHome });
  assert.equal(imported.ok, true, imported.reason);

  // Corrupt the backup payload: restore must refuse and keep current data.
  fs.appendFileSync(path.join(imported.backupDir, 'leo.db'), 'tampered');
  const current = await sha256File(targetDb);
  const restored = await restoreBackup({ backupDir: imported.backupDir, leoHome });
  assert.equal(restored.ok, false);
  assert.ok(['backup-corrupt', 'backup-checksum'].includes(restored.code), restored.code);
  assert.equal(await sha256File(targetDb), current);

  // A backup without a manifest is refused too.
  const noManifest = path.join(root, 'no-manifest');
  fs.mkdirSync(noManifest, { recursive: true });
  createDb(path.join(noManifest, 'leo.db'), { conversations: 1 });
  const refused = await restoreBackup({ backupDir: noManifest, leoHome });
  assert.equal(refused.ok, false);
  assert.equal(refused.code, 'manifest-missing');
});
