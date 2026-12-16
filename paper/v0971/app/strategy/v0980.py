"""M-CORE v0.980: deterministic paper-only strategy primitives.

All timestamps are UTC milliseconds. Candle inputs must be closed, contiguous
and ordered. No exchange order API, IO, global database or background task.
"""
from dataclasses import dataclass, field
from math import isfinite
from typing import Optional
from app.strategy.ob_hybrid import (
    Candle, OrderBlock, atr, confirmed_pivots, detect_latest_bos,
    detect_recent_bos, score_ob,
)

HOUR = 3_600_000
M15 = 900_000
H4 = 14_400_000
TTL = 12 * HOUR
FEE = 0.0008
MARGIN = 0.05
LEVERAGE = 5
MAX_POSITIONS = 4
HARD_LOSS = 0.25
MIN_RR = 1.5
QUOTE_AGE = 5_000


def sign_of(direction):
    if direction not in ("LONG", "SHORT"):
        raise ValueError("invalid direction")
    return 1 if direction == "LONG" else -1


def closed_prefix(candles, interval, now):
    rows = [c for c in candles if c.timestamp + interval <= now]
    if any(not all(isfinite(x) for x in (c.open, c.high, c.low, c.close))
           or not 0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high
           for c in rows):
        raise ValueError("invalid OHLC")
    if any(b.timestamp - a.timestamp != interval for a, b in zip(rows, rows[1:])):
        raise ValueError("noncontiguous candles")
    return rows


def score_gate(direction_score, ob_score):
    return (direction_score is not None and isfinite(direction_score)
            and isfinite(ob_score) and 60 <= direction_score <= 100
            and 60 <= ob_score <= 100 and direction_score + ob_score >= 100)


def overlapping(a, b):
    return (b is not None and a.direction == b.direction
            and max(a.ob_candle.low, b.ob_candle.low)
            <= min(a.ob_candle.high, b.ob_candle.high))


@dataclass
class Setup:
    ob: OrderBlock
    direction_score: float
    retest_at: Optional[int] = None
    mss_at: Optional[int] = None
    mss_level: Optional[float] = None
    last_m15: Optional[int] = None
    invalidated: bool = False
    consumed: set = field(default_factory=set)

    @property
    def expires(self):
        return self.ob.created_at + TTL


def build_setup(symbol, h1, h4, now, scores):
    """Reuse v0.971 BOS, OB and scoring logic, promoting confluence to 4h."""
    h1 = closed_prefix(h1, HOUR, now)
    h4 = closed_prefix(h4, H4, now)
    if not h1 or h1[-1].timestamp + HOUR != now:
        return None
    bos = detect_latest_bos(h1, "1h")
    if bos is None:
        return None
    s = sign_of(bos.direction)
    if s * (h1[-2].close - bos.swing.price) > 0:
        return None  # Already beyond this swing before this candle.
    context = detect_recent_bos(h4, "4h", 24)
    # The other confluence is supplied by the closed 15m series in score_setup.
    return bos, context


def make_setup(symbol, h1, h4, m15, now, scores):
    result = build_setup(symbol, h1, h4, now, scores)
    if result is None:
        return None
    bos, context = result
    m15 = closed_prefix(m15, M15, now)
    lower = detect_recent_bos(m15, "15m", 16)
    score, parts = score_ob(sweep=bos.has_sweep, fvg=bos.has_fvg,
                           m15_confluence=overlapping(bos, lower),
                           h1_confluence=overlapping(bos, context), fresh=True)
    parts = {{"5m_bos":"1h_bos", "5m_displacement":"1h_displacement",
              "1h_confluence":"4h_confluence"}.get(k, k):v for k,v in parts.items()}
    direction_score = scores.get(bos.direction)
    if not score_gate(direction_score, score):
        return None
    c = bos.ob_candle
    later = [x for x in h1 if c.timestamp < x.timestamp < bos.candle.timestamp]
    if any((x.close < c.low if bos.direction == "LONG" else x.close > c.high) for x in later):
        return None
    ob = OrderBlock(f"{symbol}:{bos.direction}:{c.timestamp}", symbol,
                    bos.direction, c.high, c.low, now, bos.swing.price,
                    score, parts)
    return Setup(ob, direction_score)


