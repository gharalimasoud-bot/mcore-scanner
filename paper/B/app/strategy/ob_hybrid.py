"""M-CORE v0.93 Hybrid Order Block strategy core.

Pure strategy logic: no exchange/API/database side effects.
All candles must be closed candles. Pivot confirmation uses two closed right-side
candles, so no future candle is read before it has actually closed.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Optional

Direction = Literal["LONG", "SHORT"]

PIVOT_LEFT = 2
PIVOT_RIGHT = 2
ATR_PERIOD = 14
ATR_BUFFER_MULTIPLIER = 0.2
MAX_STOP_DISTANCE_ATR = 5.0
MAX_OB_CANDLES_BEFORE_BOS = 5
MIN_DISPLACEMENT_ATR = 1.0
EXTERNAL_SWING_ATR = 1.5
MIN_SCORE = 50.0  # minimum structural score: BOS + displacement + freshness
TARGET_RR = (1.2, 1.4, 1.6, 1.8)
PAPER_FEE_RATE = 0.0008


def net_target_prices(reference: float, stop: float, sign: float, fee_rate: float) -> list[float]:
    distance = abs(reference - stop)
    if not fee_rate:
        return [reference + sign * distance * rr for rr in TARGET_RR]
    risk_per_unit = distance + fee_rate * (reference + stop)
    return [
        (reference * (1 + sign * fee_rate) + sign * rr * risk_per_unit)
        / (1 - sign * fee_rate)
        for rr in TARGET_RR
    ]
LEVERAGE = 10.0

SWING_MIN_ATR = {"1m": 0.5, "5m": 0.7, "15m": 0.8, "1h": 1.0, "4h": 1.0}
TIMEFRAME_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}


@dataclass(frozen=True)
class Candle:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def body_high(self) -> float:
        return max(self.open, self.close)

    @property
    def body_low(self) -> float:
        return min(self.open, self.close)

    @property
    def body_size(self) -> float:
        return abs(self.close - self.open)

    @property
    def bullish(self) -> bool:
        return self.close > self.open

    @property
    def bearish(self) -> bool:
        return self.close < self.open


@dataclass(frozen=True)
class Swing:
    kind: Literal["HIGH", "LOW"]
    price: float
    pivot_timestamp: int
    confirmed_timestamp: int
    atr_at_pivot: float
    external: bool


@dataclass
class OrderBlock:
    ob_id: str
    symbol: str
    direction: Direction
    high: float
    low: float
    created_at: int
    bos_swing_price: float
    score: float
    score_parts: dict[str, float]
    touch_count: int = 0
    invalidated: bool = False
    confirmation_at: Optional[int] = None
    entry_price: Optional[float] = None

    @property
    def entry(self) -> float:
        return self.high if self.direction == "LONG" else self.low

    @property
    def quality_score(self) -> float:
        return max(0.0, self.score - max(0, self.touch_count - 1) * 20.0)


def calculate_initial_stop(direction: Direction, swing: Swing, ob: OrderBlock, atr_1m: float) -> Optional[float]:
    buffer = max(0.0, atr_1m) * ATR_BUFFER_MULTIPLIER
    if direction == "LONG":
        return min(swing.price, ob.low) - buffer
    return max(swing.price, ob.high) + buffer


def calculate_cycle_stop(direction: Direction, swing: Swing, atr_1m: float) -> Optional[float]:
    """Place a cycle stop beyond a newly confirmed swing with the ATR buffer."""
    if atr_1m <= 0:
        return None
    buffer = atr_1m * ATR_BUFFER_MULTIPLIER
    return swing.price - buffer if direction == "LONG" else swing.price + buffer


@dataclass
class Trade:
    trade_id: str
    symbol: str
    direction: Direction
    entry: float
    margin_usd: float
    leverage: float = LEVERAGE
    stop: Optional[float] = None
    initial_stop: Optional[float] = None
    stop_pending_since: Optional[int] = None
    targets: list[float] = field(default_factory=list)
    target_index: int = 0
    initial_quantity: float = 0.0
    remaining_quantity: float = 0.0
    realized_pnl: float = 0.0
    status: str = "ACTIVE"
    stop_updates: list[dict] = field(default_factory=list)
    cycle_number: int = 0
    cycle_entry_price: Optional[float] = None
    cycle_pending_since_ms: Optional[int] = None
    fee_rate: float = 0.0

    def __post_init__(self) -> None:
        if self.entry <= 0 or self.margin_usd <= 0 or self.leverage <= 0:
            raise ValueError("entry, margin and leverage must be positive")
        self.initial_quantity = self.margin_usd * self.leverage / self.entry
        self.remaining_quantity = self.initial_quantity

    def set_initial_stop(self, stop: float, timestamp: int, reason: str) -> None:
        if self.stop is not None or self.status != "ACTIVE":
            return
        if self.direction == "LONG" and not stop < self.entry:
            raise ValueError("LONG stop must be below entry")
        if self.direction == "SHORT" and not stop > self.entry:
            raise ValueError("SHORT stop must be above entry")
        self.initial_stop = self.stop = stop
        self.stop_pending_since = None
        sign = 1.0 if self.direction == "LONG" else -1.0
        self.cycle_number = 1
        self.cycle_entry_price = self.entry
        self.targets = net_target_prices(self.entry, stop, sign, self.fee_rate)
        self.stop_updates.append({"timestamp": timestamp, "stop": stop, "reason": reason,
                                  "cycle": self.cycle_number, "reference_price": self.cycle_entry_price})

    def start_next_cycle(self, reference_price: float, new_stop: float, timestamp: int,
                         swing: Swing) -> Optional[list[float]]:
        """Start the next four-target cycle from the swing-confirmation market close."""
        if self.status != "ACTIVE" or self.cycle_pending_since_ms is None:
            return None
        if reference_price <= 0:
            return None
        if self.direction == "LONG":
            if not new_stop < reference_price or (self.stop is not None and new_stop <= self.stop):
                return None
            sign = 1.0
        else:
            if not new_stop > reference_price or (self.stop is not None and new_stop >= self.stop):
                return None
            sign = -1.0
        risk = abs(reference_price - new_stop)
        if risk <= 0:
            return None
        new_targets = net_target_prices(reference_price, new_stop, sign, self.fee_rate)
        self.stop = new_stop
        self.cycle_number += 1
        self.cycle_entry_price = reference_price
        self.cycle_pending_since_ms = None
        self.targets.extend(new_targets)
        self.stop_updates.append({"timestamp": timestamp, "stop": new_stop,
                                  "reason": "confirmed_swing_cycle_reset", "cycle": self.cycle_number,
                                  "reference_price": reference_price, "swing_price": swing.price,
                                  "swing_timestamp": swing.pivot_timestamp, "risk": risk})
        return new_targets

    def update_stop_after_confirmed_swing(self, swing: Swing, ob: OrderBlock, atr_1m: float,
                                          recorded_at_ms: Optional[int] = None) -> Optional[float]:
        """Set a delayed initial stop only after a confirmed 1m swing exists."""
        if self.stop is not None or self.status != "ACTIVE":
            return self.stop
        candidate = calculate_initial_stop(self.direction, swing, ob, atr_1m)
        if candidate is None or atr_1m <= 0:
            return None
        if abs(self.entry - candidate) > MAX_STOP_DISTANCE_ATR * atr_1m:
            return None
        if self.direction == "LONG" and candidate >= self.entry:
            return None
        if self.direction == "SHORT" and candidate <= self.entry:
            return None
        self.set_initial_stop(candidate, recorded_at_ms if recorded_at_ms is not None else swing.confirmed_timestamp,
                              "confirmed_1m_swing_plus_ob_boundary_atr_buffer")
        return self.stop

    def process_candle(self, candle: Candle) -> list[dict]:
        """Process one chronological closed 1m candle; stop wins same-candle ties."""
        events: list[dict] = []
        if self.status != "ACTIVE":
            return events
        if self.stop is not None:
            stop_hit = (
                candle.body_high < self.stop
                if self.direction == "LONG"
                else candle.body_low > self.stop
            )
            if stop_hit:
                pnl = self._close_fraction(1.0, candle.close)
                self.status = "STOPPED OUT"
                events.append({"type": "STOP_LOSS", "timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                               "price": candle.close, "pnl": pnl})
                return events

        while self.target_index < len(self.targets):
            target = self.targets[self.target_index]
            hit = candle.high >= target if self.direction == "LONG" else candle.low <= target
            if not hit:
                break
            global_index = self.target_index + 1
            cycle_position = ((global_index - 1) % len(TARGET_RR)) + 1
            cycle_number = ((global_index - 1) // len(TARGET_RR)) + 1
            pnl = self._close_fraction(0.5, target)
            events.append({"type": f"TP{global_index}", "timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                           "price": target, "pnl": pnl,
                           "closed_quantity": self.initial_quantity - self.remaining_quantity,
                           "cycle": cycle_number, "cycle_target": cycle_position,
                           "rr": TARGET_RR[cycle_position - 1]})
            self.target_index += 1
            if cycle_position == 1 and self.stop is not None:
                self.stop = self.cycle_entry_price
                self.stop_updates.append({"timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                                          "stop": self.stop, "reason": "cycle_tp1_to_entry",
                                          "cycle": cycle_number})
                events.append({"type": "STOP_TO_ENTRY", "timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                               "stop": self.stop, "cycle": cycle_number})
            elif cycle_position == 3 and self.stop is not None:
                first_target_index = (cycle_number - 1) * len(TARGET_RR)
                self.stop = self.targets[first_target_index]
                self.stop_updates.append({"timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                                          "stop": self.stop, "reason": "cycle_tp3_to_tp1",
                                          "cycle": cycle_number})
                events.append({"type": "STOP_TO_TP1", "timestamp": candle.timestamp + TIMEFRAME_MS["1m"],
                               "stop": self.stop, "cycle": cycle_number})
            if cycle_position == 4:
                self.cycle_pending_since_ms = candle.timestamp + TIMEFRAME_MS["1m"]
                events.append({"type": "CYCLE_COMPLETED", "timestamp": self.cycle_pending_since_ms,
                               "cycle": cycle_number, "remaining_quantity": self.remaining_quantity,
                               "awaiting": "CONFIRMED_SWING"})
            if self.remaining_quantity <= 1e-12:
                self.remaining_quantity = 0.0
                self.status = "TARGET HIT"
                events.append({"type": "TRADE_CLOSED", "timestamp": candle.timestamp + TIMEFRAME_MS["1m"]})
                break
            # A new cycle may only be created after a later swing is confirmed.
            if cycle_position == 4:
                break
        return events

    def _close_fraction(self, fraction: float, price: float) -> float:
        qty = self.remaining_quantity if fraction >= 1.0 else self.remaining_quantity * fraction
        pnl = net_pnl(self.entry, price, self.direction, qty, self.fee_rate)
        self.remaining_quantity -= qty
        self.realized_pnl += pnl
        if self.remaining_quantity < 1e-12:
            self.remaining_quantity = 0.0
        return pnl


def net_pnl(entry: float, exit_price: float, direction: Direction, quantity: float,
            fee_rate: float) -> float:
    sign = 1.0 if direction == "LONG" else -1.0
    return quantity * (sign * (exit_price - entry) - fee_rate * (entry + exit_price))


def true_range(candles: list[Candle]) -> list[float]:
    out = []
    previous_close = None
    for c in candles:
        if previous_close is None:
            tr = c.high - c.low
        else:
            tr = max(c.high - c.low, abs(c.high - previous_close), abs(c.low - previous_close))
        out.append(max(0.0, tr))
        previous_close = c.close
    return out


def atr(candles: list[Candle], period: int = ATR_PERIOD) -> Optional[float]:
    values = true_range(candles)
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def confirmed_pivots(candles: list[Candle], timeframe: str) -> list[Swing]:
    """Return confirmed 2/2 pivots; the final two candles are right-side proof."""
    if timeframe not in SWING_MIN_ATR or len(candles) < PIVOT_LEFT + PIVOT_RIGHT + 1:
        return []
    tr = true_range(candles)
    result: list[Swing] = []
    for i in range(PIVOT_LEFT, len(candles) - PIVOT_RIGHT):
        left = candles[i-PIVOT_LEFT:i]
        right = candles[i+1:i+1+PIVOT_RIGHT]
        c = candles[i]
        local_atr_values = tr[max(0, i-ATR_PERIOD+1):i+1]
        if not local_atr_values:
            continue
        atr_value = sum(local_atr_values) / len(local_atr_values)
        high_pivot = c.high > max(x.high for x in left) and c.high >= max(x.high for x in right)
        low_pivot = c.low < min(x.low for x in left) and c.low <= min(x.low for x in right)
        # Swing size is measured against the opposite extreme in the 2+2 window.
        window = left + [c] + right
        amplitude = max(x.high for x in window) - min(x.low for x in window)
        if amplitude < SWING_MIN_ATR[timeframe] * atr_value:
            continue
        confirmed = candles[i + PIVOT_RIGHT].timestamp + TIMEFRAME_MS[timeframe]
        if high_pivot:
            result.append(Swing("HIGH", c.high, c.timestamp, confirmed, atr_value,
                               amplitude >= EXTERNAL_SWING_ATR * atr_value))
        if low_pivot:
            result.append(Swing("LOW", c.low, c.timestamp, confirmed, atr_value,
                               amplitude >= EXTERNAL_SWING_ATR * atr_value))
    return result


def score_ob(*, sweep: bool, fvg: bool, m15_confluence: bool = False,
             h1_confluence: bool = False, fresh: bool = True,
             htf_aligned: Optional[bool] = None,
             overlap: Optional[bool] = None) -> tuple[float, dict[str, float]]:
    """Score a 5m-primary OB; higher-timeframe confluence is optional.

    BOS, displacement and freshness form the 5m structural baseline (50 points).
    A missing 15m/1h OB never rejects an otherwise valid 5m setup.
    Legacy keyword arguments are accepted for compatibility with older callers.
    """
    if htf_aligned is not None:
        h1_confluence = bool(htf_aligned)
    if overlap is not None:
        m15_confluence = bool(overlap)
    parts = {
        "5m_bos": 20.0,
        "5m_displacement": 20.0,
        "liquidity_sweep": 15.0 if sweep else 0.0,
        "fvg": 10.0 if fvg else 0.0,
        "15m_confluence": 10.0 if m15_confluence else 0.0,
        "1h_confluence": 15.0 if h1_confluence else 0.0,
        "freshness": 10.0 if fresh else 0.0,
    }
    return min(100.0, sum(parts.values())), parts


def confirmation_body_percent(candle: Candle, direction: Direction, boundary: float) -> float:
    """Percent of real body outside the OB's breakout edge, in trade direction."""
    body = candle.body_size
    if body <= 0:
        return 0.0
    if direction == "LONG":
        outside = max(0.0, candle.body_high - max(candle.body_low, boundary))
        return min(100.0, 100.0 * outside / body) if candle.bullish and candle.close > boundary else 0.0
    outside = max(0.0, min(candle.body_high, boundary) - candle.body_low)
    return min(100.0, 100.0 * outside / body) if candle.bearish and candle.close < boundary else 0.0


