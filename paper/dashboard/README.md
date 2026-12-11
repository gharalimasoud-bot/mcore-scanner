# M-CORE paper comparison dashboard

The dashboard uses the isolated B, C and D SQLite files and the existing shared market journal. It does not import the strategy engines. SQLite connections use `mode=ro` and `PRAGMA query_only=ON`. Run with:

```sh
python3 paper/dashboard/server.py --root /path/to/isolated/paper-run --port 8013
```

The HTTP service binds to loopback and expects HTTPS termination at the M-CORE proxy. It exposes `/comparison/`, the dashboard assets, `/comparison/api/state`, and paginated `/comparison/api/history`. A single sampler refreshes every six seconds for all clients. Market reads use the acknowledged sequence watermark. History is paginated, JSON is compressed when requested, conditional GETs are supported, and older curve points are sampled to keep the live response bounded.

## Accounting displayed

- Gross realized PnL uses actual exit prices and quantities. B supplies price, cumulative closed quantity and net results through its trade events. C and D supply the execution ledger. The dashboard reconciles B's inferred fills against its stored net result.
- Net realized PnL deducts the commission on allocations of entry quantity already closed and the fees on executed exits.
- Total fees count booked or modeled entry and exit fees on executions. Unrealized PnL includes the unallocated entry fee and an estimated exit fee on the open quantity. Balance is starting equity plus net realized PnL. Equity is balance plus net unrealized PnL. This comparison convention is applied to all three variants.
- Realized RR averages known fee-adjusted realized RR of closed trades. Void records remain visible in History and are excluded from fill statistics. TP counts represent unique trades reaching each target.
- Historical curve points use the last closed one-minute candle at or before each sample. Recent acknowledged ticks mark current equity when available. Maximum drawdown is based on the displayed historical samples and current equity. Historic tick-by-tick drawdown is outside the available records. A dash indicates missing or undefined data. Zero indicates a known zero.

The comparison listener is a separate systemd service. The existing Nginx endpoint at `/comparison/` proxies to it. The comparison feed applies bounded backpressure when its queue fills and retains its existing shared freshness gate for ticks.
