# M-CORE v0.97 paper corrective revision

All four accounts share the entry and admission rules. Their strategy engines continue to generate and score setups independently.

## Entry and initial protection

The first qualifying closed 5m candle keeps the existing inclusive wick-or-body contact predicate. A close inside the OB, inclusive of its edges, qualifies the setup directly for 1m breakout confirmation. Otherwise, a subsequent closed 1m candle must close inside the OB first. That inside candle cannot also confirm the breakout.

Subsequent 1m candles are consumed in contiguous open-time order. Each close must be strictly beyond the entry edge in the trade direction to contribute. Using decimal price differences, the denominator is the sum of absolute open-to-close body lengths and the numerator is the sum of the portions on the breakout side. Dojis contribute zero length. A nonqualifying close resets both sums without resetting the inside milestone. A qualifying nonzero body or the cumulative run can meet the inclusive 50% threshold. Since the cumulative fraction is weighted, it cannot reach 50% unless at least one body in the run reaches 50%. The confirmation audit records both fractions. A missing closed candle stalls advancement until it is available. The four-hour TTL is measured from setup creation and expires at equality.

After confirmation, the first observed price touching or crossing the boundary from the breakout side activates at the paper boundary price, subject to existing admission and invalidation gates. The journal stores the observed price separately. A tick at the same timestamp as confirmation is ineligible. A rejected admission can be reconsidered on a new retest after the price goes back outside. The initial stop uses the newest confirmed 1m pivot formed after setup creation and beyond the far OB edge, or the far edge itself if there is no such pivot. Protection sits 0.05% beyond the anchor and rounds outward to the venue tick. The corrected entry path accepts valid technical stop distances without an ATR maximum. Very wide SHORT technical risk can place a mathematical target below zero, in which case that target is unreachable at a valid price.

## Trade management and migration

The hard loss evaluates the following on each eligible paper price event.

```
net_if_closed = stored_net_realized_pl
                + remaining_qty * (sign * (observed_price - entry)
                                   - 0.0008 * (entry + observed_price))
exit when net_if_closed <= -0.25 * original_margin
```

This applies to the four deployed cycling cohorts, including open positions. It precedes the fallback touch check. It fills at the observed paper mark and records HARD_LOSS. Gaps, event delivery delay, and price slippage can exceed the threshold. This is paper execution and uses observed market prices and estimated fees.

Existing trades retain stored stops, target schedules, partial accounting, and cycle management. New trades carry a corrective initial-stop reason in their existing stop-update history. For those trades, the previous candle-based technical stop and target triggers are retained. The next stop can only tighten. TP1 uses cycle entry and TP2 leaves protection alone. TP3 selects the newest eligible confirmed pivot below TP1 for LONG or above it for SHORT. TP4 applies the same test against TP2. The cycle swing uses the existing 1m ATR buffer. If no eligible pivot improves or maintains the stop, the fallback is an immediate touch at cycle entry after TP3 and TP1 after TP4, bounded by the current stop. The stop only acts on price events at or after its effective timestamp.

After TP4, the next cycle uses the closing price of the candle that processed TP4 and the effective stop already known at that close. If that close is at or beyond the stop, later closed candles can provide a valid reference while protection remains active. Targets use full fee-adjusted technical risk. Main, A and B use 1.4/1.8/2.2/2.6. C uses 1.2/1.4/1.6/1.8. Each target closes half the remaining amount, with a final tiny remainder settled at the target. There is no cycle-count limit.

Entry migration archives prior pending setups once as STRATEGY_REPLACED, retaining their rows and audit events. It uses the existing entry-revision table. Active rows, stops, targets, journal checkpoints, and realized accounting need no rewrite.

## Accounting and slots

Main, A and B persist net realized P&L in v093_trades and per-fill net amounts in v093_trade_events. Lab C also records notional fees and gross exits in v0962_execution_ledger and rolls up totals in v0962_trade_accounting. The Main trade endpoint derives the fee breakdown from its existing events. Comparison derives the same fields from the three B-family accounts' events and Lab C's execution ledger. Both show gross realized P&L, entry fee, exit fees, total estimated fees and net realized P&L in Active and History. Net realized P&L includes the portion of the entry fee allocated to closed quantity. Open P&L includes its remaining entry fee and estimated exit fee, so equity does not deduct entry fees twice.

The three SMA50 directions use contiguous, closed BTC candles on 5m, 15m and 1h. The directional allocation maps the larger share to the 5m direction. Full alignment uses the absolute 5m SMA distance and inclusive 0.01–4% for 8/2, and 7/3 otherwise. A supporting higher timeframe with mixed alignment uses 6/4. Without that support, capacity falls back to 5/5. Admission counts all active positions and reserves full original margin, with ten positions maximum, 5% of marked equity per new position, and a 50% aggregate open-margin limit.
