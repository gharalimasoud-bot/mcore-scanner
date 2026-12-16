# M-CORE v0.980 — development stage, NOT deployable

Paper only. v0.971 remains intact. Do not start the old app on this branch
assuming it is v0.980.

Implemented in this commit: pure strategy primitives reusing verified source
interfaces, closed 1h BOS / OB, 15m retest, separate Main and Lab entry rules,
quote freshness, structural initial stop, structural target candidates, fee-aware
admission and partial exit logic. Tests are supplied, not executed here.

Pending: wire v0.980 into the shared feed, candle scheduler (15m, 1h, 4h, 1d),
score engine, persisted setup/position/event state and independent paper ledgers;
50-market universe selection, existing dashboard adapters and minimal Lab table;
integration tests, restart/idempotency and stale-feed verification; installation
and rollback scripts. No server deployment until these pass.

Explicit proposal choices: 5-second quote freshness, quote-executable paper fill,
15m ATR 0.2 buffer, unswept confirmed 1h/4h pivots plus opposing OB targets,
0.1 ATR target clustering, require three structural levels with first >= 1.5 net R,
50/25/25 partials and 15m swing trail after TP2. No fixed-R fallback.
Lab enters at a fresh executable quote after a confirmed 15m internal pivot
break, beyond the OB boundary. The risk admission fraction must be explicitly
configured; 0.15 proposed, hard loss 0.25 retained. Four positions per account.
BTC dynamic allocation for four slots and final direction timeframe mapping
remain to be integrated and verified. Fees model excludes funding/slippage
beyond executable bid/ask; funding ledger must be addressed before deployment.

Tests (from paper/v0971, after installing requirements):
    python -m unittest tests.test_v0980

Server preflight: verify df -h / and df -i /; retain /var/lib/candle-archive;
verify M-EDGE units and timers stopped. Preserve old runtime and DB. New runtime
must use independent path /opt/mcore-v0980 and independent DB. Never start real
orders. Deployment blocked until runtime is integrated and tests pass.
