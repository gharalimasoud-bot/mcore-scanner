# Verified project map

Baseline 5ad1e5d8cdfa8307779111cc986fc7713f7d339a.

- app.py — dashboard, api_daily_range, api_scan
- daily_range.py — analyze_daily_range
- daily_range_scanner.py — get_all_prices, get_daily_candles, scan_daily_symbol, scan_daily_market
- scanner.py — get_contracts, scan_symbol, main
- test_daily_range.py — get_all_prices, scan_test_symbol, main
- test_full_daily_range.py — print_section, main
- toobit_api.py — get_futures_contracts, test_kline, main

app.py imports scanner and daily_range_scanner and embeds its HTML dashboard.
daily_range_scanner imports daily_range. HTTP requests target Toobit public market data.
Routes are /, /api/scan and /api/daily-range. render.yaml defines deployment.
No modern strategy, scoring, SQLite or WebSocket modules are present.
The two test scripts invoke public market scanning when executed. They are not isolated unit tests.
