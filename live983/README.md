# M-CORE v0.983 • locked shadow build

Production runs only shadow.py. It has no authenticated client, receives no credentials, and restricts GET requests to public quote, metadata and time routes. There is no activation flag or order transmitter. The KILL marker is under /etc/mcore-live983. Deleting it causes a dashboard error and blocks key provisioning. It cannot arm trading.

## Evidence and limits

The observer opens the native database with mode=ro and query_only. It observes new committed Paper entries after process start, including the native setup, score, breadth and capacity decisions. This excludes setups blocked by Paper and cannot recreate an independent Live signal stream. A restart ignores historical signals and marks pending simulations cancelled. A filled shadow sample reserves capacity until Paper closes or this process restarts. It is an entry study, not a portfolio backtest.

Only a nonmarketable unchanged strategy price can rest. The observer imposes 350 ms minimum delay, a 5 s freshness bound and a provisional 15 s maximum observation window. It cancels if Paper closes or reaches a target. These observation settings do not change Paper and are not an approved live TTL. The queue includes displayed depth at and ahead of the order. The model discounts ambiguous quantity units, ignores cancellations ahead and counts only later opposite aggressive volume strictly through the price. It stops at first fill and cancels any remainder. The alternative baseline consumes immediate public book depth. It reports gross advantages on paired filled quantity only. No private commission data is assumed.

The public status JSON contains shadow aggregates and the last ten observed markets and reasons. It has no controls or account balances. Exchange panels stay unavailable. The private observer database and eligibility.csv remain on the host. The service runs as mcore-shadow983, starts manually and is not enabled at boot.

## Eligibility

The table uses sampled public prices. entryN applies equity N, 5% margin, 5x leverage and first-tier limits. Contracts times contractMultiplier equals underlying quantity. Both the underlying step and contract increment must be satisfied. three50N and three75N test exact residual sizing through three consecutive equal fractions of remaining size at a constant price, respectively one eighth and one sixty-fourth left. Smallest capital columns are lower bounds at the sampled mark. They do not prove that every higher equity rounds to a valid split. The full column stays unverified because the strategy rolls its three-target window indefinitely and private account and native close semantics are unverified.

## Offline work

Run python3 -B -m unittest here. Regenerate parity.py with python3 extract.py after checking the Paper source revision. adapter.py and safety.py are offline components, including client identifiers, intent persistence, fill accounting, protection decisions, fee-aware breakeven, exact native stop confirmation and a stream recovery model. No real WebSocket subscriber or private execution loop is connected. Verify role-specific commission and rebate signs before relying on actual settlement reports. Confirm independent reduce-only behavior including simultaneous stop and TP, conditional amendments, trigger sources, reservation of close quantity, fees, precision, manual positions, expired setups, and restart reconciliation before considering approval. A price-triggered native stop at a candle-confirmed strategy level would change the strategy. Do not equate the two.

Configure-Live.command uses hidden prompts, pinned remote code and strict SSH host verification. Default is one-time read-only verification. SAVE explicitly requests encrypted storage with a host-bound systemd key, root access only. It queries permissions, USDT balance availability and a limited BTC fill sample. Historical effective commissions are not guaranteed current rates. No encrypted file is loaded by the observer. Verify exchange-side IP restrictions, disabled transfers and withdrawals separately. Do not publish private outputs.

## Rollback of this deployment

Stop mcore-live983, keep KILL in place, and compare the current site and dashboard against the deployment before restoring anything. Restore the saved index.html and Nginx site from the deployment backup if unchanged since deployment, then check nginx -t and reload Nginx. Preserve all newer Paper transactions. Do not restore the Paper database for a UI rollback. The scripts install.sh and publish.sh are specific to the initial host installation. The public page is tracked in paper/v0971/app/web/index.html. The server copy of index.html used by publish.sh comes from that tracked file.
