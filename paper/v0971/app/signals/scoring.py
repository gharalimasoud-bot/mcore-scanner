from dataclasses import dataclass


SCORING_VERSION = "v0971-reweighted"

CRITERIA_WEIGHTS = {
    "multi_timeframe": 25.0,
    "liquidity": 10.0,
    "rsi_divergence": 20.0,
    "volume_profile": 15.0,
    "daily_levels": 20.0,
    "premium_discount": 0.0,
    "elliott_wave": 10.0,
}

TOTAL_WEIGHT = sum(CRITERIA_WEIGHTS.values())

VALID_STATUSES = {
    "PASS",
    "PARTIAL",
    "NEUTRAL",
    "MISSING",
    "INVALID",
}


@dataclass(frozen=True)
class ScoringConfig:
    signal_threshold: float = 65.0
    btc_conflict_penalty: float = 0.0
    minimum_coverage_percent: float | None = None


def _validate_config(config):
    if not isinstance(config, ScoringConfig):
        raise ValueError("Invalid scoring config")

    if not 0 <= config.signal_threshold <= 100:
        raise ValueError("Invalid signal threshold")

    if not 0 <= config.btc_conflict_penalty <= 100:
        raise ValueError("Invalid BTC conflict penalty")

    if config.minimum_coverage_percent is not None:
        if not 0 <= config.minimum_coverage_percent <= 100:
            raise ValueError("Invalid minimum coverage")


def _validate_evidence(evidence):
    if not isinstance(evidence, dict):
        raise ValueError("Evidence must be a dictionary")

    missing_keys = {key for key, weight in CRITERIA_WEIGHTS.items() if weight} - set(evidence)
    extra_keys = set(evidence) - set(CRITERIA_WEIGHTS)

    if missing_keys:
        raise ValueError(f"Missing criteria: {sorted(missing_keys)}")

    if extra_keys:
        raise ValueError(f"Unknown criteria: {sorted(extra_keys)}")

    for key, item in evidence.items():
        if not CRITERIA_WEIGHTS[key]:
            continue
        if not isinstance(item, dict):
            raise ValueError(f"Invalid evidence: {key}")

        status = item.get("status")

        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status for {key}")

        if status == "INVALID":
            raise ValueError(f"Invalid market evidence: {key}")

        long_strength = item.get("long_strength")
        short_strength = item.get("short_strength")

        if status == "MISSING":
            if long_strength is not None or short_strength is not None:
                raise ValueError(
                    f"MISSING evidence must have None strengths: {key}"
                )
            continue

        for direction, strength in (
            ("LONG", long_strength),
            ("SHORT", short_strength),
        ):
            if (
                not isinstance(strength, (int, float))
                or isinstance(strength, bool)
                or not 0 <= strength <= 1
            ):
                raise ValueError(
                    f"Invalid {direction} strength for {key}"
                )

        if status == "NEUTRAL":
            if long_strength != 0 or short_strength != 0:
                raise ValueError(
                    f"NEUTRAL evidence must have zero strengths: {key}"
                )

        fraction = item.get("coverage_fraction", 1.0)
        if (
            not isinstance(fraction, (int, float))
            or isinstance(fraction, bool)
            or not 0 < fraction <= 1
        ):
            raise ValueError(
                f"Invalid coverage_fraction for {key}"
            )


