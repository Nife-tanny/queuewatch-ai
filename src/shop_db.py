"""The fake shop's database: open the SQLite file and create the tables.

This file only knows the *shape* of the tables.
Filling them is seed.py's job; processing jobs is worker.py's job.

Run it on its own to create an empty shop.db and list its tables:
    python -m src.shop_db
"""

import sqlite3
from pathlib import Path

# shop.db lives in the project root: one folder up from this file (src/).
DB_PATH = Path(__file__).resolve().parent.parent / "shop.db"

# Note: there are deliberately NO checks on email format or on negative
# value_cents. The fake shop must be able to hold bad data, because the
# worker needs bad data to fail on.
SCHEMA = """
CREATE TABLE IF NOT EXISTS queues (
    name   TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('active', 'paused'))
);

CREATE TABLE IF NOT EXISTS customers (
    id    TEXT PRIMARY KEY,
    email TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id             INTEGER PRIMARY KEY,
    queue          TEXT    NOT NULL REFERENCES queues(name),
    job_type       TEXT    NOT NULL
                   CHECK (job_type IN ('send_otp_email', 'charge_payment')),
    status         TEXT    NOT NULL
                   CHECK (status IN ('pending', 'running', 'done', 'failed')),
    attempts       INTEGER NOT NULL DEFAULT 0,
    error          TEXT,
    customer_id    TEXT    NOT NULL REFERENCES customers(id),
    transaction_id TEXT,
    value_cents    INTEGER,
    created_at     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id             INTEGER PRIMARY KEY,
    -- Deliberately NOT unique: if a payment is charged twice, that is two
    -- rows. Double charges must be visible, not crash the worker.
    transaction_id TEXT    NOT NULL,
    customer_id    TEXT    NOT NULL,
    amount_cents   INTEGER NOT NULL,
    charged_at     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id     INTEGER PRIMARY KEY,
    time   TEXT    NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    event  TEXT    NOT NULL CHECK (event IN ('started', 'succeeded', 'failed')),
    detail TEXT
);
"""


# Only one program can write to SQLite at a time. If the file is busy (say the
# agent is writing while the worker wants to), wait up to this long for it
# instead of failing straight away with "database is locked".
LOCK_TIMEOUT_SECONDS = 10


def connect(path=DB_PATH):
    """Open the database file (SQLite creates it if missing) and return the connection."""
    conn = sqlite3.connect(path, timeout=LOCK_TIMEOUT_SECONDS)
    # Rows come back like dictionaries: row["status"] instead of row[3].
    conn.row_factory = sqlite3.Row
    # SQLite ignores REFERENCES unless this is switched on, every connection.
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def create_tables(conn):
    """Create all tables. Safe to run twice: IF NOT EXISTS skips existing ones."""
    conn.executescript(SCHEMA)
    conn.commit()


if __name__ == "__main__":
    conn = connect()
    create_tables(conn)
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    print(f"Database: {DB_PATH}")
    print("Tables:", ", ".join(row["name"] for row in rows))
    conn.close()
