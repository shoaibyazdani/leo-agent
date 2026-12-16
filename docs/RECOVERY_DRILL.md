# Clean-host restore drill

`scripts/rehearse_restore.py` rehearses a clean-host recovery without touching a
real installation. It builds a synthetic LEO home in a temporary directory,
takes a verified update snapshot of its SQLite database, stages that snapshot
into a **new** temporary home with the same function the maintenance CLI uses
(`leo maintenance restore-snapshot`), and compares the recovery point with what
came back.

It answers one question: *if this host disappeared, would the snapshot restore
into a working home with the same durable state?* It does not perform a real
recovery, migrate a production database, or prove anything about live services.

## Running it

Python 3.11+ and a checkout are enough. The drill itself uses the standard
library plus `leo.update.snapshot`; it does not need the agent runtime's
optional packages (missing ones are inventoried in the report, never installed).

```bash
python scripts/rehearse_restore.py           # readable summary
python scripts/rehearse_restore.py --json    # full machine-readable report
python scripts/rehearse_restore.py --keep    # keep the temporary tree
```

Exit status is `0` when every check passes and `1` when a check fails (the
failure names the check and the evidence). The drill writes only under one
fresh temporary directory, removed at the end unless `--keep` is set.

## What it builds

* **Synthetic home** (`fixture-home/`): a LEO-shaped directory with a database,
  workspace files, stored attachments and settings.
* **Synthetic database**: built from the shipped `SCHEMA` in `leo/db.py` (read
  with `ast`, so no runtime import is needed) and seeded with a conversation and
  messages, a completed task and checkpoint, an authored skill with two
  documents, two attachments, workspace manifest rows, an event and a kv
  marker.
* **Verified snapshot**: `leo.update.snapshot.snapshot_database` with
  compression enabled. It copies through the SQLite backup API and checks
  integrity before publishing. The drill additionally re-checks the snapshot.
* **Recovery point**: the snapshot is stamped two hours in the past so the
  report has a real recovery-point age, while the archive itself is fresh.
* **Workspace fixture**: `workspaces/demo/` files plus the attachment tree,
  hashed into the database's `kv` manifest before the snapshot.
* **Settings references**: a `leo.yaml` whose only credential entries are
  environment-variable *names* (`api_key_env: LEO_DRILL_MODEL_API_KEY`). The
  drill never resolves them and never reads the operator's environment or
  `~/.config/leo`.
* **Paused schedule**: one row with `status='paused'`, `enabled=0` and a
  `next_run_at` in the past, so it would be due if anything re-enabled it.
* **New temporary home** (`recovered-home/`): the restore destination. It does
  not exist when the restore starts.

## Checks

| Check | Evidence |
| --- | --- |
| Staged restore | `leo.update.snapshot.restore_snapshot` publishes a new file only after the SQLite header and integrity check pass |
| Existing destination refused | a second restore to the same path raises `ValueError` and the first file is untouched |
| Altered archives rejected | truncated gzip, bit-flipped gzip and gzip-of-non-SQLite are each refused; no destination file is published |
| Integrity | `PRAGMA integrity_check` is `ok` for the snapshot and the restored copy |
| Foreign keys | `PRAGMA foreign_key_check` returns zero rows for both |
| Row counts | per-table counts match snapshot vs restored vs the original fixture |
| Skill hashes | SHA-256 of every `skill_files.content` matches its stored digest, and the row digest matches the snapshot |
| Attachment hashes | size and SHA-256 of each stored file match the `attachments` row, and the row digest matches the snapshot |
| Workspace hashes | every file named in the restored `kv` manifest matches its recorded digest |
| Paused schedule | still `paused`, `enabled=0`, zero claims and zero completions after restore |
| Zero outbound actions | socket connects/sends, subprocesses and `os.system` are blocked and counted for the whole drill; the count is reported |
| Scheduler inert | `Scheduler.start_lease/tick/trigger/drain` are patched to fail; none is called and no scheduler thread exists |
| Timing | elapsed seconds and recovery-point age (from the snapshot stamp) are in the report |

## What is deliberately skipped

* **Live scheduler tick** - the drill is inert by design.
* **Production database migration** - the fixture comes from the shipped
  schema, not a production copy.
* **Multi-file WAL archive restore** - the drill uses one standalone verified
  snapshot. `docs/STORAGE.md` covers archives with a WAL.
* **Real provider or credential connectivity** - settings hold references only.
* **PTY/TUI and browser surfaces** - not part of durable-state recovery.

## Risks and limits

* Attachment and artifact rows store **absolute host paths**. The drill maps
  the recorded path from the fixture home to the recovered home; a real
  clean-host recovery must move the payload tree and remap or rewrite those
  paths.
* The snapshot covers **SQLite only**. Workspace, media and the private env file
  remain separate operator responsibilities (see `docs/STORAGE.md` and
  `docs/UPDATE.md`).
* The rows are synthetic and representative, not a production trace. Schema
  drift is caught only as far as the shipped `SCHEMA` changes.
* Outbound suppression is in-process (socket/subprocess hooks), not an OS-level
  network sandbox.
* Recovery-point age comes from the snapshot filename stamp; a renamed snapshot
  would misreport it.
* The drill proves the restore path, not the service cutover: starting LEO on
  the recovered home and verifying channels is still an operator step.

## Tests

```bash
.venv/bin/python -m pytest tests/test_rehearse_restore.py
```

The tests run the full drill in `tmp_path`, assert the report contract, check
that the outbound guard blocks and records an attempt, and validate that the
settings fixture is a real, loadable LEO config containing references only.