def _calculate_direction(evidence, direction):
    earned = 0.0
    applicable_max = 0.0
    breakdown = {}

    strength_key = (
        "long_strength" if direction == "LONG"
        else "short_strength"
    )

    for key, configured_weight in CRITERIA_WEIGHTS.items():
        if not configured_weight:
            continue
        item = evidence[key]
        status = item["status"]

        if status == "MISSING":
            breakdown[key] = {
                "status": "MISSING",
                "earned_points": None,
                "max_points": None,
                "strength": None,
                "reason": item.get("reason", "Data unavailable"),
                "timeframe": item.get("timeframe"),
                "source_timestamp": item.get("source_timestamp"),
                "weight": configured_weight,
                "configured_weight": configured_weight,
                "coverage_fraction": 0.0,
                "components": item.get("components"),
                "interval_breakdown": item.get("interval_breakdown"),
            }
            continue

        strength = float(item[strength_key])
        fraction = float(item.get("coverage_fraction", 1.0))
        effective_weight = configured_weight * fraction
        points = effective_weight * strength

        earned += points
        applicable_max += effective_weight

        breakdown[key] = {
            "status": status,
            "earned_points": round(points, 4),
            "max_points": round(effective_weight, 4),
            "strength": strength,
            "reason": item.get("reason", ""),
            "timeframe": item.get("timeframe"),
            "source_timestamp": item.get("source_timestamp"),
            "weight": round(effective_weight, 4),
            "configured_weight": configured_weight,
            "coverage_fraction": round(fraction, 4),
            "components": item.get("components"),
            "interval_breakdown": item.get("interval_breakdown"),
        }

    score = (
        earned / applicable_max * 100
        if applicable_max > 0 else None
    )

    return {
        "score": round(score, 2) if score is not None else None,
        "earned_points": round(earned, 4),
        "applicable_max_points": round(applicable_max, 4),
        "configured_max_points": TOTAL_WEIGHT,
        "coverage_percent": round(
            applicable_max / TOTAL_WEIGHT * 100, 2
        ),
        "breakdown": breakdown,
    }


def score_evaluation(evidence, btc_bias="MIXED", config=None):
    if config is None:
        config = ScoringConfig()

    _validate_config(config)
    _validate_evidence(evidence)

    if btc_bias not in {"BULLISH", "BEARISH", "MIXED"}:
        raise ValueError("Invalid BTC bias")

    long_result = _calculate_direction(evidence, "LONG")
    short_result = _calculate_direction(evidence, "SHORT")

    long_adjustment = 0.0
    short_adjustment = 0.0

    if btc_bias == "BEARISH":
        long_adjustment = -config.btc_conflict_penalty
    elif btc_bias == "BULLISH":
        short_adjustment = -config.btc_conflict_penalty

    if long_result["score"] is not None:
        long_result["base_score"] = long_result["score"]
        long_result["btc_adjustment"] = long_adjustment
        long_result["score"] = round(
            max(0.0, min(100.0,
                long_result["score"] + long_adjustment
            )), 2
        )

    if short_result["score"] is not None:
        short_result["base_score"] = short_result["score"]
        short_result["btc_adjustment"] = short_adjustment
        short_result["score"] = round(
            max(0.0, min(100.0,
                short_result["score"] + short_adjustment
            )), 2
        )

    coverage = long_result["coverage_percent"]
    decision = "NOT_DECIDED"

    if long_result["applicable_max_points"] == 0:
        decision = "INSUFFICIENT_DATA"

    elif (
        config.minimum_coverage_percent is not None
        and coverage < config.minimum_coverage_percent
    ):
        decision = "INSUFFICIENT_DATA"

    else:
        long_score = long_result["score"]
        short_score = short_result["score"]
        threshold = max(70.0, config.signal_threshold)

        long_qualified = long_score is not None and long_score >= threshold
        short_qualified = short_score is not None and short_score >= threshold

        if long_qualified and short_qualified:
            decision = "CONFLICT"
        elif long_qualified and (short_score is None or long_score > short_score):
            decision = "LONG"
        elif short_qualified and (long_score is None or short_score > long_score):
            decision = "SHORT"
        elif long_qualified or short_qualified:
            decision = "CONFLICT"
        else:
            decision = "NO_SIGNAL"

    return {
        "scoring_version": SCORING_VERSION,
        "btc_bias": btc_bias,
        "coverage_percent": coverage,
        "long": long_result,
        "short": short_result,
        "decision": decision,
    }