def advance_setup(setup, candles, now):
    """Process each subsequent closed 15m candle exactly once, causally."""
    rows = closed_prefix(candles, M15, now)
    ob = setup.ob
    if setup.invalidated or now >= setup.expires:
        setup.invalidated = True
        return
    s = sign_of(ob.direction)
    for i, c in enumerate(rows):
        if c.timestamp < ob.created_at or (setup.last_m15 is not None
                                          and c.timestamp <= setup.last_m15):
            continue
        if setup.last_m15 is not None and c.timestamp != setup.last_m15 + M15:
            raise ValueError("missing setup candle")
        if setup.last_m15 is None and c.timestamp != ob.created_at:
            raise ValueError("missing initial setup candle")
        setup.last_m15 = c.timestamp
        close_at = c.timestamp + M15
        if close_at >= setup.expires or (s == 1 and c.close < ob.low) or (s == -1 and c.close > ob.high):
            setup.invalidated = True
            return
        if c.low <= ob.entry <= c.high:
            ob.touch_count += 1
            if ob.touch_count >= 4:
                setup.invalidated = True
                return
        if setup.retest_at is None and ob.low <= c.close <= ob.high:
            setup.retest_at = close_at
            continue
        if setup.retest_at is None or setup.mss_at is not None or c.timestamp < setup.retest_at:
            continue
        # MSS: close-through of a confirmed internal pivot from the pullback.
        pivots = [p for p in confirmed_pivots(rows[:i], "15m")
                  if p.kind == ("HIGH" if s == 1 else "LOW")
                  and ob.created_at <= p.pivot_timestamp
                  and p.confirmed_timestamp <= c.timestamp]
        if pivots and i:
            p = max(pivots, key=lambda x:x.pivot_timestamp)
            if s * (rows[i-1].close-p.price) <= 0 < s * (c.close-p.price):
                setup.mss_at, setup.mss_level = close_at, p.price


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    event_ms: int
    received_ms: int

    def valid(self, now):
        return (isfinite(self.bid) and isfinite(self.ask) and 0 < self.bid <= self.ask
                and 0 <= self.received_ms-self.event_ms <= QUOTE_AGE
                and 0 <= now-self.received_ms <= QUOTE_AGE)


def entry_price(setup, model, previous, current, now):
    if model not in ("Main", "Lab"):
        raise ValueError("invalid model")
    if setup.invalidated or model in setup.consumed or now >= setup.expires:
        return None
    if not current.valid(now) or setup.retest_at is None:
        return None
    if setup.last_m15 != current.event_ms // M15 * M15 - M15:
        return None  # No entries before closed-candle catch-up.
    s = sign_of(setup.ob.direction)
    price = current.ask if s == 1 else current.bid
    if model == "Lab":
        if setup.mss_at is not None and current.event_ms > setup.mss_at:
            if s*(price-setup.mss_level) >= 0 and s*(price-setup.ob.entry) >= 0:
                return price
        return None
    if previous is None or not previous.valid(now):
        return None
    if not setup.retest_at <= previous.event_ms < current.event_ms < setup.expires:
        return None
    before = previous.ask if s == 1 else previous.bid
    edge = setup.ob.entry
    if s*(before-edge) <= 0 < s*(price-edge):
        return price  # executable quote, never fictitious boundary fill
    return None


def net_per_unit(entry, exit_price, direction):
    return sign_of(direction)*(exit_price-entry)-FEE*(entry+exit_price)


def breakeven(entry, direction):
    s = sign_of(direction)
    return entry*(s+FEE)/(s-FEE)


@dataclass(frozen=True)
class Plan:
    direction: str
    entry: float
    stop: float
    targets: tuple
    margin: float
    quantity: float
    risk: float


