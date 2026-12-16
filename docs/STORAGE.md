# Storage and recovery

## Update snapshots

Before applying an update, LEO copies SQLite through the backup API, checks
database integrity and, when compression is enabled, verifies that the compressed copy expands to the same
SHA-256 digest. Budget space for a complete database copy and its gzip archive
at the same time. A failed snapshot blocks the normal update. The snapshot
directory needs a filesystem supporting hard links for atomic publication.

The default remains **five uncompressed automatic snapshots**. Compression
and a shorter rotation window each require an explicit choice. The example
below enables both. The next successful snapshot will prune older managed
snapshots beyond the configured count.

Only timestamped updater files with a matching .leo-owner marker rotate.
Keep the marker beside its snapshot. Legacy copies and manually replaced
files are preserved even if their names match. Check `leo maintenance status`
for unmanaged copies and snapshots with SQLite sidecars. These consume space
outside the configured window. Review them individually. Keep a separate
backup off the host.

```yaml
storage:
  snapshot_keep: 2
  snapshot_compress: true
  disk_alerts: false
```

## Stage a restore

Choose a new path on a volume with room for the expanded file.

```sh
leo maintenance restore-snapshot 20261212T221125Z_a1b2c3d4.db.gz recovered.db
```

The command accepts standalone .db and .db.gz snapshots. It checks SQLite
integrity before publishing the new file. Existing destinations are refused.
The live database stays in place. For multi-file backups containing a WAL,
follow the archive's recovery instructions and preserve the matching filenames.
Verify the recovered data in isolation before planning a service cutover.
To rehearse the whole path offline on synthetic data, run the
[clean-host restore drill](RECOVERY_DRILL.md) (`scripts/rehearse_restore.py`).

## Disk and CPU

The dashboard reports available space on the database volume. Hover over
the disk reading for CPU use across the watchdog's latest sampling interval.
Compare samples during idle and busy periods. The first sample can be noisy.

Enable `storage.disk_alerts` for checks every five minutes in the inbound
process. Warnings log at 85%, 90% and 95%. With an enabled Telegram
`security.notify` destination they also use the existing operator channel
and normal gateway permissions. LEO_NO_NOTIFY suppresses messages.
Alerts rearm two percentage points below each threshold or on process restart.

## Service ownership and tests

Use one worker and one inbound owner per database. Under systemd, a duplicate
role exits with status 78. The shipped unit templates suppress retries for
that status and limit other rapid failures. Existing installed units require
a separate review to adopt these directives. Keep redundant units stopped.

Pytest retains failed-test directories for one run in the dedicated test
area. This setting does not sweep shared /tmp or arbitrary workspaces.
