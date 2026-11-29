"""The agent's own tables in shop.db: outages, incidents, actions and agent_state.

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
-- outage_id is NULL for an isolated incident: fewer than 5 failures in its
-- window and no open outage on its queue (see grouping.py).
CREATE TABLE IF NOT EXISTS incidents (
    id           TEXT PRIMARY KEY,              -- 'INC-001'
    outage_id    TEXT REFERENCES outages(id),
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

-- Where the watcher got to: the ID of the last shop event that was fully
-- processed and logged. After a stop and reset, the agent carries on from
-- the next event ID. IDs, not times: two events can share a time, but never an ID.
-- Exactly one row: the CHECK makes a second row impossible.
CREATE TABLE IF NOT EXISTS agent_state (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    last_event_id INTEGER NOT NULL
);
-- Start at 0 (nothing processed yet). OR IGNORE: on a restart the row
-- already exists and is left exactly as it is.
INSERT OR IGNORE INTO agent_state (id, last_event_id) VALUES (1, 0);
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


def get_last_event_id(conn):
    """The ID of the last shop event fully processed (0 if none yet)."""
    return conn.execute("SELECT last_event_id FROM agent_state WHERE id = 1").fetchone()[0]


def set_last_event_id(conn, event_id):
    """Record that this event is finished. Call it only AFTER the event has been
    fully processed and logged in the trace.

    If the agent dies halfway through an event, this was never called, so that
    event is processed again on restart. That's on purpose: redoing an event is
    safe because policy.py checks action history; skipping one is not.

    The ID may only move forward. Moving it back would process events twice.
    """
    cursor = conn.execute(
        "UPDATE agent_state SET last_event_id = ? WHERE id = 1 AND last_event_id < ?",
        (event_id, event_id),
    )
    if cursor.rowcount == 0:  # the WHERE didn't match: the new ID isn't bigger
        raise ValueError(
            f"last_event_id can only move forward (now {get_last_event_id(conn)}, got {event_id})"
        )
    conn.commit()  # on disk straight away, together with anything done for this event
