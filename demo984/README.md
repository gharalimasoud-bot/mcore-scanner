# M-CORE Demo v0.984

Internal simulation only. The standalone service mcore-sim984 listens on 127.0.0.1 port 8194. It has no exchange keys, authenticated trading transport or publication service. Nginx forwards GET requests under /demo/. Both headers switch portfolios with a full navigation. Paper receives only a static header change. Demo has its own simulation.db, engine cursor, score evaluations, order blocks, trades, Lab, release marker and equity snapshots. It starts flat with 1,000 USDT, 5% compounded margin, 5x leverage, the native directional slot policy and a 50% aggregate margin cap.

## Deployment and recovery

Install-Demo.command is for the initial deployment against the pinned production source. It uses the SSH host key, verifies the live lock and baseline page, tests a disposable build and installs committed files. Only public closed candle rows seed the fresh database. Demo subscribes independently to market quotes. A separate low-privilege mcore-public984 service publishes the last four closed bars from each timeframe in a read-only public cache. It uses no network. Demo waits up to 90 seconds for a fresh cache to catch up, then may fetch missing bars at reduced request frequency. The observer never reads Paper signals or positions. The engine starts with the first hourly setups confirmed after boot.

The installer compares and backs up the Paper page and site before publishing. update.sh is for an existing installation and expects an extracted git archive of demo984, paper/v0971/app and live983/sizing.py in a fresh staging directory. It verifies a separate SQLite backup first. For rollback, compare current files with the deployed versions, restore the previous dashboard and site from the deployment backup, validate Nginx and reload it. Stop and disable mcore-sim984 and stop mcore-public984. Keep the simulation ledger. Do not restore an older Paper database for a UI change.

## Simulation assumptions

A crossing first runs Paper admission on the executable quote (including breadth, slots, score, margin, plan, tick grid and opening risk). Preview returns before recording any fill or retiring an OB. Only an admitted crossing can start hybrid execution. At a one-tick spread, take the executable Paper-side quote immediately. Otherwise rest one tick from that quote inside the spread. After 750 ms a fresh executable quote still beyond the entry edge and at most one tick worse than the original quote may replace the unfilled maker attempt as taker. Simulated taker entries assume top-of-book size and use the normal contract grid. A confirmed candidate reruns admission on the observed fill price and quantity without requiring another crossing. Accounts are independent, so exposure, funding, entry prices, net fees and later decisions can differ. Run parity_checks.py via pytest from a disposable build with the build and paper/v0971/tests on PYTHONPATH and native C2 enabled. The initial order must meet the venue minimum and contract grid after sizing downward. The queue uses the earliest eligible observed public depth snapshot after the greater of 350 ms or feed delay plus half the latest measured round trip (stream heartbeat preferred, HTTP fallback). This models outbound latency without claiming an actual order acknowledgement. Up to 12 confirmed or pending markets share a separate public depth/trade stream with bounded memory. Pending orders retain REST coverage. Process only evidence through the current book event, using WS trade IDs and preferring WS over REST at matching timestamps. The existing five-second freshness checks and 15-second lifetime apply. The Demo dashboard shows the last 20 attempts with delay, queue timing, source and outcome. Pre-upgrade reasons are unavailable. A post-only rejection cancels the passive leg. The bounded fallback remains eligible. For a passive fill we require later aggressive prints strictly through the limit, plus an executable quote through the limit. The attempt expires after 15 seconds or an invalid setup window. Only the displayed size at the limit joins the FIFO estimate. Trades at the limit reduce this estimate without certifying a fill. A later aggressive trade strictly beyond the level clears the queue. Only the volume beyond that level is used to size a possible fill, with fresh opposite-quote confirmation within five seconds. The initial queue is never deducted twice. Each new attempt records its limit, queue and confirmation evidence in demo_match. Each pending attempt accepts late prints within the original freshness window after queue registration. It tracks WS trade IDs and pins each millisecond to its first observed source (WS preferred within a batch). REST timestamps are consumed once. The tracking rows are cleared when the attempt leaves pending. Volume that cannot be observed is not inferred. The first eligible partial fill opens a protected position and cancels the rest. The minimum applies to the submitted size. These are conservative estimates, not actual queue priority or measured exchange execution times.

