from app.market.candle_repository import load_closed_candles
from app.strategy.multi_timeframe import analyze_multi_timeframe
from app.strategy.liquidity import analyze_liquidity
from app.strategy.indicators import calculate_indicators
from app.strategy.frvp import calculate_frvp
from app.strategy.daily_levels import calculate_previous_day_levels
from app.strategy.premium_discount import analyze_premium_discount
from app.strategy.elliott_wave import analyze_elliott_waves
from app.strategy.btc_bias import analyze_btc_bias
from app.signals.evaluator import evaluate_market


REQUIRED_INTERVALS = ("5m", "15m", "1h", "4h", "1d")
MIN_ANALYSIS_CANDLES = 50


def analyze_symbol(symbol, server_time, config=None):
    if not isinstance(server_time, int) or isinstance(server_time, bool) or server_time <= 0:
        raise ValueError("Invalid UTC server_time")

    candles = {
        interval: load_closed_candles(
            symbol, interval, server_time, limit=200
        )
        for interval in REQUIRED_INTERVALS
    }

    counts = {
        key: len(value)
        for key, value in candles.items()
    }

    # A recent 15m close is needed as the common price reference.
    if not candles["15m"]:
        return {
            "symbol": symbol,
            "status": "INSUFFICIENT_DATA",
            "reason": "No closed 15m candle available",
            "candle_counts": counts,
        }

    closes = [c.close for c in candles["15m"]]
    highs = [c.high for c in candles["15m"]]
    lows = [c.low for c in candles["15m"]]
    current_close = closes[-1]

    # MTF handles each of its five components independently.
    multi_timeframe = analyze_multi_timeframe(candles)

    liquidity = None
    if len(candles["15m"]) >= MIN_ANALYSIS_CANDLES:
        liquidity = analyze_liquidity(highs, lows, closes)

    indicators = {
        interval: calculate_indicators(candles[interval])
        for interval in ("5m", "15m")
        if len(candles[interval]) >= MIN_ANALYSIS_CANDLES
    }

    frvp = (
        calculate_frvp(candles["15m"])
        if len(candles["15m"]) >= MIN_ANALYSIS_CANDLES
        else None
    )

    # Previous-day levels need two daily candles, not SMA50 history.
    daily_levels = (
        calculate_previous_day_levels(candles["1d"])
        if len(candles["1d"]) >= 2
        else None
    )

    premium_discount = (
        analyze_premium_discount(highs, lows, closes)
        if len(candles["15m"]) >= MIN_ANALYSIS_CANDLES
        else None
    )

    elliott = {
        interval: analyze_elliott_waves(candles[interval], interval)
        for interval in ("15m", "1h")
        if len(candles[interval]) >= MIN_ANALYSIS_CANDLES
    }

    btc_candles = {
        interval: load_closed_candles(
            "BTC-SWAP-USDT", interval, server_time, limit=200
        )
        for interval in ("1h", "4h")
    }

    btc_bias = (
        analyze_btc_bias(btc_candles)["bias"]
        if all(
            len(items) >= MIN_ANALYSIS_CANDLES
            for items in btc_candles.values()
        )
        else "MIXED"
    )

    timestamps = {
        "multi_timeframe": candles["15m"][-1].timestamp,
        "liquidity": (
            candles["15m"][-1].timestamp if liquidity is not None else None
        ),
        "indicators": {
            interval: candles[interval][-1].timestamp
            for interval in indicators
        },
        "frvp": (
            candles["15m"][-1].timestamp if frvp is not None else None
        ),
        "daily_levels": (
            candles["1d"][-1].timestamp if daily_levels is not None else None
        ),
        "premium_discount": (
            candles["15m"][-1].timestamp
            if premium_discount is not None else None
        ),
        "elliott": {
            interval: candles[interval][-1].timestamp
            for interval in elliott
        },
    }

    analysis = {
        "multi_timeframe": multi_timeframe,
        "liquidity": liquidity,
        "liquidity_timeframe": "15m",
        "indicators_by_interval": indicators,
        "frvp": frvp,
        "daily_levels": daily_levels,
        "current_close": current_close,
        "premium_discount": premium_discount,
        "elliott_by_interval": elliott,
        "timestamps": timestamps,
    }

    result = evaluate_market(
        analysis,
        btc_bias=btc_bias,
        config=config,
    )

    return {
        "symbol": symbol,
        "status": "EVALUATED",
        "server_time_utc": server_time,
        "source_timestamp": timestamps["multi_timeframe"],
        "candle_counts": counts,
        "btc_bias": btc_bias,
        **result,
    }
