# Native hourly paper Order Blocks

The source candle identity (symbol, side, timestamp) identifies one OB. The closed hourly BOS creates it. A later closed 15m candle at or inside either boundary confirms it. Confirmation itself is not a retest. Subsequent touches are informational and unlimited.

For LONG entries the ask must move from inside the inclusive zone to above its high. SHORT entries use the bid from inside to below its low. The inside quote must be fresh and strictly later than confirmation and the most recent rejected attempt. For native Paper, validate the inside quote at receipt. Only the immediately preceding book from the same uninterrupted connection qualifies, even after a quiet interval. The exit quote must still be fresh at execution. Disconnects clear the prior book. A rejected crossing records the reason and leaves the setup pending. A repeated quote, an outside continuation or a jump across the whole zone cannot trigger a retry.

Only hourly closes strictly after confirmation count, including the first subsequent hour boundary after a mid-hour confirmation. Require an outside close and more than half of the open-to-close interval outside the OB. Exact halves, zero bodies and wicks do not qualify. Missing hourly coverage blocks entry until resolved. The original 12-hour lifetime still runs from creation.

A successful activation records the trade and retires the identity in the same transaction. The unique trade OB key and persistent retirement records protect against reuse after closure, cleanup, rescans and restart. Startup ignores prior rejection events when determining consumption.

## Recovery

Keep the newest companion file mcore-v0980-native.retired.sqlite3 beside the trading database. Back up both using SQLite online backup. Startup merges retired identities from the trading database, companion, trades and terminal setup events before cleanup. Restore the newest companion with an older trading database. Identities erased from every copy cannot be reconstructed.
