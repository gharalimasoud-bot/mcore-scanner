# M-CORE Live Hybrid · execution locked

The current live/v0983 build uses the Demo Hybrid generator in demo984.
Only the credential-free observer is enabled. It cannot place orders,
even if the KILL marker is removed. No deposits, API responses, positions
or account credentials are published. Use Verify-Hybrid.command for a
one-time, read-only check over the configured SSH host. Do not send keys
through chat. The .command pins the server script by SHA-256.

## Running components

* build_live.py creates the same app modules as Demo and a SHA-256 manifest.
  The service compares the local and deployed Demo modules every minute.
  The generated admission preview uses Demo's gates with independent equity
  and active positions. Rejections are side-effect free.
* hybrid/observer.py reads committed Demo attempts in read-only transactions.
  The dashboard reports Demo observations explicitly. It compares the first
  routing decision against sampled contract ticks. A subsequent taker fill
  without an archived retry book can only be checked for time and price
  limits. Dashboard counts do not represent exchange fills.
* hybrid/bridge.py, router.py, wire.py and protection.py implement offline
  decisions and V2 order, lookup, cancellation and amendment preparation.
  No mutation transport or live private stream is connected. Nothing in
  the running service can dispatch prepared requests. The OS isolates
  its network, restricts socket families and keeps both engine stores read-only.
* hybrid/account.py checks an explicit set of private GET endpoints.
  The verification process exits after one run. The capital basis is the
  entire USDT futures wallet plus isolated unrealized PNL. Settled deposits,
  withdrawals, funding and realized PNL already reflected in that wallet
  are never added again. No Spot or Demo balance is used. Size for each
  order is bounded by 5% equity at 5x, available margin, fees and a 50%
  portfolio margin ceiling. No size increase to satisfy a minimum is allowed.
  Nonrepresentable TP ladders block the draft. Actual positions may diverge
  from Demo through lot sizing, fees, liquidity, rejections and partial fills.

## Build and verification

Run from live983 on the Live branch with the engine dependencies installed.
Use a fresh output directory and keep test databases outside production.

```sh
out=$(mktemp -d)
python3 -B build_live.py "$out/build"
cp ../demo984/{checks.py,parity_checks.py,shadow.py,shadow_checks.py} "$out/"
cp -R ../paper/v0971/tests "$out/"
cd "$out/build"
export MCORE_NATIVE_HOURLY=1 MCORE_NATIVE_ADMISSION=1 MCORE_TARGET_ENGINE=C2 OPENBLAS_NUM_THREADS=1
export PYTHONPATH=$PWD:$PWD/..:$PWD/../tests
python3 -B ../checks.py
python3 -B -m pytest -q test_hybrid.py ../parity_checks.py ../shadow_checks.py ../tests/test_post_tp_stop.py
python3 -B public_check.py
python3 -B -c "from pathlib import Path; import public_check; public_check.snapshot(Path('ticks.json'))"
```

Install the generated app, admission.py, strategy.json, ticks.json and
hybrid runtime Python modules under /opt/mcore-live983/hybrid with an
empty data directory owned by root. The unit comes from hybrid/.
Only the status directory needs service write access. Verify the KILL
marker, deployed manifest, read-only mounts and fresh status before
publishing generated paper.html. Preserve other dashboard changes.
The root-level legacy install and publish scripts are obsolete.

For a manual historical check on the server, run audit_plans.py from the
generated directory with the same environment. It uses public market
metadata and reads up to 20 recent Hybrid activations. It verifies the
initial plan at each archived entry price and tests how many initial
partial exits can be represented at each hypothetical equity. It cannot
establish actual liquidity, fees, capital requirements or future fills.

## Required before any real execution

Obtain explicit owner approval separately. Verify private scopes, IP
allowlist, transfer and withdrawal restrictions, position mode, fee and
rebate signs, leverage, account identity and quantity units. Review the
independent quote and signal feed, persistent live ledger, rate limits,
private stream, reconnection and broker wiring. Bind actual fill fees
to position projections and validate trigger behavior. Confirm stop
effectiveness and remaining available closing size with exchange evidence,
including simultaneous TP, SL, partial fills and restart. An accepted
entry alone never proves protection. Reconcile cancellations and replacement
IDs before any retry. Test end to end under separate approval before
unattended use. Funding the account cannot enable this build.

## Historical implementation (retained for rollback)

The following notes describe the superseded fixed-capital shadow deployment.
Its scripts, configuration and installation steps do not apply to Hybrid.

### M-CORE v0.983 legacy shadow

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
