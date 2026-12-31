# Entry confirmation shadow

Standalone observer for Paper and Demo. The service reads SQLite in read-only
mode and stores separate decisions and atomic JSON summaries under
/var/lib/mcore-shadow-entry. Read paper.json and demo.json on the host.
Start and asof are Unix milliseconds. The first successful snapshot fixes the
forward cutoff independently for each source, including across restarts.

Skip the recorded entry only if the signed distance of the last closed 15m
close from the exit edge divided by OB width is below 0.15 and fewer than
180 seconds have elapsed since the setup's recorded inside confirmation.
Outside on the breakout side gives negative depth. Missing evidence is excluded
from both arms. Decisions are frozen by trade ID. Use a fresh state directory
if a source is reset or rebuilt.

Matched PNL uses ledger realized values plus remaining quantity marked at
executable side with the native 0.08% liquidation estimate. No replacement
entries, compounding, hypothetical slippage, or delayed re-entry. Closed delta
excludes open trades. History remains marked as positions evolve. Only forward
trades can provide new evidence. No automatic promotion or trading actions.

Run python3 -B -m unittest from this directory. Install the worker in
/opt/mcore-shadow-entry and the unit under /etc/systemd/system.
