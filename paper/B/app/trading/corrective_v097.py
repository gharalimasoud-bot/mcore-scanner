"""Management rules for paper trades opened through the corrective entry path."""
from math import isfinite

ENTRY_STOP_REASON = "v097_corrective_initial_stop"
TOUCH_REASONS = {"v097_tp3_entry_touch", "v097_tp4_tp1_touch"}


def uses_corrective_cycles(trade):
    return bool(trade.stop_updates and trade.stop_updates[0]["reason"] == ENTRY_STOP_REASON)


def close_on_price(trade, price, timestamp, net_pnl):
    """Apply the account loss limit before any other price-event exit."""
    liquidation = trade.realized_pnl + net_pnl(
        trade.entry, price, trade.direction, trade.remaining_quantity, trade.fee_rate,
    )
    if liquidation <= -0.25 * trade.margin_usd:
        reason = "HARD_LOSS"
    elif (uses_corrective_cycles(trade) and trade.stop_updates[-1]["reason"] in TOUCH_REASONS
          and timestamp >= trade.stop_updates[-1]["timestamp"]
          and (price <= trade.stop if trade.direction == "LONG" else price >= trade.stop)):
        reason = "FALLBACK_STOP_TOUCH"
    else:
        return []
    return [_close(trade, price, timestamp, reason)]


def _close(trade, price, timestamp, reason):
    pnl = trade._close_fraction(1.0, price)
    trade.status = "STOPPED OUT"
    return {"type": reason, "timestamp": timestamp, "price": price, "pnl": pnl}


def process_candle(trade, candle, strategy, rr, target_prices):
    """Keep candle-based target fills and choose protection at the fill timestamp."""
    timestamp = candle.timestamp + 60_000
    sign = 1 if trade.direction == "LONG" else -1
    touch = trade.stop_updates[-1]["reason"] in TOUCH_REASONS
    if not touch and (candle.body_high < trade.stop if sign == 1 else candle.body_low > trade.stop):
        return [_close(trade, candle.close, timestamp, "STOP_LOSS")]

    events = []
    if trade.cycle_pending_since_ms is not None:
        _advance_cycle(trade, candle.close, timestamp, sign, target_prices, rr, events)
        return events

    while trade.target_index < len(trade.targets):
        target = trade.targets[trade.target_index]
        extreme = candle.high if sign == 1 else candle.low
        if sign * (extreme - target) < 0:
            break
        trade.target_index += 1
        position = (trade.target_index - 1) % len(rr) + 1
        fraction = 1.0 if trade.remaining_quantity * 0.5 < 1e-12 else 0.5
        pnl = trade._close_fraction(fraction, target)
        events.append({"type": f"TP{trade.target_index}", "timestamp": timestamp,
                       "price": target, "pnl": pnl,
                       "closed_quantity": trade.initial_quantity - trade.remaining_quantity,
                       "cycle": trade.cycle_number, "cycle_target": position, "rr": rr[position - 1]})
        if trade.remaining_quantity == 0:
            trade.status = "TARGET HIT"
            events.append({"type": "TRADE_CLOSED", "timestamp": timestamp})
            break
        if position == 1:
            _tighten(trade, trade.cycle_entry_price, sign, timestamp, "v097_tp1_to_entry", events)
        if position in (3, 4):
            start = trade.target_index - position
            level = trade.targets[start + position - 3]
            candidate = strategy(trade, candle.timestamp, level, target)
            if candidate is None:
                fallback = trade.cycle_entry_price if position == 3 else trade.targets[start]
                reason = "v097_tp3_entry_touch" if position == 3 else "v097_tp4_tp1_touch"
                protected = max(fallback, trade.stop) if sign == 1 else min(fallback, trade.stop)
                _tighten(trade, protected, sign, timestamp, reason, events)
            else:
                _tighten(trade, candidate, sign, timestamp, f"v097_tp{position}_swing", events)
        if position == 4:
            trade.cycle_pending_since_ms = timestamp
            _advance_cycle(trade, candle.close, timestamp, sign, target_prices, rr, events)
            break
    return events


def _tighten(trade, candidate, sign, timestamp, reason, events):
    if sign * (candidate - trade.stop) < 0:
        return
    update = {"timestamp": timestamp, "stop": candidate, "reason": reason, "cycle": trade.cycle_number}
    trade.stop = candidate
    trade.stop_updates.append(update)
    events.append({"type": "STOP_UPDATED", **update})


def _advance_cycle(trade, reference, timestamp, sign, target_prices, rr, events):
    if sign * (reference - trade.stop) <= 0:
        return
    trade.cycle_number += 1
    trade.cycle_entry_price = reference
    trade.cycle_pending_since_ms = None
    targets = target_prices(reference, trade.stop, sign, trade.fee_rate)
    trade.targets.extend(targets)
    events.append({"type": "CYCLE_TARGETS_CREATED", "timestamp": timestamp, "price": reference,
                   "cycle": trade.cycle_number, "reference_price": reference, "stop": trade.stop,
                   "risk": abs(reference - trade.stop), "targets": targets, "rr": list(rr)})


def confirmed_cycle_stop(trade, candles, as_of, level, fill, pivots, atr, calculate_stop):
    wanted = "LOW" if trade.direction == "LONG" else "HIGH"
    sign = 1 if wanted == "LOW" else -1
    average = atr(candles, 14)
    for swing in reversed(pivots(candles, "1m")):
        if swing.kind != wanted or swing.confirmed_timestamp > as_of or sign * (swing.price - level) >= 0:
            continue
        candidate = calculate_stop(trade.direction, swing, average or swing.atr_at_pivot)
        if (candidate is not None and isfinite(candidate) and candidate > 0
                and sign * (candidate - trade.stop) >= 0 and sign * (fill - candidate) > 0):
            return candidate
    return None
