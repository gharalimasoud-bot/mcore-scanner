# C2 paper targets

Each unfilled C2 slot checks structural candidates using the original 75/70/80 score floors, then confirmed wave extensions (1, 1.272, 1.618), then adaptive volatility. Recheck every candidate against its actual slot. Preserve earlier selections and skip invalid candidates. The separate C1 engine retains its original limits.

C2 has **no ATR maximum**. All methods require at least 1, 2 and 3 hourly ATR from entry respectively, 0.5 ATR between targets, and net RR of at least 1, 1.5 and 2 including both fees. Volatility uses the nearest representable positive price meeting all constraints. Stop only when the next slot has no solution. Record per-method evidence and the reason for any dependent skip.

Both fallback methods stop at the nearest strong level ahead. A target must leave strictly more than 0.05 hourly ATR before the level, preserving the existing equality veto. The following evidence qualifies independently.

* Raw range extreme from the existing combined closed windows.
* Unswept previous UTC day or complete previous week high/low.
* Opposing 1h or 4h order block, or equal highs/lows on those timeframes (at least two distinct swings within 0.1 hourly ATR).
* External swing, encoded by extraction strength at least 12 on 1h or 15 on 4h.

Internal single swings, 15m swings and equal levels, unfilled gaps, POC and value area boundaries cannot independently veto. These remain inputs to C1. A coincident strong level still blocks. PATH_BLOCKED reports the barrier kind and timeframe (1D on RANGE_EXTREME is the existing combined guard label).

## Active paper migration

Keep the original activation event and executed target prefix. Recalculate from the latest closed sources, entry price, initial quantity and initial net risk. Recheck the live bid (long) or ask (short) and the entire active ledger immediately before updating. When the quote binds, require one more observed price increment using the finest decimal place in the closed 15m candles. Barriers already behind the executable price no longer block exits. Preserve the existing exit plan if no valid replacement exists.

Run the one-time native migration only after deploying the quote watermark. It creates a verified online backup and atomically updates the trade and setup targets and appends HYBRID_TARGETS_UPDATED. Existing fills and trade accounting are never rewritten. The watermark prevents earlier queued quotes from filling revised targets. Entry-time replays do not use live quotes or lock any slots.
