# C2 dynamic paper exits

Native C2 uses a rolling window of three pending targets. Every fill opens a new slot. There is no lifetime limit on target count or ATR distance. Previously published targets stay fixed during discovery. Recompute the evidence on each 15m close and refill after a fill using only closed candles. If no eligible price exists, keep the residual position under stop protection and retry on new closed evidence.

For one-based target n use at least (n + 1) hourly ATR from entry and at least one current hourly ATR from the preceding target. The dynamic structural score floors are 55, 50, 60 and net RR floors are 1, 1.5, 2 including fees. Reuse the third score band and RR floor after TP3. Try confirmed wave extensions (1, 1.272, 1.618), then structural levels, then the nearest feasible positive volatility price. The legacy selector without dynamic context remains available for historical replay.

## Barriers and execution

Only at entry, apply the C2 first-target path check including 0.05 ATR clearance and the existing structural front-run convention. Strong evidence includes the combined range extreme, unswept prior day or complete week extreme, opposing hourly or four-hour OB, equal levels on those timeframes and external swings (strength 12 or 15 respectively). From TP2 onwards a barrier changes the partial exit at the preceding target. Close 75% of remaining quantity if the barrier is strictly between the two known prices, otherwise 50%. The last known target also leaves a residual. Use executable bid for longs and ask for shorts. Discovery never fills orders.

At TP1 tighten to fee-adjusted break-even. Keep it at TP2. At TPn for n >= 3, search the open price interval from TP(n-3) to TP(n-2), with TP0 representing entry. Use the newest confirmed post-entry 15m low for longs or high for shorts, falling back to the first boundary. Tighten only. Existing confirmed 15m breaches and immediate hard loss take priority.

## Migration and restart

The worker also replaces the unfilled suffix once for explicitly flagged projected-first upgrades. It requires a fresh quote and three valid new targets. Normal refreshes lock the published suffix. Legacy migration applies to positions without a dynamic policy. It waits for fresh executable evidence, checks original risk and locks executed prices and methods. It replaces only the pending suffix and records DYNAMIC_TARGETS_UPDATED in the same transaction as the policy and both price lists. Preserve an active pending TP1 even if a new barrier forms. If the previous barrier migration removed it, restore its audited price and method only while ahead of the fresh executable mark. The original TP1 may predate the two-ATR rule. New targets still use the current floors. A quote at or before publication cannot fill newly published slots. Existing fills, quantity, fees, realized PNL and stop protection survive. Do not run the historical hybrid_migration standalone command for this version.

## Net half-R protection

Before TP1, a valid executable quote with net liquidation PNL at least half the original fee-inclusive risk tightens the stop to fee-adjusted break-even rounded to the protected side. This neither fills a target nor releases a slot. The existing strict 15-minute close breach and next executable quote still govern normal stop exits. The immediate hard-loss limit remains in force.

The one-time offline half_r_replay migration keeps recorded entries and sizes. It requires a matching lab start and closed candles. It uses pre-entry tick precision and one adverse tick on candle extrema and next opens, so reconstructed stops and fills are estimates. Original rows and equity snapshots are archived in half_r_replay_v1 and half_r_original_snapshots. Historical UTC buckets use end-of-hour 15-minute closes with fees. Live equity uses executable quotes. Back up the DB and lab file with the worker stopped before applying.