Demo stores reduce-only TP intents on entry, replaces changed levels, retires completed targets and restages active trades on startup. A fresh passive depth snapshot after 350 ms establishes the queue. At the strategy's executable TP quote, only fresh aggressive volume through the limit or at the limit beyond measured FIFO size earns maker fees. The remainder executes immediately at the target with taker fees. The existing dynamic fraction is resolved at execution with each 50% or 75% cut rounded down to the lot grid. Conditional stops cannot join the passive queue before activation. With no wait allowed their entire remaining quantity exits as taker on the triggering quote. No real orders are sent. No initial position is rejected for future splits. If a fraction would be below one step it is not filled. Residual size stays subject to stops. The protective full-close model sweeps up to 20 levels when fresh matching depth is sufficient. Otherwise it uses the executable quote and increments missing depth. This model cannot prove real acceptance of below-minimum closing quantities or reservations. Slippage is included in execution prices. Do not subtract it twice.

Maker and taker rates are estimates from the public VIP 0 schedule. Planning uses original thresholds. The break-even rule accounts for the simulated entry route and taker protection. Check-Fees.command runs a separate, one-time, hash-verified read-only helper via SSH with hidden prompts and no credential storage. Historical BTC fills give effective fee evidence only. They do not automatically change the simulator. The costs banner reports gross and net realized results, paid fees, signed funding, depth slippage and entry attempt statistics. Net includes funding. Drawdown uses the equity snapshot series.

The historical funding endpoint supplies settlement timestamps and rates. A settlement-minute mark open approximates the settlement price. Exposure uses the opening quantity less prior exits. Each trade and settlement time posts once, with delayed reconciliation and overlapping history. A late update does not replay prior decisions. No claim of liquidation or margin-engine parity.

## Tests

From the repository root run python3 demo984/build.py trial and then run python3 ../demo984/checks.py from inside the new trial directory using the production dependencies. Run replay.py with unpaginated history, active and contract JSON arguments for an illustrative capacity study. That tool scales prior Paper results using a hard simultaneous position cap. It does not generate Demo fills or reproduce dynamic capacity, and it never imports trades into Demo.


## Forward comparison

Deploy shadow.py in /opt/mcore-sim984 next to app, install mcore-shadow984.service in /etc/systemd/system and enable it after the hybrid Demo has initialized. The sidecar reads both databases in query-only mode, writes its own samples and epoch in /var/lib/mcore-shadow984/study.db and atomically publishes summary.json. The Demo API serves /api/demo-shadow. The study has its own public feed and resource limits. Stop the sidecar independently to pause sampling. Gaps without usable evidence are unknown.

A uses the old passive top for 15 seconds. B moves one tick from the executable side for 15 seconds. C extends B to 30 seconds. D allows four bounded improvements with at least 1.5 seconds between changes and a new queue delay, within 15 seconds. E assumes the immediate Paper quote. Each Paper trade starts one comparison. Passive models require depth and a later aggressive trade and opposite depth quote through the order. The original book comes from the same-timestamp Demo admission or a matching recent public book. Models share the Paper notional before lot rounding. The observation ends at first Paper exit, setup expiry or window change. This comparison uses public WS evidence, so A is an approximation of the old engine. Closed net uses recorded Paper exit prices and fractions with estimated taker exit fees and excludes funding. The study does not manage five independent portfolios. Main Demo exit comparisons use actual final timestamps and TP counts. Run shadow_checks.py alongside parity_checks.py with demo984 on PYTHONPATH.

## Shared scanner deployment

The production entry point is shared_demo:app. The standalone scanner in
app.main remains available for isolated regression tests. Use build.py
to generate release and run apply_shared.sh from demo984 after backing
up the Demo database. The legacy initial installer and update script
predate this integration. Do not use them to update a running installation.

mcore-input984 runs without networking. It opens the Paper SQLite database
using mode=ro and query_only, publishes pending setups and recent closed
candles in /run/mcore-input984, and never reads the Paper position ledger.
The Demo reader validates timestamps, merges pending opportunities, and
preserves the independent retirement journal and active positions. Orders
already pending in Demo may use their remaining 15-second decision window.
The Watchlist and Signals endpoints report the common opportunity set.
No missed entry is synthesized. The two portfolios can consume a signal
at different times. Each portfolio uses its own live quotes and risk checks.

The feed checks setups every second. Changed bars are republished in
bounded windows of 64 fifteen-minute bars and 24 bars per higher interval.
Check continuity separately after outages longer than those windows.
The dashboard includes a stale-input warning. A missing heartbeat or late
candle disables new entries and leaves the exit worker running. Market
metadata refresh uses its own HTTP client. An exhausted verification pool
is replaced without submitting old price requests again.

Run check_shared.py only on a disposable copy of the Demo DB with the
generated release on PYTHONPATH. verify_sync.py compares the deployed
loopback endpoints by setup ID, scores, prices, timestamps and status.
