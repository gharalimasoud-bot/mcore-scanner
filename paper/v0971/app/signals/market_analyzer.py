from functools import lru_cache
from copy import deepcopy
from app.market.candle_repository import load_closed_candles, load_closed_bundle
from app.market.candles import Candle
from app.strategy.multi_timeframe import analyze_multi_timeframe
from app.strategy.liquidity import analyze_liquidity
from app.strategy.indicators import calculate_indicators
from app.strategy.frvp import calculate_frvp
from app.strategy.daily_levels import calculate_previous_day_levels
from app.strategy.premium_discount import analyze_premium_discount
from app.strategy.elliott_wave import analyze_elliott_waves
from app.strategy.btc_bias import analyze_btc_bias
from app.signals.evaluator import evaluate_market
from app.strategy.native_mode import NATIVE, REQUIRED_TFS, REFERENCE_TF, RSI_TFS, ELLIOTT_TFS
from app.market.candles import INTERVAL_MS


REQUIRED_INTERVALS = REQUIRED_TFS
MIN_ANALYSIS_CANDLES = 50


def _candle_key(rows):
    return tuple((c.timestamp,c.open,c.high,c.low,c.close,c.volume,c.quote_volume,c.trades) for c in rows)


@lru_cache(maxsize=32)
def _btc_bias_cached(h1,h4):
    # All fields participate in the key: repairs and late data invalidate naturally.
    rows={"1h":[Candle(*r) for r in h1],"4h":[Candle(*r) for r in h4]}
    return analyze_btc_bias(rows)["bias"] if min(len(h1),len(h4))>=MIN_ANALYSIS_CANDLES else "MIXED"


@lru_cache(maxsize=512)
def _higher_tf_cached(kind,interval,key):
    rows=[Candle(*r) for r in key]
    if kind=="indicators":
        return calculate_indicators(rows)
    if kind=="elliott":
        return analyze_elliott_waves(rows,interval)
    if kind=="daily":
        return calculate_previous_day_levels(rows)
    raise ValueError("Unknown cache component")


def _component(kind,interval,rows):
    # Copy results because the evaluator receives mutable dicts/arrays.
    if NATIVE and interval in ("4h","1d"):
        return deepcopy(_higher_tf_cached(kind,interval,_candle_key(rows)))
    if kind=="indicators":
        return calculate_indicators(rows)
    if kind=="elliott":
        return analyze_elliott_waves(rows,interval)
    return calculate_previous_day_levels(rows)


def analyze_symbol(symbol, server_time, config=None):
    if not isinstance(server_time, int) or isinstance(server_time, bool) or server_time <= 0:
        raise ValueError("Invalid UTC server_time")

    if NATIVE:
        bundle=load_closed_bundle(
            [(symbol,tf) for tf in REQUIRED_INTERVALS]+[("BTC-SWAP-USDT",tf) for tf in ("1h","4h")],
            server_time,limit=200)
        candles={tf:bundle[symbol,tf] for tf in REQUIRED_INTERVALS}
    else:
        candles={tf:load_closed_candles(symbol,tf,server_time,limit=200) for tf in REQUIRED_INTERVALS}

    if NATIVE:
        # A latest contiguous suffix only. Missing evidence cannot be scored
        # as if the most recent candle were fresh.
        for tf, series in candles.items():
            duration = INTERVAL_MS[tf]
            expected = server_time // duration * duration - duration
            tail = []
            for candle in reversed(series):
                if candle.timestamp != expected:
                    break
                tail.append(candle)
                expected -= duration
            candles[tf] = list(reversed(tail))
        if any(len(series) < MIN_ANALYSIS_CANDLES for series in candles.values()):
            return {"symbol": symbol, "status": "INSUFFICIENT_DATA",
                    "reason": "Missing latest contiguous native timeframe history"}

    counts = {
        key: len(value)
        for key, value in candles.items()
    }

    # A recent 15m close is needed as the common price reference.
    if not candles[REFERENCE_TF]:
        return {
            "symbol": symbol,
            "status": "INSUFFICIENT_DATA",
            "reason": "No closed reference candle available",
            "candle_counts": counts,
        }

    closes = [c.close for c in candles[REFERENCE_TF]]
    highs = [c.high for c in candles[REFERENCE_TF]]
    lows = [c.low for c in candles[REFERENCE_TF]]
    current_close = closes[-1]

    # MTF handles each of its five components independently.
    multi_timeframe = analyze_multi_timeframe(candles)

    liquidity = None
    if len(candles[REFERENCE_TF]) >= MIN_ANALYSIS_CANDLES:
        liquidity = analyze_liquidity(highs, lows, closes)

    indicators = {
        interval: _component('indicators',interval,candles[interval])
        for interval in RSI_TFS
        if len(candles[interval]) >= MIN_ANALYSIS_CANDLES
    }

    frvp = (
        calculate_frvp(candles[REFERENCE_TF])
        if len(candles[REFERENCE_TF]) >= MIN_ANALYSIS_CANDLES
        else None
    )

    # Previous-day levels need two daily candles, not SMA50 history.
    daily_levels = (
        _component('daily','1d',candles['1d'])
        if len(candles["1d"]) >= 2
        else None
    )

    premium_discount = (
        analyze_premium_discount(highs, lows, closes)
        if len(candles[REFERENCE_TF]) >= MIN_ANALYSIS_CANDLES
        else None
    )

    elliott = {
        interval: _component('elliott',interval,candles[interval])
        for interval in ELLIOTT_TFS
        if len(candles[interval]) >= MIN_ANALYSIS_CANDLES
    }

    btc_candles={tf:bundle["BTC-SWAP-USDT",tf] if NATIVE else load_closed_candles(
        "BTC-SWAP-USDT",tf,server_time,limit=200) for tf in ("1h","4h")}

    btc_bias = _btc_bias_cached(_candle_key(btc_candles["1h"]),_candle_key(btc_candles["4h"])) if NATIVE else (
        analyze_btc_bias(btc_candles)["bias"]
        if all(len(items)>=MIN_ANALYSIS_CANDLES for items in btc_candles.values())
        else "MIXED"
    )

    timestamps = {
        "multi_timeframe": candles[REFERENCE_TF][-1].timestamp,
        "liquidity": (
            candles[REFERENCE_TF][-1].timestamp if liquidity is not None else None
        ),
        "indicators": {
            interval: candles[interval][-1].timestamp
            for interval in indicators
        },
        "frvp": (
            candles[REFERENCE_TF][-1].timestamp if frvp is not None else None
        ),
        "daily_levels": (
            candles["1d"][-1].timestamp if daily_levels is not None else None
        ),
        "premium_discount": (
            candles[REFERENCE_TF][-1].timestamp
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
        "liquidity_timeframe": REFERENCE_TF,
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
        "target_profile": {"poc":frvp["poc"]["price"],"vah":frvp["vah"],"val":frvp["val"]} if frvp else None,
        **result,
    }
