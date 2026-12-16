import numpy as np

from app.strategy.indicators import sma
from app.strategy.native_mode import STRUCTURE_TFS
from app.strategy.market_structure import analyze_market_structure


SMA_INTERVALS = ("1d", "4h", "1h")
STRUCTURE_INTERVALS = STRUCTURE_TFS

COMPONENTS = (
    ("sma", "1d"),
    ("sma", "4h"),
    ("sma", "1h"),
    ("structure", "1h"),
    ("structure", STRUCTURE_TFS[1]),
)

MIN_CANDLES = 50


def _validate_candles(candles, interval):
    if candles is None:
        raise ValueError(f"Missing candle collection for {interval}")

    if len(candles) == 0:
        raise ValueError(f"Empty candle collection for {interval}")

    closes = np.asarray([c.close for c in candles], dtype=np.float64)
    highs = np.asarray([c.high for c in candles], dtype=np.float64)
    lows = np.asarray([c.low for c in candles], dtype=np.float64)

    if not all(np.all(np.isfinite(x)) for x in (closes, highs, lows)):
        raise ValueError(f"Invalid candle data for {interval}")

    if np.any(highs < lows):
        raise ValueError(f"Invalid OHLC for {interval}")

    if np.any(highs < closes) or np.any(lows > closes):
        raise ValueError(f"Close outside high/low for {interval}")

    return highs, lows, closes


def _alignment(directions):
    available = [
        value for value in directions
        if value in ("BULLISH", "BEARISH", "NEUTRAL")
    ]

    bullish = available.count("BULLISH")
    bearish = available.count("BEARISH")
    neutral = available.count("NEUTRAL")
    total = len(directions)
    valid = len(available)
    directional = bullish + bearish

    if valid == 0:
        bias = "MIXED"
    elif bullish == valid:
        bias = "BULLISH"
    elif bearish == valid:
        bias = "BEARISH"
    else:
        bias = "MIXED"

    return {
        "bias": bias,
        "bullish": bullish,
        "bearish": bearish,
        "neutral": neutral,
        "available": valid,
        "missing": total - valid,
        "total": total,
        "bullish_score": round(bullish / valid * 100, 2) if valid else None,
        "bearish_score": round(bearish / valid * 100, 2) if valid else None,
        "directional_score": (
            round((bullish - bearish) / valid * 100, 2)
            if valid else None
        ),
        "agreement_percent": (
            round(max(bullish, bearish) / directional * 100, 2)
            if directional else None
        ),
        # Directional coverage excludes neutral components.
        "coverage_percent": (
            round(directional / total * 100, 2) if total else 0.0
        ),
        # Data coverage measures valid available components, including neutral.
        "data_coverage_percent": (
            round(valid / total * 100, 2) if total else 0.0
        ),
    }


def analyze_multi_timeframe(candles_by_interval):
    if not isinstance(candles_by_interval, dict):
        raise ValueError("candles_by_interval must be a dictionary")

    sma_results = {}
    structure_results = {}
    component_results = {}

    # SMA50: each interval is evaluated independently.
    for interval in SMA_INTERVALS:
        candles = candles_by_interval.get(interval)

        if candles is None or len(candles) < MIN_CANDLES:
            sma_results[interval] = {
                "status": "MISSING",
                "direction": None,
                "reason": (
                    f"SMA50 requires {MIN_CANDLES} candles; "
                    f"available={len(candles) if candles is not None else 0}"
                ),
                "candles_count": len(candles) if candles is not None else 0,
            }
            component_results[f"sma_{interval}"] = {
                "status": "MISSING",
                "direction": None,
                "reason": sma_results[interval]["reason"],
            }
            continue

        _, _, closes = _validate_candles(candles, interval)

        values = sma(closes, 50)
        current_sma = float(values[-1])
        current_close = float(closes[-1])

        if not np.isfinite(current_sma) or current_sma <= 0:
            raise ValueError(f"Invalid SMA50 for {interval}")

        if current_close > current_sma:
            direction = "BULLISH"
        elif current_close < current_sma:
            direction = "BEARISH"
        else:
            direction = "NEUTRAL"

        sma_results[interval] = {
            "status": "VALID",
            "direction": direction,
            "close": current_close,
            "sma50": current_sma,
            "distance_percent": (
                (current_close / current_sma) - 1
            ) * 100,
            "candles_count": len(candles),
        }

        component_results[f"sma_{interval}"] = {
            "status": "VALID",
            "direction": direction,
            "reason": f"Close vs SMA50: {direction}",
        }

    # Market structure: independently evaluate 1h and 15m.
    for interval in STRUCTURE_INTERVALS:
        candles = candles_by_interval.get(interval)

        if candles is None or len(candles) < MIN_CANDLES:
            structure_results[interval] = {
                "status": "MISSING",
                "trend": None,
                "last_event": None,
                "event_count": 0,
                "reason": (
                    f"Market structure requires {MIN_CANDLES} candles; "
                    f"available={len(candles) if candles is not None else 0}"
                ),
                "candles_count": len(candles) if candles is not None else 0,
            }
            component_results[f"structure_{interval}"] = {
                "status": "MISSING",
                "direction": None,
                "reason": structure_results[interval]["reason"],
            }
            continue

        highs, lows, closes = _validate_candles(candles, interval)

        result = analyze_market_structure(highs, lows, closes)
        trend = result["trend"]

        if trend not in ("BULLISH", "BEARISH", "NEUTRAL"):
            raise ValueError(
                f"Invalid market structure trend for {interval}: {trend}"
            )

        structure_results[interval] = {
            "status": "VALID",
            "trend": trend,
            "last_event": result["last_event"],
            "event_count": len(result["events"]),
            "candles_count": len(candles),
        }

        component_results[f"structure_{interval}"] = {
            "status": "VALID",
            "direction": trend,
            "reason": f"Market structure: {trend}",
        }

    sma_directions = [
        sma_results[x]["direction"]
        if sma_results[x]["status"] == "VALID" else None
        for x in SMA_INTERVALS
    ]

    structure_directions = [
        structure_results[x]["trend"]
        if structure_results[x]["status"] == "VALID" else None
        for x in STRUCTURE_INTERVALS
    ]

    sma_alignment = _alignment(sma_directions)
    structure_alignment = _alignment(structure_directions)

    if (
        sma_alignment["bias"] == "BULLISH"
        and structure_alignment["bias"] == "BULLISH"
        and sma_alignment["available"] > 0
        and structure_alignment["available"] > 0
    ):
        overall_bias = "BULLISH"
    elif (
        sma_alignment["bias"] == "BEARISH"
        and structure_alignment["bias"] == "BEARISH"
        and sma_alignment["available"] > 0
        and structure_alignment["available"] > 0
    ):
        overall_bias = "BEARISH"
    else:
        overall_bias = "MIXED"

    available_count = sum(
        item["status"] == "VALID"
        for item in component_results.values()
    )

    return {
        "overall_bias": overall_bias,
        "sma_alignment": sma_alignment,
        "structure_alignment": structure_alignment,
        "sma": sma_results,
        "market_structure": structure_results,
        "components": component_results,
        "available_components": available_count,
        "total_components": len(COMPONENTS),
        "coverage_percent": round(
            available_count / len(COMPONENTS) * 100, 2
        ),
    }
