import sqlite3

import pytest

from storage import BATCH_SIZE, KEEP, account_schema, disk_level, prune_step


@pytest.fixture
def database():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE candles (
                symbol TEXT, interval TEXT, timestamp INTEGER,
                PRIMARY KEY(symbol,interval,timestamp)
            );
            CREATE TABLE ob_setups (symbol TEXT, status TEXT, created_at_ms INTEGER);
            CREATE TABLE v093_trades (symbol TEXT, status TEXT, opened_at_ms INTEGER);
            CREATE TABLE v093_runtime_cursor (symbol TEXT, interval TEXT, last_timestamp INTEGER);
        """)
        yield db


def seed(db, interval, count, symbol="ALT"):
    with db:
        db.executemany("INSERT INTO candles VALUES(?,?,?)",
                       ((symbol, interval, timestamp) for timestamp in range(count)))


@pytest.mark.parametrize("interval", KEEP)
def test_retention_boundary_audit_and_batch_limit(database, interval):
    seed(database, interval, KEEP[interval] + BATCH_SIZE + 1)
    first = ("", "")
    series = ("ALT", interval)
    assert prune_step(database, first) == (series, BATCH_SIZE)
    assert database.execute("SELECT MIN(timestamp) FROM candles").fetchone() == (0,)
    assert prune_step(database, first, True) == (series, BATCH_SIZE)
    assert prune_step(database, first, True) == (series, 1)
    assert prune_step(database, first, True) == (series, 0)
    assert database.execute("SELECT MIN(timestamp),COUNT(*) FROM candles").fetchone() == (
        BATCH_SIZE + 1, KEEP[interval],
    )


def test_stale_cursor_holds_preceding_context_and_higher_timeframes(database):
    seed(database, "1m", 4000)
    seed(database, "15m", 4000)
    with database:
        database.execute("INSERT INTO v093_runtime_cursor VALUES('ALT','5m',1000)")
    assert prune_step(database, ("", ""), True) == (("ALT", "15m"), 1)
    assert prune_step(database, ("ALT", "15m"), True) == (("ALT", "1m"), BATCH_SIZE)
    while prune_step(database, ("ALT", "15m"), True)[1]:
        pass
    assert database.execute("SELECT MIN(timestamp) FROM candles WHERE interval='1m'").fetchone() == (971,)
    assert database.execute("SELECT last_timestamp FROM v093_runtime_cursor").fetchone() == (1000,)


def test_open_trade_without_cursor_and_cross_symbol_btc_replay(database):
    seed(database, "1m", 4000)
    seed(database, "5m", 4000, "BTC-SWAP-USDT")
    with database:
        database.execute("INSERT INTO v093_trades VALUES('ALT','ACTIVE',8)")
        database.execute("INSERT INTO ob_setups VALUES('ALT','WAITING_1M_RETEST',9)")
    assert prune_step(database, ("", ""), True) == (("ALT", "1m"), 0)
    assert prune_step(database, ("ALT", "1m"), True) == (("BTC-SWAP-USDT", "5m"), 0)
    assert database.execute("SELECT COUNT(*) FROM candles").fetchone() == (8000,)


def test_unrecognized_interval_and_schema_dependency_fail_closed(database):
    seed(database, "future", 4000)
    assert prune_step(database, ("", ""), True) == (("ALT", "future"), 0)
    database.execute("CREATE TRIGGER side_effect AFTER DELETE ON candles BEGIN SELECT 1; END")
    with pytest.raises(RuntimeError, match="dependent writes"):
        account_schema(database)


@pytest.mark.parametrize(("used", "level"), [(74, 0), (75, 75), (84, 75), (85, 85)])
def test_disk_threshold(used, level):
    assert disk_level(used, 100 - used) == level


def test_pruning_skips_a_busy_writer_without_losing_candidates(tmp_path, database):
    from storage import connect

    path = tmp_path / "cache.sqlite3"
    with sqlite3.connect(path) as writer:
        database.backup(writer)
        writer.execute("PRAGMA journal_mode=WAL")
        seed(writer, "1m", KEEP["1m"] + 1)
        writer.execute("BEGIN IMMEDIATE")
        db = connect(path, True)
        try:
            with pytest.raises(sqlite3.OperationalError) as error:
                prune_step(db, ("", ""), True)
            assert error.value.sqlite_errorcode & 255 == sqlite3.SQLITE_BUSY
            writer.rollback()
            assert prune_step(db, ("", ""), True) == (("ALT", "1m"), 1)
        finally:
            db.close()
