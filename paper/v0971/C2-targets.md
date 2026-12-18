# C2 paper targets

C1 ranking and selection run first without changes. With complete daily context and a positive score gap, C2 tries the existing wave projection. If projected TP1 fails, it tries volatility. A valid TP1 stands even if a later target fails.

Both fallback methods stop at the nearest strong level ahead. A target must leave strictly more than 0.05 hourly ATR before the level, preserving the existing equality veto. The following evidence qualifies independently.

* Raw range extreme from the existing combined closed windows.
* Unswept previous UTC day or complete previous week high/low.
* Opposing 1h or 4h order block, or equal highs/lows on those timeframes (at least two distinct swings within 0.1 hourly ATR).
* External swing, encoded by extraction strength at least 12 on 1h or 15 on 4h.

Internal single swings, 15m swings and equal levels, unfilled gaps, POC and value area boundaries cannot independently veto. These remain inputs to C1. A coincident strong level still blocks. PATH_BLOCKED reports the barrier kind and timeframe (1D on RANGE_EXTREME is the existing combined guard label).

Volatility TP1 uses the nearest positive representable price at 1–2 hourly ATR inclusive with quantity × (signed move − 0.0008 × (entry + exit)) / initial net stop risk ≥ 1. Bisection checks the actual floating point RR. No solution reports a price floor or a 2 ATR reward limit. TP2 and TP3 use the nearest positive prices at least 0.5 hourly ATR beyond the previous fill target, with net RR floors 1.5 and 2 and entry-distance caps 3 and 4 ATR. Stop at the first infeasible target. Event target_rejections records the failed constraint and any dependent skips. No position migration.

## Paired check on 18 December 2026

Eight C2 activation or rejection events in a consistent paper DB snapshot. Reconstructed hourly evaluations at the last closed hour and plans at recorded entry prices using closed candles only. Used recorded activation margin and normalized rejected margin to 50 because quantity and risk budget scale together. Baseline reproduced all eight decisions. Seven rejected before (87.5%), two after (25%). IO and ZIL retained external swing barriers. Repeated events include HANA and MON. Events record blocker changes, not all ticks. This is a fixed-input comparison, not a portfolio simulation or return estimate.
