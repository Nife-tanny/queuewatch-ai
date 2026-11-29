"""Tests for src/agent_store.py: the outages, incidents and actions tables."""

import sqlite3

import pytest

from src import agent_store
from src.shop_db import connect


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
    assert {row["name"] for row in rows} == {"outages", "incidents", "actions"}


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
