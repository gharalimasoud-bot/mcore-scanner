from datetime import datetime, timezone
from app.strategy.native_mode import STRUCTURE_TFS, NATIVE


def _evidence(status, long_strength=None, short_strength=None,
              reason="", timeframe=None, source_timestamp=None):
    return {
        "status": status,
        "long_strength": long_strength,
        "short_strength": short_strength,
        "reason": reason,
        "timeframe": timeframe,
        "source_timestamp": source_timestamp,
    }


def adapt_multi_timeframe(result, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid MTF result")

    components = result.get("components")

    # New component-level representation.
    if isinstance(components, dict):
        expected = (
            "sma_1d",
            "sma_4h",
            "sma_1h",
            "structure_1h",
            "structure_" + STRUCTURE_TFS[1],
        )

        valid = []
        missing = []

        for key in expected:
            item = components.get(key)

            if not isinstance(item, dict):
                missing.append(key)
                continue

            if item.get("status") == "MISSING":
                missing.append(key)
                continue

            direction = item.get("direction")
            if direction not in ("BULLISH", "BEARISH", "NEUTRAL"):
                raise ValueError(f"Invalid MTF component: {key}")

            valid.append((key, direction, item))

        available_count = len(valid)
        total_count = len(expected)

        if available_count == 0:
            return _evidence(
                "MISSING", None, None,
                "No valid MTF components",
                ("1D/4H/1H" if NATIVE else "1D/4H/1H/15m"), source_timestamp
            )

        bullish = sum(direction == "BULLISH" for _, direction, _ in valid)
        bearish = sum(direction == "BEARISH" for _, direction, _ in valid)

        long_strength = bullish / available_count
        short_strength = bearish / available_count

        if bullish == 0 and bearish == 0:
            status = "NEUTRAL"
            long_strength = short_strength = 0.0
        elif available_count < total_count:
            status = "PARTIAL"
        else:
            status = "PASS"

        details = {
            key: {
                "status": "VALID",
                "direction": direction,
                "reason": item.get("reason", ""),
            }
            for key, direction, item in valid
        }

        for key in missing:
            item = components.get(key) or {}
            details[key] = {
                "status": "MISSING",
                "direction": None,
                "reason": item.get("reason", "Insufficient data"),
            }

        result_evidence = _evidence(
            status,
            long_strength,
            short_strength,
            (
                f"MTF confirmations: bullish={bullish}, "
                f"bearish={bearish}, neutral="
                f"{available_count - bullish - bearish}; "
                f"available={available_count}/{total_count}"
            ),
            ("1D/4H/1H" if NATIVE else "1D/4H/1H/15m"),
            source_timestamp,
        )

        result_evidence["coverage_fraction"] = (
            available_count / total_count
        )
        result_evidence["components"] = details
        return result_evidence

    # Backward compatibility with existing tests and stored input shapes.
    sma = result.get("sma_alignment", {})
    structure = result.get("structure_alignment", {})
    required = ("bullish", "bearish", "neutral")

    if any(k not in sma or k not in structure for k in required):
        raise ValueError("Incomplete MTF alignment")

    bullish = sma["bullish"] + structure["bullish"]
    bearish = sma["bearish"] + structure["bearish"]
    total = 5

    if bullish + bearish > total:
        raise ValueError("Invalid MTF counts")

    long_strength = bullish / total
    short_strength = bearish / total

    if bullish == bearish:
        status = "NEUTRAL"
        long_strength = short_strength = 0.0
        reason = "MTF has no directional advantage"
    else:
        status = "PASS"
        reason = (
            f"Bullish confirmations: {bullish}/5; "
            f"bearish confirmations: {bearish}/5"
        )

    return _evidence(
        status, long_strength, short_strength,
        reason, ("1D/4H/1H" if NATIVE else "1D/4H/1H/15m"), source_timestamp
    )


def adapt_liquidity(result, timeframe, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid liquidity result")

    sweep = result.get("last_sweep")

    if sweep is None:
        return _evidence(
            "NEUTRAL", 0.0, 0.0,
            "No confirmed liquidity sweep",
            timeframe, source_timestamp
        )

    if sweep.get("type") == "AMBIGUOUS_SWEEP":
        return _evidence(
            "NEUTRAL", 0.0, 0.0,
            "Opposing sweeps occurred on the same candle",
            timeframe, source_timestamp
        )

    direction = sweep.get("direction")
    age = sweep.get("age_candles")

    if direction not in ("BULLISH", "BEARISH"):
        raise ValueError("Invalid sweep direction")

    if not isinstance(age, int) or age < 0:
        raise ValueError("Invalid sweep age")

    # Recency strength is diagnostic, not a finalized scoring rule.
    strength = max(0.0, 1.0 - age / 13.0)

    if strength == 0:
        return _evidence(
            "NEUTRAL", 0.0, 0.0,
            f"Last sweep is stale ({age} candles old)",
            timeframe, source_timestamp
        )

    return _evidence(
        "PASS",
        strength if direction == "BULLISH" else 0.0,
        strength if direction == "BEARISH" else 0.0,
        f"{direction} liquidity sweep; age={age} candles",
        timeframe, source_timestamp
    )


def adapt_rsi_divergence(result, timeframe, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid indicator result")

    rsi_values = result.get("rsi")
    divergences = result.get("divergences")

    if rsi_values is None or not isinstance(divergences, dict):
        raise ValueError("Missing RSI or divergence data")

    if hasattr(rsi_values, "tolist"):
        rsi_values = rsi_values.tolist()

    if not isinstance(rsi_values, (list, tuple)) or not rsi_values:
        raise ValueError("Invalid RSI values")

    rsi_value = float(rsi_values[-1])
    if not 0 <= rsi_value <= 100:
        raise ValueError("RSI outside valid range")

    bullish = bool(
        divergences.get("regular_bullish")
        or divergences.get("hidden_bullish")
    )
    bearish = bool(
        divergences.get("regular_bearish")
        or divergences.get("hidden_bearish")
    )

    if rsi_value >= 55:
        momentum_long, momentum_short = 1.0, 0.0
    elif rsi_value > 50:
        momentum_long, momentum_short = 0.5, 0.0
    elif rsi_value <= 45:
        momentum_long, momentum_short = 0.0, 1.0
    else:
        momentum_long, momentum_short = 0.0, 0.5

    conflict = bullish and bearish
    long_bonus = 0.25 if bullish and not bearish else 0.0
    short_bonus = 0.25 if bearish and not bullish else 0.0

    long_strength = min(1.0, momentum_long + long_bonus)
    short_strength = min(1.0, momentum_short + short_bonus)

    if conflict:
        long_strength = short_strength = 0.0
        status = "NEUTRAL"
    else:
        status = (
            "NEUTRAL"
            if long_strength == short_strength == 0
            else "PASS"
        )

    evidence = _evidence(
        status,
        long_strength,
        short_strength,
        f"RSI={rsi_value:.2f}; bullish_divergence={bullish}; "
        f"bearish_divergence={bearish}",
        timeframe,
        source_timestamp,
    )

    evidence["components"] = {
        "momentum": {
            "long_strength": momentum_long,
            "short_strength": momentum_short,
            "rsi": rsi_value,
        },
        "divergence": {
            "bullish": bullish,
            "bearish": bearish,
            "long_bonus": long_bonus,
            "short_bonus": short_bonus,
            "conflict": conflict,
        },
    }
    return evidence


def adapt_premium_discount(result, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid premium/discount result")

    if result.get("status") != "VALID":
        return _evidence(
            "MISSING", None, None,
            "No valid active dealing range",
            "15m/1h", source_timestamp
        )

    position = result.get("position")

    if position == "DISCOUNT":
        return _evidence(
            "PASS", 1.0, 0.0,
            "Price is in discount",
            "15m/1h", source_timestamp
        )

    if position == "PREMIUM":
        return _evidence(
            "PASS", 0.0, 1.0,
            "Price is in premium",
            "15m/1h", source_timestamp
        )

    if position == "EQUILIBRIUM":
        return _evidence(
            "NEUTRAL", 0.0, 0.0,
            "Price is at equilibrium",
            "15m/1h", source_timestamp
        )

    raise ValueError("Unknown premium/discount position")


def adapt_elliott(result, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid Elliott result")

    candidate = result.get("candidate")

    if not isinstance(candidate, dict):
        return _evidence(
            "MISSING", None, None,
            "No Elliott candidate available",
            "15m/1h", source_timestamp
        )

    if not candidate.get("valid"):
        return _evidence(
            "NEUTRAL", 0.0, 0.0,
            "No valid Elliott impulse",
            "15m/1h", source_timestamp
        )

    direction = candidate.get("direction")
    confidence = candidate.get("confidence_score")

    if direction not in ("BULLISH", "BEARISH"):
        raise ValueError("Invalid Elliott direction")

    if not isinstance(confidence, (int, float)) or not 0 <= confidence <= 100:
        raise ValueError("Invalid Elliott confidence")

    strength = confidence / 100.0

    return _evidence(
        "PASS",
        strength if direction == "BULLISH" else 0.0,
        strength if direction == "BEARISH" else 0.0,
        "Low-weight Elliott confirmation; heuristic fit, not probability",
        "15m/1h", source_timestamp
    )


def adapt_frvp(result, current_close, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid FRVP result")

    vah = result.get("vah")
    val = result.get("val")
    poc = result.get("poc")

    if not isinstance(poc, dict) or vah is None or val is None:
        raise ValueError("Incomplete FRVP result")

    vah, val, current_close = float(vah), float(val), float(current_close)

    if not all(map(lambda x: x > 0 and x < float("inf"),
                   (vah, val, current_close))):
        raise ValueError("Invalid FRVP prices")

    if vah <= val:
        raise ValueError("Invalid FRVP value area")

    if current_close > vah:
        return _evidence(
            "PASS", 1.0, 0.0,
            "Close above Value Area High; bullish breakout context",
            "FRVP", source_timestamp
        )

    if current_close < val:
        return _evidence(
            "PASS", 0.0, 1.0,
            "Close below Value Area Low; bearish breakout context",
            "FRVP", source_timestamp
        )

    return _evidence(
        "NEUTRAL", 0.0, 0.0,
        "Close inside Value Area; no directional breakout",
        "FRVP", source_timestamp
    )


def adapt_daily_levels(result, current_close, source_timestamp=None):
    if not isinstance(result, dict):
        raise ValueError("Invalid daily levels result")

    pdh = result.get("pdh")
    pdl = result.get("pdl")

    if pdh is None or pdl is None:
        raise ValueError("Incomplete daily levels")

    pdh, pdl = float(pdh), float(pdl)
    current_close = float(current_close)

    if not all(map(lambda x: x > 0 and x < float("inf"),
                   (pdh, pdl, current_close))):
        raise ValueError("Invalid daily level prices")

    if pdh <= pdl:
        raise ValueError("Invalid PDH/PDL")

    if current_close > pdh:
        return _evidence(
            "PASS", 1.0, 0.0,
            "Closed price above previous day high",
            "1D", source_timestamp
        )

    if current_close < pdl:
        return _evidence(
            "PASS", 0.0, 1.0,
            "Closed price below previous day low",
            "1D", source_timestamp
        )

    return _evidence(
        "NEUTRAL", 0.0, 0.0,
        "Price remains inside previous day range",
        "1D", source_timestamp
    )
