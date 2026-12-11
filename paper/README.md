# M-CORE paper comparison

| Variant | Source | Status |
| --- | --- | --- |
| B | Mac `mcore-v093/app.before-restore` | Fee-aware engine tested locally. The snapshot loads successfully and matches the archived cycling trade engine. Exact provenance of every entry and scoring module for the historic run is unverified. |
| C | A clean checkout at the verified deployed paper-engine commit | Staging tested with v0.965 commit `bcce7d32f26049761db7f296357f0ce00fac6b12` from `gharalimasoud-bot/mcore`. Confirm the live commit and active revision before using it as C. |
| D | Current engine with the v0.93 ladder | Exit behavior after TP4 needs a decision. |

The Mac history database contains 151 trades and events through TP12. The archived unlimited-cycle source repeats 1.2R, 1.4R, 1.6R and 1.8R from a new reference after TP4 and a confirmed swing. Each target closes half the remaining quantity. The inspected v0.965 source uses eight fixed targets and closes the remainder at TP8. The verified v0.93 ladder therefore has no fixed TP5–TP8 multiples to substitute into the current engine.

## Fee calculations for B

Let E be the target reference, S the stop, P the target, f = 0.0008 per side and d = +1 for long or -1 for short. Values are per unit unless multiplied by quantity.

- Risk including both stop-scenario fees is R = abs(E − S) + f × (E + S).
- Gross favorable distance is d × (P − E).
- Net favorable distance is d × (P − E) − f × (E + P).
- To achieve net mR, solve for P = [E × (1 + d × f) + d × m × R] / (1 − d × f).

For later cycles, E is the confirmed swing candle close already used by the original engine. The formula sets a target relative to a hypothetical trade at that reference. It does not book a second entry fee. For actual net PnL, use the original fill price A and each exit fill price X. A closed quantity q realizes q × [d × (X − A) − f × (A + X)]. Partial fills allocate entry fees by the quantity closed. Mark-to-market PnL on the open quantity includes its share of the entry fee and an estimated exit fee. Closed trade PnL is the sum of exit events. The initial stop price defines planned risk. An actual stop fill uses the strategy’s original candle-close execution price.

## Local staging

B uses `paper/B/data/paper-b.sqlite3`. Install `paper/B/requirements.txt` in a dedicated environment and run `python -m unittest discover -s app/tests` from `paper/B`.

C stages committed source only into `paper/runs/C`. Verify the deployed commit and active strategy on the server, then supply the clean paper-engine checkout and verified commit to `paper/stage-c.sh`. With v0.965, install the staged requirements and, from the staged C directory, run `mkdir -p data` followed by `PYTHONPATH=. python scripts/init_v0965_paper.py data/mcore-v0962.db`. This offline initializer refuses to overwrite a database and verifies the empty account. C uses the deployed strategy’s fee and accounting code.

Use separate service working directories, database files and loopback ports when the trial is ready. Both engines consume public Toobit data. B uses REST and the inspected C uses REST plus WebSocket data. A common exchange is insufficient for the requested identical market input. Parallel trial launch requires a shared captured stream or feed adapter that supplies the same ordered market observations to all three strategies. No services were started, and the original Mac and deployed databases were excluded from staging.
