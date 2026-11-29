"""The agent's own tables in shop.db: outages, incidents and actions.

This file only knows the *shape* of the tables, like shop_db.py does for the
shop. Deciding what goes in them is grouping.py's and policy.py's job.

They live in shop.db, so `python -m src.seed` wipes the shop and the agent's
memory together, and every demo run starts again from OUTAGE-001.

Which failures belong to an incident is not stored as a list. It follows from
the incident's key and window: every failed event with that job type and error
kind whose time falls inside the window. Windows with the same key never
overlap, so each failure belongs to exactly one incident.
"""

SCHEMA = """
-- One outage per queue at a time. It groups that queue's incidents and
-- stays open until 20 successful jobs in a row (see grouping.py).
CREATE TABLE IF NOT EXISTS outages (
    id          TEXT PRIMARY KEY,               -- 'OUTAGE-001'
    queue       TEXT NOT NULL,
    job_type    TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    opened_at   TEXT NOT NULL,                  -- fake time of first failure
    resolved_at TEXT                            -- fake time, NULL while open
);

-- Same job type + same error kind inside a fixed 10-minute window.
CREATE TABLE IF NOT EXISTS incidents (
    id           TEXT PRIMARY KEY,              -- 'INC-001'
    outage_id    TEXT NOT NULL REFERENCES outages(id),
    job_type     TEXT NOT NULL,
    error_kind   TEXT NOT NULL,                 -- e.g. 'SMTPConnectError'
    window_start TEXT NOT NULL,                 -- fake time of first failure
    window_end   TEXT NOT NULL,                 -- window_start + 10 minutes, never moved
    follows      TEXT REFERENCES incidents(id), -- 'continues INC-001', or NULL
    analysis     TEXT                           -- Gemini's JSON reply, NULL until asked
);

-- Every action the agent took, asked for, or was refused, keyed by
-- action + target (e.g. 'retry_otp' + 'job:17', 'request_pause' + 'queue:otp_emails').
-- A row's status moves forward as things happen: requested -> approved -> executed.
-- No CHECK on action names: an action that isn't allowed must still be
-- recorded (as denied). policy.py owns the allowlist, not this table.
CREATE TABLE IF NOT EXISTS actions (
    id          INTEGER PRIMARY KEY,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    status      TEXT NOT NULL
                CHECK (status IN ('requested', 'approved', 'rejected', 'executed', 'denied')),
    outage_id   TEXT REFERENCES outages(id),
    incident_id TEXT REFERENCES incidents(id),
    approval_id TEXT,                           -- 'APR-001' for requests a human must approve
    reason      TEXT,
    real_time   TEXT NOT NULL,                  -- when the agent did it
    event_time  TEXT                            -- fake time of the failure that led to it
);
"""


def create_tables(conn):
    """Create the agent's tables. Safe to run twice: IF NOT EXISTS skips existing ones."""
    conn.executescript(SCHEMA)
    conn.commit()


# Which prefix goes with which table. Only these tables get readable IDs.
ID_PREFIXES = {"outages": "OUTAGE", "incidents": "INC"}


def next_id(conn, table):
    """The next readable ID for a table: 'OUTAGE-001', then 'OUTAGE-002', ...

    Counting rows works because the agent never deletes anything.
    """
    prefix = ID_PREFIXES[table]  # an unknown table name fails here, not in SQL
    count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    return f"{prefix}-{count + 1:03d}"
