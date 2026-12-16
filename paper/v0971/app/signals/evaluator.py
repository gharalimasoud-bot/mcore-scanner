from app.signals.scoring import score_evaluation
from app.strategy.native_mode import RSI_TFS, ELLIOTT_TFS
from app.signals.evidence_adapter import (
    adapt_multi_timeframe,
    adapt_liquidity,
    adapt_rsi_divergence,
    adapt_premium_discount,
    adapt_elliott,
    adapt_frvp,
    adapt_daily_levels,
)


CRITERIA = (
    "multi_timeframe",
    "liquidity",
    "rsi_divergence",
    "volume_profile",
    "daily_levels",
    "premium_discount",
    "elliott_wave",
)


def _missing(reason):
    return {
        "status": "MISSING",
        "long_strength": None,
        "short_strength": None,
        "reason": reason,
        "timeframe": None,
        "source_timestamp": None,
    }


def _combine_rsi(indicators_by_interval, timestamps):
    intervals = RSI_TFS
    available = {
        interval: adapt_rsi_divergence(
            indicators_by_interval[interval],
            interval,
            timestamps.get(interval),
        )
        for interval in intervals
        if interval in indicators_by_interval
    }

    if not available:
        return _missing("No RSI data available")

    items = list(available.values())
    long_strength = sum(x["long_strength"] for x in items) / len(items)
    short_strength = sum(x["short_strength"] for x in items) / len(items)

    if len(available) < len(intervals):
        status = "PARTIAL"
    elif all(x["status"] == "NEUTRAL" for x in items):
        status = "NEUTRAL"
    else:
        status = "PASS" if long_strength != short_strength else "NEUTRAL"

    if status == "NEUTRAL":
        long_strength = 0.0
        short_strength = 0.0

    result = {
        "status": status,
        "long_strength": long_strength,
        "short_strength": short_strength,
        "reason": f"RSI momentum and divergence aggregated from {len(items)}/2 intervals",
        "timeframe": "/".join(RSI_TFS),
        "source_timestamp": None,
    }

    result["interval_breakdown"] = available
    result["components"] = {
        "momentum": {
            "intervals": {
                tf: item.get("components", {}).get("momentum")
                for tf, item in available.items()
            }
        },
        "divergence": {
            "intervals": {
                tf: item.get("components", {}).get("divergence")
                for tf, item in available.items()
            }
        },
    }
    return result


def evaluate_market(analysis, btc_bias="MIXED", config=None):
    if not isinstance(analysis, dict):
        raise ValueError("analysis must be a dictionary")

    timestamps = analysis.get("timestamps") or {}
    evidence = {}

    mtf = analysis.get("multi_timeframe")
    evidence["multi_timeframe"] = (
        adapt_multi_timeframe(mtf, timestamps.get("multi_timeframe"))
        if mtf is not None else _missing("MTF data unavailable")
    )

    liquidity = analysis.get("liquidity")
    evidence["liquidity"] = (
        adapt_liquidity(
            liquidity,
            analysis.get("liquidity_timeframe", "15m"),
            timestamps.get("liquidity"),
        )
        if liquidity is not None else _missing("Liquidity data unavailable")
    )

    indicators = analysis.get("indicators_by_interval") or {}
    evidence["rsi_divergence"] = _combine_rsi(
        indicators,
        timestamps.get("indicators", {}),
    )

    frvp = analysis.get("frvp")
    current_close = analysis.get("current_close")

    evidence["volume_profile"] = (
        adapt_frvp(frvp, current_close, timestamps.get("frvp"))
        if frvp is not None and current_close is not None
        else _missing("FRVP or current price unavailable")
    )

    daily = analysis.get("daily_levels")
    evidence["daily_levels"] = (
        adapt_daily_levels(daily, current_close, timestamps.get("daily_levels"))
        if daily is not None and current_close is not None
        else _missing("Daily levels or current price unavailable")
    )

    premium_discount = analysis.get("premium_discount")
    evidence["premium_discount"] = (
        adapt_premium_discount(
            premium_discount,
            timestamps.get("premium_discount"),
        )
        if premium_discount is not None
        else _missing("Premium/discount data unavailable")
    )

    elliott_by_interval = analysis.get("elliott_by_interval") or {}
    legacy_elliott_input = False

    # Backward compatibility: a legacy single Elliott input is treated
    # as a complete single-interval evaluation.
    if not elliott_by_interval and analysis.get("elliott") is not None:
        elliott_by_interval = {"15m": analysis["elliott"]}
        legacy_elliott_input = True

    expected_intervals = ("15m",) if legacy_elliott_input else ELLIOTT_TFS
    elliott_items = []

    for interval in expected_intervals:
        item = elliott_by_interval.get(interval)
        if item is not None:
            elliott_items.append(
                (interval, adapt_elliott(
                    item, timestamps.get("elliott", {}).get(interval)
                    if isinstance(timestamps.get("elliott"), dict)
                    else timestamps.get("elliott")
                ))
            )

    valid_elliott = [
        (interval, item) for interval, item in elliott_items
        if item["status"] != "MISSING"
    ]

    coverage_fraction = len(valid_elliott) / len(expected_intervals)

    if not valid_elliott:
        evidence["elliott_wave"] = _missing(
            "No Elliott candidate in configured timeframes"
        )
        evidence["elliott_wave"]["timeframe"] = "/".join(ELLIOTT_TFS)
        evidence["elliott_wave"]["interval_breakdown"] = {
            interval: next(
                (
                    item for tf, item in elliott_items
                    if tf == interval
                ),
                _missing(f"No Elliott data for {interval}"),
            )
            for interval in ELLIOTT_TFS
        }
    else:
        long_strength = sum(
            item["long_strength"] for _, item in valid_elliott
        ) / len(valid_elliott)
        short_strength = sum(
            item["short_strength"] for _, item in valid_elliott
        ) / len(valid_elliott)

        if coverage_fraction < 1.0:
            status = "PARTIAL"
        else:
            status = (
                "PASS" if long_strength != short_strength else "NEUTRAL"
            )

        evidence["elliott_wave"] = {
            "status": status,
            "long_strength": long_strength,
            "short_strength": short_strength,
            "coverage_fraction": coverage_fraction,
            "reason": " | ".join(
                f"{interval}: {item['reason']}"
                for interval, item in valid_elliott
            ) + (
                f" | Partial coverage: {len(valid_elliott)}/"
                f"{len(expected_intervals)} intervals"
                if coverage_fraction < 1.0 else ""
            ),
            "timeframe": "/".join(
                interval for interval, _ in valid_elliott
            ),
            "source_timestamp": None,
            "interval_breakdown": {
                interval: next(
                    (
                        item for tf, item in elliott_items
                        if tf == interval
                    ),
                    _missing(f"No Elliott data for {interval}"),
                )
                for interval in ELLIOTT_TFS
            },
        }

    if set(evidence) != set(CRITERIA):
        raise RuntimeError("Evaluator criteria mismatch")

    result = score_evaluation(
        evidence,
        btc_bias=btc_bias,
        config=config,
    )

    return {
        **result,
        "evidence": evidence,
    }
