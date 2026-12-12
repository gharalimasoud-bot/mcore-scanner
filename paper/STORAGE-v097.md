# Storage maintenance for v0.97

The sidecar targets the four account candle caches. Run it beside release
`034bf144f7c30c3d6457198de5c4c06ab6bae9c6`. The paper feed and dashboards do
not need to restart. The installer's default mode opens the databases read-only.

| Interval | Largest fixed trading or score read | Cache floor per symbol |
|---|---:|---:|
| 1m | 30 preceding candles during replay, plus any unprocessed bars | 2,880 |
| 5m | 1,000 for BOS, plus cursor-based setup replay | 1,200 |
| 15m | 1,000 for BOS confirmation context | 1,200 |
| 1h | 1,000 for BOS confirmation context | 1,200 |
| 4h | 200 for warmup and evaluation | 400 |
| 1d | 200 for warmup and evaluation | 400 |

All profiles can fetch 200 bars on first observation. Main and Labs A/B use
the same strategy module with different profile settings. Lab C also reads a
15/50/50 entry-readiness window (1m/5m/15m) and scans from setup creation or its
entry-review cursor. Both variants read 1m history from the setup start and
work through replay batches of up to 500. BTC admission can use its historical
50-bar SMA when another symbol enters.

The floor is a row count, including for sparse series. Runtime cursors, active
trades and pending setups can keep older rows and their preceding context.
Old charts may show less local candle history. The existing chart fallback
can request older bars from the venue. Previously saved orders, executions,
scores, balances, setups, trades and worker receipts are retained. The market
journal keeps its payloads, sequence, and digest chain for restart and replay.
Each cache already ignores a duplicate symbol/interval/open. The journal and
separate account caches have distinct recovery roles and keep their copies.

Every pass handles up to 256 rows in one series per cache. The sidecar sleeps
between databases, runs at reduced CPU and I/O priority, and skips SQLite
locks without waiting. In apply mode it attempts a passive checkpoint when a
WAL is between 16 and 64 MiB, at most once per five minutes. Oversized or pinned
WALs are logged for investigation. SQLite can reuse pages freed by pruning.
The sidecar does not run VACUUM, which can monopolize the writer and require
additional disk space.

Disk thresholds use Linux df's reserved-block calculation and emit warning
(75%) and critical (85%) messages to the system journal when a filesystem
crosses a threshold, returns below it, or starts above it. This release's
server already limits the system journal to 500 MiB, 50 MiB files, and 14 days,
with 5 GiB kept free. The OS already rotates syslog. No third-party alert
destination is configured.

## Rollout

1. Run `sudo bash paper/install-v097-storage.sh --audit` from the storage
   change checkout. Inspect `journalctl -u mcore-v097-storage -n 50` and the
   paper dashboards through at least one full audit sweep. Audit log counts
   show candidates sampled in bounded batches.
2. Before applying, verify recoverable SQLite online backups of all four
   current account databases. Keep the snapshots outside the active
   release and check each with `PRAGMA quick_check`. Range-pruned legacy
   candles may predate the market journal. Snapshot retention must cover
   the period in which these candles might be needed.
3. Run `sudo bash paper/install-v097-storage.sh --apply`. Watch the sidecar
   log and the feed's progress on all four accounts. Compare against
   pre-rollout queue/latency measurements during representative feed load.

To stop pruning immediately, run
`sudo systemctl disable --now mcore-v097-storage.service`. To keep disk
alerts and return to audit mode, remove
`/etc/systemd/system/mcore-v097-storage.service.d/apply.conf`, run
`sudo systemctl daemon-reload` and then
`sudo systemctl enable --now mcore-v097-storage.service`.
If candles need restoring, merge missing rows from the matching snapshots
into the corresponding account candle tables during a maintenance window.
Keep each current database and its receipts in place so post-backup trading
history survives.

## Independent dispatch and recovery

Main, Lab A, Lab B and Lab C consume the same journal in order, at their own pace.
The account's `observation_progress` row commits with the observation's strategy
writes. The separate `feed-progress.sqlite3` receipt is a compatibility mirror
and is repaired after a restart. The journal's `acknowledged` flag still means
all four have completed the observation, so lossless archiving retains every
observation a slow worker may need. Backups pin the journal and the four account
databases and verify each recovered receipt against that journal.

A stalled Lab does not block Main while the pending journal has capacity. At
100,000 pending observations or 512 MiB of pending payload, ingestion applies
backpressure. `--max-lag` sets the observation limit. Observations already
journaled remain available after restart. A public ticker can age out before
admission under the existing freshness gate.

For an in-place cutover, stop the legacy feed gracefully and verify every
legacy receipt matches the journal tail. Keep the existing account and journal
paths. Start the new dispatcher and backup implementation. To revert the
dispatch scheduling, restart the new dispatcher with `--synchronized`. It
waits for all four durable receipts after each append and uses the same account
state. Restart without the flag to re-enable independent dispatch.

## Paper execution latency

Run `python paper/shared/execution_latency.py --accounts ACCOUNT_ROOT --since-ns UNIX_NS`
to report event counts, sample counts, p95 and max by engine, Entry/TP/SL and
trigger type. Entry marks come from paper trade inserts. TP and SL marks come
from priced, realized strategy execution events. Historical trades and manual
closes outside the feed worker do not generate samples.

The measured phases are venue timestamp to local receipt, receipt to journal
admission, journal admission to worker start, worker start to the execution
write, and execution write to return from the durable SQLite commit. The queue
phase includes journal persistence. The venue timestamp for a clock-triggered
decision is the venue clock response that triggered the work. The separate
strategy timestamp records the simulated fill time, which can refer to an
earlier candle or tick. These are paper execution measurements. A missing
commit timing after a process crash is left unmeasured even when the execution
itself committed.
