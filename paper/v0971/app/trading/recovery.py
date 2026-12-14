"""Fee-adjusted Recovery Mode thresholds for executable paper exits."""

from math import isclose

from app.trading.paper_risk import FEE_RATE

TARGET_MARGIN_FRACTION = 0.005
LOSS_MARGIN_FRACTION = 0.20


def net_liquidation_pnl(entry, sign, quantity, realized_pnl, price):
    exit_pnl = (price - entry) * sign * quantity - price * quantity * FEE_RATE
    return realized_pnl + exit_pnl


def threshold_price(entry, sign, quantity, realized_pnl, threshold):
    return ((threshold - realized_pnl) / quantity + sign * entry) / (sign - FEE_RATE)


def recovery_exit(net_pnl, margin):
    profit = TARGET_MARGIN_FRACTION * margin
    loss = -LOSS_MARGIN_FRACTION * margin
    if net_pnl >= profit or isclose(net_pnl, profit, abs_tol=1e-10, rel_tol=0):
        return "RECOVERY_TP", profit
    if net_pnl <= loss or isclose(net_pnl, loss, abs_tol=1e-10, rel_tol=0):
        return "RECOVERY_HARD_LOSS", loss
    return None, None
