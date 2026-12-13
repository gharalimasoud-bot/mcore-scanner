"""One recoverable transaction per paper observation."""
from contextlib import contextmanager, closing
import json
import os
import sqlite3
from threading import RLock
import time


class StrategyConnection:
    """Expose strategy operations while reserving commit for the worker."""
    def __init__(self, connection):
        self.connection = connection
        self.executemany = connection.executemany

    def execute(self, sql, parameters=()):
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            # The worker already holds the writer reservation.
            return None
        return self.connection.execute(sql, parameters)

    @property
    def total_changes(self):
        return self.connection.total_changes

    @property
    def in_transaction(self):
        return self.connection.in_transaction

    def commit(self):
        # Lab C publishes its in-process symbol cache at this boundary. Only
        # this worker consumes that cache, and it won't accept another event
        # until the outer transaction commits.
        pass


class ObservationTransaction:
    def __init__(self, database):
        self.track_market_prices = os.environ.get("MCORE_PAPER_PROFILE") == "main"
        self.db = sqlite3.connect(database.DB_PATH, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.lock = RLock()
        self.connection = StrategyConnection(self.db)
        self.execution_context = (None,) * 6
        self.batch_start = None
        self.batch_checkpoint = None
        self.db.create_function("execution_mark_ns", 0, time.time_ns)
        self.db.create_function("execution_context_value", 1, lambda index: self.execution_context[index])
        self.active_trade_symbols = set()
        self.refresh_active_trade_symbols()
        self.db.create_function("remember_open_trade", 1, self.active_trade_symbols.add)
        self.entry_symbols = set()
        self.db.create_function("remember_waiting_entry", 1, self.entry_symbols.add)
        if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='ob_setups'").fetchone():
            self.refresh_entry_symbols()
            self.db.executescript("""
                CREATE TEMP TRIGGER remember_active_trade AFTER INSERT ON main.v093_trades
                WHEN NEW.status='ACTIVE'
                BEGIN SELECT remember_open_trade(NEW.symbol); END;
            """)
            self.db.executescript("""
                CREATE TEMP TRIGGER remember_entry_insert AFTER INSERT ON main.ob_setups
                WHEN NEW.status='WAITING_1M_RETEST'
                BEGIN SELECT remember_waiting_entry(NEW.symbol); END;
                CREATE TEMP TRIGGER remember_entry_update AFTER UPDATE OF status,symbol ON main.ob_setups
                WHEN NEW.status='WAITING_1M_RETEST'
                BEGIN SELECT remember_waiting_entry(NEW.symbol); END;
            """)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS observation_progress (
                id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL,
                digest TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS observation_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_execution_latency (
                id INTEGER PRIMARY KEY, sequence INTEGER NOT NULL, trade_id TEXT NOT NULL,
                execution TEXT NOT NULL, strategy_time_ms INTEGER NOT NULL,
                observation_kind TEXT NOT NULL, decision_mark_ns INTEGER NOT NULL,
                venue_timestamp_ms INTEGER, received_ns INTEGER,
                journal_admission_ns INTEGER, worker_started_ns INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS paper_execution_latency_sequence
                ON paper_execution_latency(sequence);
            CREATE TABLE IF NOT EXISTS paper_execution_commits (
                sequence INTEGER PRIMARY KEY, committed_ns INTEGER NOT NULL
            );
            CREATE TEMP TRIGGER measure_entry AFTER INSERT ON main.v093_trades
            WHEN execution_context_value(0) IS NOT NULL
            BEGIN
                INSERT INTO paper_execution_latency
                    SELECT NULL, execution_context_value(0), NEW.trade_id, 'Entry', NEW.opened_at_ms,
                        execution_context_value(1), execution_mark_ns(), execution_context_value(2),
                        execution_context_value(3), execution_context_value(4), execution_context_value(5);
            END;
            CREATE TEMP TRIGGER measure_exit AFTER INSERT ON main.v093_trade_events
            WHEN execution_context_value(0) IS NOT NULL AND NEW.pnl IS NOT NULL AND NEW.price IS NOT NULL AND
                (NEW.event_type IN ('STOP_LOSS','EMERGENCY_STOP','HARD_LOSS','FALLBACK_STOP_TOUCH') OR
                 (NEW.event_type GLOB 'TP[1-9]*' AND substr(NEW.event_type,3) NOT GLOB '*[^0-9]*'))
            BEGIN
                INSERT INTO paper_execution_latency
                    SELECT NULL, execution_context_value(0), NEW.trade_id,
                        CASE WHEN (NEW.event_type GLOB 'TP[1-9]*' AND substr(NEW.event_type,3) NOT GLOB '*[^0-9]*') THEN 'TP' ELSE 'SL' END,
                        NEW.timestamp_ms, execution_context_value(1), execution_mark_ns(), execution_context_value(2),
                        execution_context_value(3), execution_context_value(4), execution_context_value(5);
            END;
        """)
        self.active = False
        if self.track_market_prices:
            self.db.execute("""CREATE TABLE IF NOT EXISTS main_market_prices (
                symbol TEXT PRIMARY KEY, price REAL NOT NULL, venue_ms INTEGER NOT NULL,
                sequence INTEGER NOT NULL, received_ns INTEGER, admission_ns INTEGER,
                journal_committed_ns INTEGER, started_ns INTEGER NOT NULL,
                updated_ns INTEGER NOT NULL
            )""")
        self.market_price = None

    def refresh_entry_symbols(self):
        # The triggers only add candidates. An inner rollback can leave a
        # false positive, which the original entry SQL filters out, but
        # cannot cause a pending symbol to be skipped.
        self.entry_symbols.clear()
        self.entry_symbols.update(row[0] for row in self.db.execute(
            "SELECT DISTINCT symbol FROM ob_setups WHERE status='WAITING_1M_RETEST'"
        ))

    def refresh_active_trade_symbols(self):
        if not {"status", "symbol"} <= {row[1] for row in self.db.execute("PRAGMA table_info(v093_trades)")}:
            return
        self.active_trade_symbols.clear()
        self.active_trade_symbols.update(row[0] for row in self.db.execute(
            "SELECT DISTINCT symbol FROM v093_trades WHERE status='ACTIVE'"
        ))

    @contextmanager
    def connect(self):
        if not self.active:
            with self.original_connect() as db:
                yield db
            return
        with self.lock:
            self.db.execute("SAVEPOINT strategy")
            try:
                yield self.connection
            except BaseException:
                self.db.execute("ROLLBACK TO strategy")
                raise
            finally:
                self.db.execute("RELEASE strategy")

    def initialize(self, legacy):
        row = self.db.execute("SELECT sequence,digest FROM observation_progress").fetchone()
        if row:
            return tuple(row)
        if legacy:
            with self.db:
                self.db.execute("INSERT INTO observation_progress VALUES(1,?,?)", legacy)
            return legacy
        return 0, None

    def state(self):
        return {key: json.loads(value) for key, value in self.db.execute(
            "SELECT key,value FROM observation_state"
        )}

    def begin(self, envelope, started_ns, previous):
        observation = envelope["observation"]
        venue = observation.get("timestamp") if observation["kind"] in ("clock", "tick") else None
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT sequence,digest FROM observation_progress").fetchone()
            self.batch_checkpoint = tuple(row) if row else (0, None)
            self.batch_start = envelope["sequence"]
        if self.batch_checkpoint != previous:
            raise RuntimeError("Account checkpoint advanced during worker startup")
        self.execution_context = (
            envelope["sequence"], observation["kind"], venue, observation.get("received_ns"),
            observation.get("journal_admission_ns"), started_ns,
        )
        self.active = True
        if self.track_market_prices and observation["kind"] == "tick":
            self.market_price = (
                observation["symbol"], observation["price"], observation["timestamp"],
                envelope["sequence"], observation.get("received_ns"),
                observation.get("journal_admission_ns"), envelope.get("journal_committed_ns"), started_ns,
            )

    def finish(self, sequence, digest, state, *, commit=True):
        self.active = False
        self.execution_context = (None,) * 6
        if state:
            self.db.executemany("INSERT OR REPLACE INTO observation_state VALUES(?,?)", (
                (key, json.dumps(value, separators=(",", ":"))) for key, value in state.items()
            ))
        if self.market_price is not None:
            self.db.execute("""INSERT OR REPLACE INTO main_market_prices
                VALUES(?,?,?,?,?,?,?,?,?)""", (*self.market_price, time.time_ns()))
            self.market_price = None
        self.batch_checkpoint = (sequence, digest)
        if not commit:
            return
        self.db.execute("INSERT OR REPLACE INTO observation_progress VALUES(1,?,?)",
                        self.batch_checkpoint)
        self.db.commit()
        committed_ns = time.time_ns()
        # A crash here leaves the execution and write timing durable. The
        # completion stamp is supplemental and is written only if a fill exists.
        executions = self.db.execute("""SELECT DISTINCT sequence FROM paper_execution_latency
                                       WHERE sequence BETWEEN ? AND ?""", (self.batch_start, sequence)).fetchall()
        if executions:
            with self.db:
                self.db.executemany("INSERT INTO paper_execution_commits VALUES(?,?)",
                                    ((item[0], committed_ns) for item in executions))


def read_legacy(root):
    path = root / "data" / "feed-progress.sqlite3"
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS progress
                    (id INTEGER PRIMARY KEY CHECK(id=1), sequence INTEGER NOT NULL, digest TEXT NOT NULL)""")
        return db.execute("SELECT sequence,digest FROM progress").fetchone()