def plan_result(setup, entry, equity, m15, h1, h4, now, risk_margin_fraction):
    """Proposed structural exit policy. No target is invented when data lacks one."""
    if not 0 < risk_margin_fraction <= HARD_LOSS:
        raise ValueError("risk fraction must be explicitly configured")
    if not isfinite(entry) or not isfinite(equity) or min(entry, equity) <= 0:
        return None, "invalid_entry_equity"
    ob = setup.ob
    s = sign_of(ob.direction)
    m15 = closed_prefix(m15, M15, now)
    h1 = closed_prefix(h1, HOUR, now)
    h4 = closed_prefix(h4, H4, now)
    if any(len(rows)<50 for rows in (m15,h1,h4)):
        return None, "insufficient_history"
    a = atr(m15)
    if not a:
        return None, "atr_unavailable"
    stop_edge = ob.low if s == 1 else ob.high
    pivots = [p for p in confirmed_pivots(m15, "15m")
              if p.kind == ("LOW" if s == 1 else "HIGH")
              and p.pivot_timestamp >= ob.created_at
              and s*(p.price-stop_edge) <= 0]
    if pivots:
        stop_edge = max(pivots, key=lambda p:p.pivot_timestamp).price
    stop = stop_edge-s*0.2*a
    if stop <= 0 or s*(entry-stop) <= 0:
        return None, "invalid_structural_stop"
    if abs(entry-stop)/entry < 0.005:
        return None, "stop_under_0_5_percent"
    margin = equity*MARGIN
    qty = margin*LEVERAGE/entry
    risk = -qty*net_per_unit(entry, stop, ob.direction)
    if risk <= 0 or risk > margin*risk_margin_fraction:
        return None, "risk_over_margin_limit"
    candidates = []
    for rows, tf in ((h1,"1h"),(h4,"4h")):
        for p in confirmed_pivots(rows, tf):
            if p.kind != ("HIGH" if s==1 else "LOW"):
                continue
            if any(s*((c.high if s==1 else c.low)-p.price)>0
                   for c in rows if c.timestamp>p.pivot_timestamp):
                continue  # consumed liquidity
            if s*(p.price-entry)>0:
                candidates.append(p.price)
        other = detect_recent_bos(rows, tf, 24)
        if other and other.direction != ob.direction:
            edge = other.ob_candle.low if s==1 else other.ob_candle.high
            if s*(edge-entry)>0:
                candidates.append(edge)
    targets = []
    for level in sorted(set(candidates), key=lambda x:s*x):
        if not targets or abs(level-targets[-1]) >= 0.1*a:
            targets.append(level)
    if len(targets)<3:
        return None, "fewer_than_three_structural_targets"
    if qty*net_per_unit(entry,targets[0],ob.direction)<MIN_RR*risk:
        return None, "first_target_below_1_5R"
    return Plan(ob.direction,entry,stop,tuple(targets[:3]),margin,qty,risk), None


def make_plan(setup, entry, equity, m15, h1, h4, now, risk_margin_fraction):
    return plan_result(setup,entry,equity,m15,h1,h4,now,risk_margin_fraction)[0]

@dataclass
class Position:
    plan: Plan
    opened_at: int
    remaining: float = field(init=False)
    realized: float = field(init=False)
    stop: float = field(init=False)
    target_index: int = 0
    status: str = "ACTIVE"
    last_event: int = -1

    def __post_init__(self):
        self.remaining = self.plan.quantity
        self.realized = -self.plan.entry*self.remaining*FEE
        self.stop = self.plan.stop

    def net(self, price):
        return self.realized+self.remaining*(sign_of(self.plan.direction)*(price-self.plan.entry)-price*FEE)

    def close(self, quantity, price):
        quantity = min(quantity,self.remaining)
        self.realized += quantity*(sign_of(self.plan.direction)*(price-self.plan.entry)-price*FEE)
        self.remaining = max(0.0,self.remaining-quantity)

    def on_quote(self, quote, now):
        if self.status!="ACTIVE" or not quote.valid(now) or quote.event_ms<=max(self.opened_at,self.last_event):
            return []
        self.last_event = quote.event_ms
        s = sign_of(self.plan.direction)
        price = quote.bid if s==1 else quote.ask
        if self.net(price)<=-HARD_LOSS*self.plan.margin or s*(price-self.stop)<=0:
            reason = "HARD_LOSS" if self.net(price)<=-HARD_LOSS*self.plan.margin else "STOP"
            self.close(self.remaining,price)
            self.status=reason
            return [(reason,price)]
        events=[]
        while self.target_index<3 and s*(price-self.plan.targets[self.target_index])>=0:
            i=self.target_index
            self.close(self.plan.quantity*(0.5 if i==0 else 0.25) if i<2 else self.remaining,price)
            self.target_index+=1
            events.append((f"TP{i+1}",price))
            if i==0:
                be=breakeven(self.plan.entry,self.plan.direction)
                self.stop=max(self.stop,be) if s==1 else min(self.stop,be)
            if i==2:
                self.status="TARGET"
        return events

    def trail(self, m15, now):
        if self.status!="ACTIVE" or self.target_index<2:
            return
        rows=closed_prefix(m15,M15,now)
        a=atr(rows)
        if not a:
            return
        s=sign_of(self.plan.direction)
        pivots=[p for p in confirmed_pivots(rows,"15m")
                if p.kind==("LOW" if s==1 else "HIGH")
                and p.pivot_timestamp>=self.opened_at]
        if pivots:
            level=max(pivots,key=lambda p:p.pivot_timestamp).price-s*0.2*a
            if s*(level-self.stop)>0 and s*(rows[-1].close-level)>0:
                self.stop=level


def admission(equity, positions, symbol):
    """Four open positions per independent paper account; one per symbol."""
    active={k:v for k,v in positions.items() if v.status=="ACTIVE"}
    return (isfinite(equity) and equity>0 and symbol not in active
            and len(active)<MAX_POSITIONS
            and sum(v.plan.margin for v in active.values())+equity*MARGIN<=equity*0.5)
