# Native hourly paper Order Blocks

An OB uses the source candle identity (symbol, side, timestamp). Rescanning a later BOS with the same identity cannot reset it. A closed 15m bar inside the range arms the setup. Retests are counted for reporting only. A subsequent closed hourly candle strictly above the high or below the low retires either side. The creation candle, exact boundaries, and intrahour excursions do not invalidate it.

The first observed directional crossing after confirmation uses the executable ask for LONG and bid for SHORT. An execution or admission failure expires the setup. Missing hourly coverage at that crossing also closes the opportunity. No fill is reconstructed from candles. Existing TTL, target management and trade exits are unchanged.

## Recovery

Keep the companion file mcore-v0980-native.retired.sqlite3 beside the trading database. Back up both using SQLite online backup. When restoring an older trading database, retain the newest companion file. Startup merges retired identities from both stores, trades and setup events before cleanup. A claim is committed to the companion before admission so an interrupted transaction forfeits the opportunity. Do not roll back both stores together. Identities erased from every copy cannot be reconstructed.
