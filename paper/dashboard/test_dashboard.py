from pathlib import Path
import json
import sqlite3

import pytest

from metrics import FEE, VOID, equity_curve, make_trade, summarize
from reader import read


def account(variant, direction="LONG", remaining=1, closed=False):
    sign = 1 if direction == "LONG" else -1
    entry, target, stop = 100, 100 + 10 * sign, 100 - 5 * sign
    row = {"trade_id": "t1", "symbol": "TEST", "entry_price": entry, "initial_quantity": 2,
           "remaining_quantity": remaining, "direction": direction, "initial_stop": stop,
           "status": "STOPPED OUT" if closed else "ACTIVE", "opened_at_ms": 10}
    quantity = 2 - remaining
    row["realized_pnl"] = quantity * (10 - FEE * (entry + target))
    events = [{"event_type": "TP9", "timestamp_ms": 20, "price": target, "pnl": row["realized_pnl"],
               "details_json": json.dumps({"closed_quantity": quantity})}]
    fills = [{"side": "ENTRY", "estimated_fee": 2 * entry * FEE},
             {"side": "EXIT", "estimated_fee": quantity * target * FEE, "quantity": quantity,
              "timestamp_ms": 20, "price": target, "execution_key": "TP9"}]
    return make_trade(row, variant == "lab-c", fills, events)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("variant", ["main", "lab-a", "lab-b", "lab-c"])
def test_normalized_partial_fees_and_rr(direction, variant):
    trade = account(variant, direction)
    gross, net, fees, remaining = trade.values()
    target = 110 if direction == "LONG" else 90
    assert gross == 10
    assert net == pytest.approx(10 - 0.0008 * (100 + target))
    assert fees == pytest.approx(0.0008 * (200 + target))
    assert remaining == 1
    assert trade.rr(net) == pytest.approx(net / (2 * (5 + 0.0008 * (100 + trade.row["initial_stop"]))))
    metrics = summarize([trade], 1000, {"TEST": target}, [])
    assert metrics["equity"] == pytest.approx(1000 + 2 * net)
    assert metrics["balance"] == pytest.approx(1000 + net)
    assert metrics["closed"] == 0 and metrics["active"] == 1


def test_equity_curve_replays_causal_marks_and_allocated_entry_fee():
    trade = account("main")
    prices = {15: 99, 20: 110, 30: None}
    points = equity_curve([trade], [1, 15, 20, 30], 1000, lambda _, at: prices[at])
    assert points[0] == [1, 1000]
    assert points[1][1] == pytest.approx(1000 - 2 * (1 + FEE * 199))
    assert points[2][1] == pytest.approx(1000 + 2 * trade.values()[1])
    assert points[3][1] is None


def test_missing_execution_is_not_zero_and_real_zero_is_visible():
    trade = account("lab-c")
    missing = make_trade(trade.row, True, [], [])
    assert summarize([missing], 1000, {}, [])["balance"] is None
    empty = summarize([], 1000, {}, [[0, 1000], [1, 1000]])
    assert empty["net"] == empty["fees"] == empty["drawdown"] == 0
    assert empty["win_rate"] is empty["profit_factor"] is None


def test_closed_profit_factor_drawdown_and_void():
    trade = account("main", closed=True, remaining=0)
    void = make_trade(dict(trade.row, trade_id="void", status=VOID), False, [], [])
    summary = summarize([trade, void], 1000, {}, [[0, 1000], [1, 1100], [2, 990]])
    assert summary["closed"] == 1 and summary["win_rate"] == 100
    assert summary["profit_factor_unbounded"] and summary["profit_factor"] is None
    assert summary["drawdown"] == 10


def test_reader_rejects_mutations(tmp_path):
    path = tmp_path / "source.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE state (value INTEGER)")
        db.execute("INSERT INTO state VALUES (1)")
    before = path.read_bytes()
    with read(path) as db:
        assert db.execute("SELECT value FROM state").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM state")
    assert path.read_bytes() == before
    with pytest.raises(sqlite3.OperationalError):
        with read(Path(tmp_path, "missing.sqlite3")):
            pass
    assert not Path(tmp_path, "missing.sqlite3").exists()


def test_checkpointed_wal_fallback_preserves_read_only_access(tmp_path, monkeypatch):
    path = tmp_path / "checkpointed.sqlite3"
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE state (value INTEGER)")
    db.execute("INSERT INTO state VALUES (1)")
    db.commit()
    db.close()
    assert not Path(str(path) + "-wal").exists()
    connect = sqlite3.connect

    class NoSidecar(sqlite3.Connection):
        def execute(self, query, *args):
            if query == "PRAGMA schema_version":
                raise sqlite3.OperationalError("unable to open database file")
            return super().execute(query, *args)

    def simulate_read_only_mount(location, **kwargs):
        return connect(location, **kwargs, factory=sqlite3.Connection if "immutable=1" in location else NoSidecar)

    monkeypatch.setattr(sqlite3, "connect", simulate_read_only_mount)
    with read(path) as reader:
        assert reader.execute("SELECT value FROM state").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("INSERT INTO state VALUES (2)")
    assert not Path(str(path) + "-wal").exists()
