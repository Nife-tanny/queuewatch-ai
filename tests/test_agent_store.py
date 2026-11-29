"""Tests for src/agent_store.py: the outages, incidents and actions tables."""

import sqlite3

import pytest

from src import agent_store
from src.shop_db import connect, create_tables as create_shop_tables


@pytest.fixture
def conn():
    """A fresh database in memory, with the agent's tables."""
    conn = connect(":memory:")
    agent_store.create_tables(conn)
    yield conn
    conn.close()


def add_outage(conn, outage_id="OUTAGE-001"):
    conn.execute(
        """INSERT INTO outages (id, queue, job_type, status, opened_at)
           VALUES (?, 'otp_emails', 'send_otp_email', 'open', '2026-11-28T09:20:01Z')""",
        (outage_id,),
    )


def test_tables_exist(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    assert {row["name"] for row in rows} == {"outages", "incidents", "actions", "agent_state"}


def test_creating_twice_is_harmless(conn):
    add_outage(conn)
    agent_store.create_tables(conn)  # must not wipe or fail
    assert conn.execute("SELECT COUNT(*) FROM outages").fetchone()[0] == 1


def test_next_id_counts_up(conn):
    assert agent_store.next_id(conn, "outages") == "OUTAGE-001"
    add_outage(conn, "OUTAGE-001")
    assert agent_store.next_id(conn, "outages") == "OUTAGE-002"
    assert agent_store.next_id(conn, "incidents") == "INC-001"


def test_next_id_refuses_unknown_tables(conn):
    with pytest.raises(KeyError):
        agent_store.next_id(conn, "jobs")


def test_bad_outage_status_is_refused(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO outages (id, queue, job_type, status, opened_at)
               VALUES ('OUTAGE-001', 'otp_emails', 'send_otp_email', 'gone', 'x')"""
        )


def test_incident_needs_a_real_outage(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO incidents (id, outage_id, job_type, error_kind,
                                      window_start, window_end)
               VALUES ('INC-001', 'OUTAGE-999', 'send_otp_email', 'SMTPConnectError',
                       '2026-11-28T09:20:01Z', '2026-11-28T09:30:01Z')"""
        )


def test_isolated_incident_has_no_outage(conn):
    conn.execute(
        """INSERT INTO incidents (id, outage_id, job_type, error_kind,
                                  window_start, window_end)
           VALUES ('INC-001', NULL, 'send_otp_email', 'SMTPConnectError',
                   '2026-11-28T09:05:00Z', '2026-11-28T09:15:00Z')"""
    )
    row = conn.execute("SELECT outage_id FROM incidents WHERE id = 'INC-001'").fetchone()
    assert row["outage_id"] is None


def test_any_action_name_can_be_recorded_but_status_is_checked(conn):
    # An action that isn't on the allowlist must still be recordable, as denied.
    conn.execute(
        """INSERT INTO actions (action, target, status, real_time)
           VALUES ('delete_queue', 'queue:payments', 'denied', '2026-11-29T10:00:00Z')"""
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO actions (action, target, status, real_time)
               VALUES ('retry_otp', 'job:17', 'maybe', '2026-11-29T10:00:00Z')"""
        )


# --- agent_state: where the watcher got to ----------------------------------

def test_last_event_id_starts_at_zero(conn):
    assert agent_store.get_last_event_id(conn) == 0


def test_last_event_id_only_moves_forward(conn):
    agent_store.set_last_event_id(conn, 5)
    for bad in (5, 3):  # the same ID again, or going back
        with pytest.raises(ValueError):
            agent_store.set_last_event_id(conn, bad)
    assert agent_store.get_last_event_id(conn) == 5


def test_only_one_state_row_can_exist(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO agent_state (id, last_event_id) VALUES (2, 0)")


def make_shop_with_events(db_path, n_events):
    """A shop.db file with one job and n_events events (IDs 1..n_events)."""
    conn = connect(db_path)
    create_shop_tables(conn)
    conn.execute("INSERT INTO queues VALUES ('otp_emails', 'active')")
    conn.execute("INSERT INTO customers VALUES ('cust_0001', 'customer0001@example.com')")
    conn.execute(
        """INSERT INTO jobs (id, queue, job_type, status, customer_id, created_at)
           VALUES (1, 'otp_emails', 'send_otp_email', 'failed', 'cust_0001',
                   '2026-11-28T09:20:00Z')"""
    )
    conn.executemany(
        "INSERT INTO events (time, job_id, event) VALUES ('2026-11-28T09:20:00Z', 1, 'failed')",
        [()] * n_events,  # every event at the same time: only the IDs tell them apart
    )
    conn.commit()
    conn.close()


def run_agent(db_path, processed, stop_after=None, crash_before_saving=None):
    """A stand-in for the real loop in step (g): open the database, take every
    event after last_event_id in ID order, "process" it (add its ID to
    processed), then record it as done.

    stop_after=N stops cleanly once event N is done.
    crash_before_saving=N dies after processing event N but before saving it.
    """
    conn = connect(db_path)
    agent_store.create_tables(conn)  # what every start does; must not reset anything
    rows = conn.execute(
        "SELECT id FROM events WHERE id > ? ORDER BY id",
        (agent_store.get_last_event_id(conn),),
    ).fetchall()
    for row in rows:
        processed.append(row["id"])
        if row["id"] == crash_before_saving:
            break  # crash: the work happened, but the ID was never saved
        agent_store.set_last_event_id(conn, row["id"])
        if row["id"] == stop_after:
            break
    conn.close()


def test_restart_carries_on_from_the_next_event(tmp_path):
    db_path = tmp_path / "shop.db"
    make_shop_with_events(db_path, n_events=6)
    processed = []

    run_agent(db_path, processed, stop_after=3)  # stop after event 3
    assert processed == [1, 2, 3]

    run_agent(db_path, processed)                # restart
    assert processed == [1, 2, 3, 4, 5, 6]       # 4 came next, nothing twice


def test_crash_mid_event_redoes_only_that_event(tmp_path):
    db_path = tmp_path / "shop.db"
    make_shop_with_events(db_path, n_events=5)
    processed = []

    run_agent(db_path, processed, crash_before_saving=3)
    run_agent(db_path, processed)
    # Event 3 was never marked done, so it runs again; 1 and 2 don't.
    assert processed == [1, 2, 3, 3, 4, 5]
