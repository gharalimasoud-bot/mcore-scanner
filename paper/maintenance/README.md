# Paper v0.971 storage maintenance

Install with `sudo bash paper/maintenance/install.sh` on the existing paper host. The sidecar never restarts either paper service or changes the application. Enabled persistent schedules use UTC.

| Operation | Schedule |
|---|---|
| Verified SQLite online backup | 00:17, 06:17, 12:17, 18:17 |
| Disk monitor | Every hour at :37 |
| Temporary cleanup, restore test and SQLite checks | Daily at 03:47 |

The backup writer takes a paced SQLite online snapshot and publishes it only after Zstandard decompression, SHA-256 verification, SQLite integrity and foreign-key checks, and validation of the recovered ledger row counts. The daily job restores the latest rotating backup to a temporary file and repeats the checks. The hourly monitor retains 14 days of measurements. Review high usage with `journalctl -u 'mcore-v0971-storage@*'`. At 90% utilization or insufficient free space, optional new backups are deferred while verified copies are retained.

Strategy deployment procedures should create their before-change rollback through the same writer. Pass the deployment's application tar archive to `sudo nice -n 19 ionice -c 3 python3 /opt/mcore-v0971-maintenance/storage.py rollback --application /path/to/release.tar` and use the emitted directory. Run this step before changing files or migrating data. Add `--pin` if appropriate. Create a `PROTECTED` or `PINNED` marker inside a managed backup to exempt it from rotation. Unmanaged legacy backups and `/var/backups/mcore-v0971-reweight.M6taR8` are outside the rotation scope. For an offline restore, verify manifest checksums, decompress to a separate file, run integrity and foreign-key checks, and check current execution history before replacing any live files.

Timers and ad hoc backup creation share one lock. Rotation retains four rotating and two strategy rollback bundles, plus pinned and protected sets. It re-verifies the retained sets before removing any older bundles. At disk pressure, automatic cleanup only touches eligible temporary artifacts and managed rotation. The active engine retains its existing signal TTL and candle retention. No supported operation changes trade rows, equity snapshots, fees, evaluation storage or candle data.

The database check uses a nonwaiting passive WAL checkpoint. Incremental vacuum is available only for an incremental-vacuum database with the engine inactive. Full vacuum is deferred for a separately planned offline operation when the free-page estimate justifies it. The installer configures compressed bounded journal storage on the next journal reload. The host's existing logrotate handles nginx and system logs.

To register an existing verified v0.971 lifecycle or Recovery Mode bundle, run the storage writer with `adopt --source /var/backups/<bundle>`. It independently restores and validates the data, uses hard links for the existing verified objects, and retains the original directory as a historical copy. The initial legacy-archive operation compares all source files against each compressed archive before removing unpacked copies. The archives are kept outside managed rotation for research and rollback evidence.