def ob_invalidated(ob: OrderBlock, candle: Candle) -> bool:
    """Close beyond the far OB boundary invalidates; wick alone does not."""
    return candle.close < ob.low if ob.direction == "LONG" else candle.close > ob.high


def register_ob_touch(ob: OrderBlock, candle: Candle) -> bool:
    if ob.invalidated or candle.high < ob.low or candle.low > ob.high:
        return False
    ob.touch_count += 1
    if ob.touch_count >= 4:
        ob.invalidated = True
    return True

@dataclass(frozen=True)
class BOSResult:
    direction: Direction
    candle: Candle
    swing: Swing
    displacement_atr: float
    ob_candle: Candle
    has_fvg: bool
    has_sweep: bool


def detect_latest_bos(candles: list[Candle], timeframe: str) -> Optional[BOSResult]:
    """Detect a close-through of the latest confirmed external swing with displacement."""
    if len(candles) < ATR_PERIOD + PIVOT_LEFT + PIVOT_RIGHT + 1:
        return None
    last = candles[-1]
    average = atr(candles[:-1], ATR_PERIOD)
    if not average or average <= 0:
        return None
    pivots = [p for p in confirmed_pivots(candles[:-1], timeframe)
              if p.external and p.confirmed_timestamp <= last.timestamp]
    highs = [p for p in pivots if p.kind == "HIGH"]
    lows = [p for p in pivots if p.kind == "LOW"]
    bullish = [p for p in highs if last.close > p.price]
    bearish = [p for p in lows if last.close < p.price]
    direction: Optional[Direction] = None
    swing: Optional[Swing] = None
    if bullish and last.bullish and last.body_size >= MIN_DISPLACEMENT_ATR * average:
        direction, swing = "LONG", max(bullish, key=lambda p: p.pivot_timestamp)
    elif bearish and last.bearish and last.body_size >= MIN_DISPLACEMENT_ATR * average:
        direction, swing = "SHORT", max(bearish, key=lambda p: p.pivot_timestamp)
    if direction is None or swing is None:
        return None

    bos_index = len(candles) - 1
    start = max(0, bos_index - MAX_OB_CANDLES_BEFORE_BOS)
    ob_candle = None
    for c in reversed(candles[start:bos_index]):
        if direction == "LONG" and c.bearish:
            ob_candle = c
            break
        if direction == "SHORT" and c.bullish:
            ob_candle = c
            break
    if ob_candle is None:
        return None

    has_fvg = False
    if len(candles) >= 3:
        c0, c2 = candles[-3], candles[-1]
        has_fvg = (c2.low > c0.high) if direction == "LONG" else (c2.high < c0.low)
    # Sweep is a wick beyond the BOS swing followed by a close back on its inner side,
    # within the three candles immediately preceding the displacement candle.
    recent = candles[max(0, bos_index - 3):bos_index]
    if direction == "LONG":
        liquidity_swings = [p for p in lows if p.confirmed_timestamp <= last.timestamp]
        sweep_level = max(liquidity_swings, key=lambda p: p.pivot_timestamp).price if liquidity_swings else None
        has_sweep = bool(sweep_level is not None and any(c.low < sweep_level and c.close > sweep_level for c in recent))
    else:
        liquidity_swings = [p for p in highs if p.confirmed_timestamp <= last.timestamp]
        sweep_level = max(liquidity_swings, key=lambda p: p.pivot_timestamp).price if liquidity_swings else None
        has_sweep = bool(sweep_level is not None and any(c.high > sweep_level and c.close < sweep_level for c in recent))
    return BOSResult(direction, last, swing, last.body_size / average,
                    ob_candle, has_fvg, has_sweep)


