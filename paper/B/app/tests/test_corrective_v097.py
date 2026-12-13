import pytest

from app.strategy.ob_hybrid import Candle, TARGET_RR, Trade, net_pnl, net_target_prices
from app.trading.corrective_v097 import ENTRY_STOP_REASON, close_on_price, process_candle


@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("has_swing", [False, True])
def test_cycle_keeps_technical_risk_and_tightens_on_tp3_and_tp4(sign, has_swing):
    trade = Trade("trade", "BTC", "LONG" if sign == 1 else "SHORT", 100, 50, fee_rate=0.0008)
    trade.set_initial_stop(100 - sign * 10, 0, ENTRY_STOP_REASON)
    targets = trade.targets[:]

    def swing(trade, _opened, boundary, _fill):
        return boundary - sign * 0.1 if has_swing else None

    for index, price in enumerate(targets):
        opened = (index + 1) * 60_000
        candle = Candle(opened, price, price, price, price)
        events = process_candle(trade, candle, swing, TARGET_RR, net_target_prices)
        assert events[0]["type"] == f"TP{index + 1}"
        expected = [100, 100, targets[0] - sign * 0.1 if has_swing else 100,
                    targets[1] - sign * 0.1 if has_swing else targets[0]]
        assert trade.stop == pytest.approx(expected[index])
        assert trade.remaining_quantity == pytest.approx(trade.initial_quantity / 2 ** (index + 1))
    assert trade.cycle_number == 2
    assert trade.targets[:4] == targets
    assert trade.targets[4:] == net_target_prices(targets[3], trade.stop, sign, trade.fee_rate)
    if not has_swing:
        assert not close_on_price(trade, trade.stop, opened + 59_999, net_pnl)
        event, = close_on_price(trade, trade.stop, opened + 60_001, net_pnl)
        assert event["type"] == "FALLBACK_STOP_TOUCH"


@pytest.mark.parametrize("direction,mark", [("LONG", 97.4), ("SHORT", 102.6)])
def test_net_hard_loss_includes_partial_realized_and_both_fees(direction, mark):
    trade = Trade("trade", "BTC", direction, 100, 50, fee_rate=0.0008)
    assert not close_on_price(trade, 100, 1, net_pnl)
    partial = trade._close_fraction(0.5, 105 if direction == "LONG" else 95)
    assert not close_on_price(trade, mark, 2, net_pnl)
    price = 88 if direction == "LONG" else 112
    rest = net_pnl(100, price, direction, trade.remaining_quantity, trade.fee_rate)
    event, = close_on_price(trade, price, 3, net_pnl)
    assert event["type"] == "HARD_LOSS"
    assert trade.realized_pnl == pytest.approx(partial + rest)
    assert trade.remaining_quantity == 0
