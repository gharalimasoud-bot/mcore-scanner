# Native v0.980 migration — not ready for deployment

Owner correction: preserve the actual v0.971 M-CORE architecture and visual
dashboard. Do not deploy the custom v0980_api/runtime/HTML from paper/v0980.

Baseline: a99d48096e16fbcc8a24f8f0975e0ff901eeef64.
The original dashboard index.html, chart assets, API paths and response
contracts, DB schema, data engine, account service and quote display service
are the starting point. Keep the existing Overview, Watchlist, Signals,
Active, History, chart, equity timeline, manual close and CSV export.
Only change timeframe labels and requested strategy-related fields; add the
requested Lab comparison using the existing visual system.

This first commit adds a native hourly OB builder to the original strategy
module. It is not wired to live trading yet. The active server is unchanged.

Required next integration: use the existing candle scheduler, evaluator,
cursor/transaction layer and paper ledger; change setup scan to closed 1h,
confirmation to subsequent 15m close inside OB; preserve causal live crossing,
structural protection, targets and all approved account rules. Add Lab in
the original layout with separate state; preserve original API contracts.
Do not globally replace 5m/1m strings since API names, schema fields, chart
options and legacy migration paths have distinct roles. Test old and new
paths, compare screenshots and verify the actual served UI before cutover.
No real orders and no deletion of existing candle archives or paper history.

## Implementation checkpoint

Native mode now uses the original evaluator, candle repository, DataEngine,
ob_setups/v093_trades/v093_trade_events ledger, Trade class and original
app.main routes. Dashboard and chart files remain byte-for-byte identical.
Native 1h score sources, 15m confirmation/cursor and MSS evidence are wired.
Native structural plan and quote-based exit processing are implemented.
The original market universe can be read from MCORE_MARKETS_FILE (50 symbols).
Native admission is intentionally hard disabled; do NOT deploy this checkpoint.
A separate Lab account and original-layout Lab tab, native UI labels, chart
timeframe behavior, performance testing, deployment/rollback and integration
verification still require completion. The native CI workflow has been added;
results must be checked, not assumed.
