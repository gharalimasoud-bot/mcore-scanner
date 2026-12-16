# M-CORE v0.980 — paper release candidate

This branch is derived from paper/v0971; the previous branch and old server
runtime are untouched. The v0.980 entry point is app.v0980_api:app, NOT app.main.
The existing v0971 folder contains reusable source; new runtime is installed
to /opt/mcore-v0980. All exchange calls are public market-data calls only.

## Rules and architecture

- 50 saved Toobit crypto USDT-perpetual markets, validated against exchangeInfo.
  Exactly one public WebSocket (wholeRealTime and wholeBookTicker). No raw tick
  archive, kline websocket, order flow, depth, derivatives or whale engines.
- REST 15m/1h/4h/1d closed candle scheduler; incremental updates, max 240 candles
  per symbol/timeframe in the new cache. Previous candle archive untouched.
- Closed 1h BOS with existing displacement/OB rules and no repeated break;
  direction and OB scores >=60, combined >=100, 12h TTL, no historical entries.
  Direction weights remain those in v0.971 actual source; SMA 1h/4h/1d,
  structure 1h/4h, RSI and Elliott 1h/4h, liquidity and FRVP 1h.
- Subsequent 15m close inside OB; Main requires a fresh directional executable
  quote crossing. Lab additionally requires a subsequent confirmed internal
  15m pivot break and then a fresh quote beyond both break and OB boundary.
  Close beyond opposite OB edge, four retest candles, score drop or TTL
  invalidate setup. No forced closure of existing positions on slot changes.
- Independent Main/Lab 1000 USDT accounts, 5% marked equity margin, fixed 5x,
  hard cap four active trades per account, one per symbol, 50% reserved cap.
  BTC SMA alignment scaled to four slots: fully aligned 3/1 or 1/3;
  mixed/partial 2/2. This is a proposed mapping of the original 10-slot rule.
- Initial structural SL: confirmed 15m swing beyond OB when present, otherwise
  OB edge, 0.2 ATR15m buffer; preserve 0.5% min distance. Risk admission fraction
  supplied explicitly at install (0.15 proposed, not irrevocably selected).
  Emergency net liquidation loss 25% of original margin, includes realized
  partials and 0.08% fee each side. Gap/quote outage can exceed this cap.
- Structural targets: unswept confirmed 1h/4h pivots plus opposite OB candidates,
  nearest-first, merge levels within 0.1 ATR15m. Require 3 distinct levels and
  first target at least 1.5 net R; otherwise reject with reason. 50/25/25 of
  initial quantity, after TP1 fee-adjusted break-even, after TP2 confirmed
  15m structural trailing, TP3 exit remainder. No fixed-R fallback.
- Live bid/ask fills, no fictitious fill at crossed boundary; quote freshness
  threshold 5 seconds, block entries if candle/quote/clock readiness missing.
  Stale active marks retained; no trades reconstructed from historical candles.
- SQLite transactions persist setups, independent accounts, events, marks and
  hourly equity. Shared read-only six-tab dashboard, SSE at 500ms. No extra
  comparison engines or duplicate WebSockets. Original dashboard is not reused
  pixel-for-pixel; chart/manual-close/export features are not implemented here.

## Verification

Run from paper/v0971:
    python -m pip install -r requirements-v0980.txt pytest
    python -m pytest -q tests

Unit tests are included for setup timing, score gate, freshness, entry/exit,
partial sizing, emergency loss, state recovery, stale marks and capacity.
Live Toobit contract list, data coverage, timestamps, readiness, quote latency,
reverse proxy routing and real-time trading behavior require actual server
verification. Funding is not modeled yet; PNL is fee-aware but excludes funding.
No profit claims or backtest results. Target selection thresholds and four-slot
mapping are proposed design decisions, not proven optimal.

## Install after owner approves

On server, clone branch and verify an exact reviewed commit. Invoke:
    bash paper/deploy-v0980.sh EXACT_SHA 0.15

The script checks disk, inodes, archive integrity, M-EDGE stopped, fresh
installation paths, 50-market universe; stages venv and runs all tests before
touching old service state. Starts v0.980 with admission OFF, requires 45/50
healthy candle histories and fresh books, then restarts with paper admission
ON and repeats the readiness gate. Individual unhealthy symbols remain blocked.
Any cutover failure stops new service and restores prior known M-CORE service
state. No deletion, Ubuntu upgrade, reverse-proxy modification, real orders,
M-EDGE restart, or historical data migration. Existing nginx configuration must
route dashboard requests to localhost:8000; external routing remains a live test.

Manual rollback:
    bash paper/rollback-v0980.sh

If install fails before cutover, inspect existing staged files before retrying;
script intentionally refuses overwrite. Do not remove any preserved data to
retry. The deployment candidate is not considered verified until actual tests
and server readiness pass.