def detect_recent_bos(candles: list[Candle], timeframe: str,
                      max_age_candles: int) -> Optional[BOSResult]:
    """Find the newest still-valid BOS/OB within a bounded closed-candle window."""
    if timeframe not in TIMEFRAME_MS or max_age_candles < 1:
        return None
    earliest_end = max(ATR_PERIOD + PIVOT_LEFT + PIVOT_RIGHT + 1,
                       len(candles) - max_age_candles)
    for end in range(len(candles), earliest_end - 1, -1):
        prefix = candles[:end]
        candidate = detect_latest_bos(prefix, timeframe)
        if candidate is None:
            continue
        later = [c for c in candles if c.timestamp > candidate.candle.timestamp]
        invalidated = any(
            c.close < candidate.ob_candle.low
            if candidate.direction == "LONG"
            else c.close > candidate.ob_candle.high
            for c in later
        )
        if not invalidated:
            return candidate
    return None


def _has_overlapping_confluence(primary: BOSResult, higher: Optional[BOSResult]) -> bool:
    if higher is None or higher.direction != primary.direction:
        return False
    high = min(primary.ob_candle.high, higher.ob_candle.high)
    low = max(primary.ob_candle.low, higher.ob_candle.low)
    return high > low


def build_hybrid_ob(symbol: str, *, candles_5m: list[Candle],
                    candles_15m: list[Candle], candles_1h: list[Candle]) -> Optional[OrderBlock]:
    """Build setups from 5m BOS/OB; 15m and 1h only add optional confluence."""
    primary = detect_latest_bos(candles_5m, "5m")
    if primary is None:
        return None

    refine_15m = detect_recent_bos(candles_15m, "15m", max_age_candles=16)
    context_1h = detect_recent_bos(candles_1h, "1h", max_age_candles=24)
    m15_confluence = _has_overlapping_confluence(primary, refine_15m)
    h1_confluence = _has_overlapping_confluence(primary, context_1h)

    score, parts = score_ob(
        sweep=primary.has_sweep,
        fvg=primary.has_fvg,
        m15_confluence=m15_confluence,
        h1_confluence=h1_confluence,
        fresh=True,
    )
    # A structurally valid 5m OB is eligible even without HTF confluence.
    if score < MIN_SCORE:
        return None

    ob_id = f"{symbol}:{primary.direction}:{primary.ob_candle.timestamp}"
    return OrderBlock(
        ob_id=ob_id,
        symbol=symbol,
        direction=primary.direction,
        high=primary.ob_candle.high,
        low=primary.ob_candle.low,
        created_at=primary.candle.timestamp + TIMEFRAME_MS["5m"],
        bos_swing_price=primary.swing.price,
        score=score,
        score_parts=parts,
        entry_price=primary.ob_candle.high if primary.direction == "LONG" else primary.ob_candle.low,
    )
