# M-CORE paper comparison

| Variant | Source | Status |
| --- | --- | --- |
| B | Mac `mcore-v093/app.before-restore` | Fee-aware engine tested locally. The snapshot loads successfully and matches the archived cycling trade engine. Exact provenance of every entry and scoring module for the historic run is unverified. |
| C | A clean checkout at the verified deployed paper-engine commit | Staging tested with v0.965 commit `bcce7d32f26049761db7f296357f0ce00fac6b12` from `gharalimasoud-bot/mcore`. Confirm the live commit and active revision before using it as C. |
| D | The verified C commit plus the D patch and B's exact trade engine | Retains v0.965 entry rules and replaces exits with B's fee-aware swing cycles. |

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

Stage D with `paper/stage-d.sh` and initialize its separate database with the same offline initializer used for staged C. The staging script pins the deployed source commit and verifies B's trade-engine blob before installing it into D. The fixed v0.965 hypothetical TP2 check belongs to entry qualification and is retained in D. Once D enters, the B target ladder, conditional swing resets, close-only fill checks, partials and trailing rules apply. D records fee-adjusted realized R against the original trade's fee-adjusted risk and allocates entry fees to closed quantity as in B.

## Shared feed

`paper/shared/dispatch.py` starts three isolated paper consumers with distinct database paths. It takes `--capture` (JSONL) or `--live` (one public Toobit WebSocket and one REST scheduler), plus paths `--b`, `--c`, `--d`, and `--journal`. Use a fresh journal and fresh trial directories for a new comparison. The production M-CORE directory and database are excluded from trial startup.

The journal numbers and hashes every accepted observation and waits for matching acknowledgments from all three workers before delivering another. An interrupted or divergent checkpoint stops the comparison and retains evidence for review. A clean restart resumes from the shared checkpoint. Each strategy still interprets the feed according to its own rules. B consumes the same price and candle observations as C and D and makes its exit decisions from closed one-minute candles.

Run the shared input tests after staging C and D with `python -m pytest -q paper/shared/test_dispatch.py`. Use `--live --smoke-seconds 30` for a bounded live-feed check. The shared consumer changes market-data delivery, so the existing server service remains the reference for C while throughput, candle coverage and phase ordering are verified on the comparison service.
