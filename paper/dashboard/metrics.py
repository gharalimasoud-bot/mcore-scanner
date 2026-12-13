"""Common fee, fill and equity conventions for the comparison reader."""
from dataclasses import dataclass
import heapq
import json
import math
import re

FEE = 0.0008
TARGET = re.compile(r"TP([1-9][0-9]*)$")
VOID = "VOIDED_STOP_TOO_WIDE"


@dataclass(frozen=True)
class Fill:
    time: int
    quantity: float
    price: float
    fee: float
    kind: str


@dataclass
class Trade:
    row: dict
    sign: int
    quantity: float
    rate: float
    entry_fee: float | None
    fills: list[Fill]
    complete: bool

    @property
    def entry(self):
        return self.row["entry_price"]

    @property
    def active(self):
        return self.row["status"] == "ACTIVE"

    def values(self, fills=None):
        fills = self.fills if fills is None else fills
        if not self.complete:
            return None, None, None, None
        volume = min(self.quantity, sum(f.quantity for f in fills))
        allocated_fee = self.entry_fee * volume / self.quantity
        gross = sum(self.sign * (f.price - self.entry) * f.quantity for f in fills)
        exit_fees = sum(f.fee for f in fills)
        return gross, gross - allocated_fee - exit_fees, self.entry_fee + exit_fees, self.quantity - volume

    def unrealized(self, mark, remaining):
        if remaining is None:
            return None
        if remaining <= 1e-10:
            return 0.0
        if mark is None:
            return None
        return remaining * (self.sign * (mark - self.entry) - self.entry_fee / self.quantity - self.rate * mark)

    def rr(self, net):
        stop = self.row["initial_stop"]
        if not self.complete or stop is None or net is None:
            return None
        risk = self.quantity * abs(self.entry - stop) + self.entry_fee + self.rate * self.quantity * stop
        return net / risk if risk > 0 else None


def b_fills(row, events, rate):
    fills = []
    remaining = row["initial_quantity"]
    for event in events:
        kind = event["event_type"]
        price = event["price"]
        if event["pnl"] is None or price is None:
            continue
        if TARGET.fullmatch(kind):
            details = json.loads(event["details_json"] or "{}")
            total = details.get("closed_quantity")
            quantity = remaining / 2 if total is None else remaining - (row["initial_quantity"] - total)
        elif kind in ("STOP_LOSS", "EMERGENCY_STOP", "MANUAL_CLOSE", "HARD_LOSS", "FALLBACK_STOP_TOUCH"):
            quantity = remaining
        else:
            continue
        if not math.isfinite(quantity) or quantity <= 0 or quantity > remaining + 1e-10:
            return []
        fills.append(Fill(event["timestamp_ms"], quantity, price, quantity * price * rate, kind))
        remaining -= quantity
    return fills


def make_trade(row, variant, executions, events, rate=FEE):
    sign = 1 if row["direction"] == "LONG" else -1
    quantity = row["initial_quantity"]
    if row["status"] == VOID:
        return Trade(row, sign, quantity, rate, 0.0, [], True)
    if variant != "lab-c":
        entry_fee = quantity * row["entry_price"] * rate
        fills = b_fills(row, events, rate)
    else:
        entries = [item for item in executions if item["side"] == "ENTRY"]
        entry_fee = entries[0]["estimated_fee"] if len(entries) == 1 else None
        fills = [Fill(item["timestamp_ms"], item["quantity"], item["price"], item["estimated_fee"],
                      item["execution_key"].split(":", 1)[0])
                 for item in executions if item["side"] == "EXIT"]
    complete = (quantity > 0 and entry_fee is not None
                and math.isclose(sum(f.quantity for f in fills), quantity - row["remaining_quantity"],
                                 abs_tol=1e-8, rel_tol=1e-8))
    # Independently validate B's inferred fill accounting against its stored net.
    trade = Trade(row, sign, quantity, rate, entry_fee, fills, complete)
    if variant != "lab-c" and complete:
        _, net, _, _ = trade.values()
        trade.complete = math.isclose(net, row["realized_pnl"], abs_tol=1e-7, rel_tol=1e-8)
    return trade


def strict_sum(values):
    values = list(values)
    return None if any(x is None for x in values) else sum(values)


def equity_curve(trades, timestamps, initial, mark):
    if initial is None:
        return []
    opened = sorted((t for t in trades if t.row["status"] != VOID),
                    key=lambda t: t.row["opened_at_ms"])
    index = 0
    active = {}
    pending = []
    realized = 0.0
    missing = False
    result = []
    for stamp in timestamps:
        while index < len(opened) and opened[index].row["opened_at_ms"] <= stamp:
            trade = opened[index]
            identifier = trade.row["trade_id"]
            index += 1
            if not trade.complete:
                missing = True
                continue
            active[identifier] = (trade, trade.quantity)
            for i, fill in enumerate(trade.fills):
                heapq.heappush(pending, (fill.time, identifier, i, fill))
        while pending and pending[0][0] <= stamp:
            _, identifier, _, fill = heapq.heappop(pending)
            trade, remaining = active[identifier]
            realized += trade.sign * (fill.price - trade.entry) * fill.quantity
            realized -= trade.entry_fee / trade.quantity * fill.quantity + fill.fee
            remaining -= fill.quantity
            if remaining <= 1e-10:
                del active[identifier]
            else:
                active[identifier] = (trade, remaining)
        unrealized = strict_sum(t.unrealized(mark(t.row["symbol"], stamp), qty)
                               for t, qty in active.values())
        result.append([stamp, None if missing or unrealized is None else initial + realized + unrealized])
    return result


def summarize(trades, initial, marks, curve):
    trades = [t for t in trades if t.row["status"] != VOID]
    data = [(t, *t.values()) for t in trades]
    gross = strict_sum(row[1] for row in data)
    net = strict_sum(row[2] for row in data)
    fees = strict_sum(row[3] for row in data)
    unrealized = strict_sum(t.unrealized(marks.get(t.row["symbol"]), remaining)
                            for t, _, _, _, remaining in data if t.active)
    balance = None if initial is None or net is None else initial + net
    equity = None if balance is None or unrealized is None else balance + unrealized
    closed = [(t, pnl) for t, _, pnl, _, _ in data if not t.active]
    known = all(pnl is not None for _, pnl in closed)
    wins = [pnl for _, pnl in closed if pnl is not None and pnl > 1e-10]
    losses = [pnl for _, pnl in closed if pnl is not None and pnl < -1e-10]
    rr = [value for t, pnl in closed if (value := t.rr(pnl)) is not None]
    peak, drawdown = initial, None
    if initial is not None and len(curve) > 1 and all(value is not None for _, value in curve):
        drawdown = 0.0
        for _, value in curve:
            peak = max(peak, value)
            if peak:
                drawdown = max(drawdown, (peak - value) / peak * 100)
    return {
        "initial": initial, "balance": balance, "equity": equity, "gross": gross, "net": net,
        "unrealized": unrealized, "fees": fees,
        "net_return": (equity / initial - 1) * 100 if initial and equity is not None else None,
        "win_rate": len(wins) * 100 / len(closed) if known and closed else None,
        "profit_factor": sum(wins) / -sum(losses) if known and losses else None,
        "profit_factor_unbounded": bool(known and wins and not losses), "drawdown": drawdown,
        "average_win": sum(wins) / len(wins) if known and wins else None,
        "average_loss": sum(losses) / len(losses) if known and losses else None,
        "realized_rr": sum(rr) / len(rr) if rr else None, "rr_sample": len(rr),
        "active": sum(t.active for t in trades), "closed": len(closed),
    }
