# M-CORE v0.97 paper

| Account | Entry strategy | Fee-aware swing targets |
| --- | --- | --- |
| Main | M-CORE v0.965 at `bcce7d32f26049761db7f296357f0ce00fac6b12` with direction ≥65 and OB ≥65 | 1.4R, 1.8R, 2.2R, 2.6R |
| Lab A | Comparison B with direction ≥65 and OB >60 | 1.4R, 1.8R, 2.2R, 2.6R |
| Lab B | Comparison B with direction ≥70 and OB >65 | 1.4R, 1.8R, 2.2R, 2.6R |
| Lab C | Comparison B with direction ≥70 and OB >60 | 1.4R, 1.8R, 2.2R, 2.6R |

Comparison B is pinned at `735c261085ac66038215e588a98ca8d1c767aaae`. Its initial OB check, startup cleanup, retest quality check, and activation all reject scores equal to the OB threshold. The direction check accepts equality and uses the matching setup side's exact-source evaluation. Main keeps the v0.965 5m RSI momentum requirement. Main and Lab C share the corrective v0.97 entry, protection and cycling rules. Each target closes half the remaining quantity. See [the corrective release notes](CORRECTIVE-v097.md) for the entry and exit sequence.

## Admission

Each account starts at 1,000 USDT and sizes the proposed margin at 5% of its marked equity with 10× leverage. The entry transaction checks all active positions, including positions that have taken partial profits. Their original reserved margins plus the new reservation must fit within 50% of current equity. An equity drop or a slot change can block further entries. Existing positions continue through their own exit rules.

The BTC SMA50 check uses the latest 50 contiguous closed candles per timeframe. An unsupported 5m direction allocates 5/5. Exactly one confirming higher timeframe allocates 6/4. Full alignment gives 8/2 when the absolute 5m SMA distance is within 0.01%–4%, inclusive, and 7/3 otherwise. The larger side follows the aligned BTC direction. The 5m distance uses a causal tick up to 30 seconds old and falls back to the latest closed 5m price.

## Verification and release

Run `paper/verify-v097.sh MCORE_CHECKOUT EMPTY_TEMP_DIR PYTHON` with the dependencies from both account source trees and pytest. The runner stages the pinned sources, exercises each strategy suite and checks the four-worker capture, checkpoints, and UI APIs. The shared feed has a single public WebSocket and REST scheduler. Each worker writes to its own account database and acknowledges the same journal sequence. Divergent receipts stop dispatch.

On Linux, `paper/deploy-v097.sh RELEASE_SHA` checks the existing systemd deployment and pins the fetched GitHub branch. It runs the tests, initializes four empty databases, then switches services. It checks all four accounts and the shared live feed before moving the legacy databases, receipt files and SQLite sidecars to a root-only archive under `/var/backups/mcore`. The archive includes old trade and setup history. The deployed databases begin with no old records, and Git history is preserved. The system-wide systemd journal is retained.
