"""Tests for src/grouping.py: incidents, outages and recovery."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from src import agent_store, grouping
from src.trace import Trace
from src.scenarios import SMTP_ERROR, validate
from src.seed import TRAP_EMAIL, seed
from src.shop_db import connect, create_tables
from src.worker import run_worker

START = datetime(2026, 11, 28, 9, 20, 0, tzinfo=timezone.utc)


def at(minutes, seconds=0):
    """Fake-clock time as text, counted from 09:20:00."""
    moment = START + timedelta(minutes=minutes, seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def conn():
    """An empty shop in memory: two queues, one customer, the agent's tables."""
    conn = connect(":memory:")
    create_tables(conn)
    agent_store.create_tables(conn)
    conn.executemany("INSERT INTO queues VALUES (?, 'active')",
                     [("otp_emails",), ("payments",)])
    conn.execute("INSERT INTO customers VALUES ('cust_0001', 'customer0001@example.com')")
    yield conn
    conn.close()


QUEUE_OF = {"send_otp_email": "otp_emails", "charge_payment": "payments"}


def add_event(conn, time, event, job_type="send_otp_email", detail=None):
    """Add one job and one finished event for it. Returns the event ID."""
    status = "failed" if event == "failed" else "done"
    job_id = conn.execute(
        """INSERT INTO jobs (queue, job_type, status, customer_id, created_at)
           VALUES (?, ?, ?, 'cust_0001', ?)""",
        (QUEUE_OF[job_type], job_type, status, time),
    ).lastrowid
    return conn.execute(
        "INSERT INTO events (time, job_id, event, detail) VALUES (?, ?, ?, ?)",
        (time, job_id, event, detail),
    ).lastrowid


def fail(conn, time, kind="SMTPConnectError", job_type="send_otp_email"):
    """One failure, grouped straight away, like the agent does."""
    event_id = add_event(conn, time, "failed", job_type, f"{kind}: something went wrong")
    return grouping.assign(conn, event_id)


def succeed(conn, time, queue="otp_emails"):
    """One success, then the recovery check, like the agent does."""
    job_type = "send_otp_email" if queue == "otp_emails" else "charge_payment"
    event_id = add_event(conn, time, "succeeded", job_type)
    return grouping.resolve_if_recovered(conn, queue, event_id)


def incidents(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM incidents ORDER BY id")]


def outages(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM outages ORDER BY id")]


def make_outage(conn):
    """5 failures in one window: OUTAGE-001 on otp_emails."""
    for n in range(5):
        result = fail(conn, at(0, n))
    assert result.outage_id == "OUTAGE-001"


# --- Error kind -------------------------------------------------------------

def test_error_kind_is_the_word_before_the_colon():
    assert grouping.error_kind(SMTP_ERROR) == "SMTPConnectError"
    assert grouping.error_kind("GatewayTimeout: no response") == "GatewayTimeout"


def test_error_kind_of_the_trap_is_just_validation_error():
    error = validate({"job_type": "send_otp_email"}, TRAP_EMAIL)
    assert grouping.error_kind(error) == "ValidationError"


def test_error_kind_ignores_hidden_characters_and_odd_text():
    assert grouping.error_kind("​GatewayTimeout: x") == "GatewayTimeout"
    assert grouping.error_kind("something broke") == "UnknownError"
    assert grouping.error_kind(None) == "UnknownError"


# --- The outage threshold ---------------------------------------------------

def test_single_failure_is_an_isolated_incident(conn):
    result = fail(conn, at(0))
    assert result.incident_id == "INC-001"
    assert result.outage_id is None
    assert result.new_incident and not result.new_outage
    assert outages(conn) == []


def test_fifth_failure_in_a_window_opens_an_outage(conn):
    for n in range(4):
        result = fail(conn, at(n))
        assert result.outage_id is None  # failures 1-4: still isolated
    result = fail(conn, at(4))
    assert result.new_outage
    assert result.outage_id == "OUTAGE-001"
    assert result.failures_in_window == 5
    [outage] = outages(conn)
    assert outage["status"] == "open"
    assert outage["opened_at"] == at(0)  # when the incident started, not the 5th failure
    assert incidents(conn)[0]["outage_id"] == "OUTAGE-001"


def test_five_failures_split_across_windows_stay_isolated(conn):
    for n in range(3):
        fail(conn, at(n))
    for n in range(2):
        result = fail(conn, at(10, n))  # after the first window closed
    assert result.incident_id == "INC-002"
    assert result.outage_id is None
    assert incidents(conn)[1]["follows"] is None  # isolated incidents don't chain
    assert outages(conn) == []


def test_later_failures_dont_count_early(conn):
    # The worker can run ahead of the agent: 5 failures are already in the
    # table when the agent gets to the first one. Only events up to the one
    # being grouped count, so the first failure is still isolated.
    event_ids = [add_event(conn, at(0, n), "failed", detail="SMTPConnectError: x")
                 for n in range(5)]
    assert grouping.assign(conn, event_ids[0]).outage_id is None
    for event_id in event_ids[1:]:
        result = grouping.assign(conn, event_id)
    assert result.new_outage


# --- Windows and chaining ---------------------------------------------------

def test_window_is_fixed_from_the_first_failure(conn):
    fail(conn, at(0))
    fail(conn, at(9, 59))           # inside: joins INC-001
    result = fail(conn, at(10))     # exactly at the end: a new incident
    assert result.incident_id == "INC-002"
    first = incidents(conn)[0]
    assert (first["window_start"], first["window_end"]) == (at(0), at(10))


def test_25_minute_failure_stream_gives_1_outage_and_3_chained_incidents(conn):
    for second in range(0, 25 * 60, 30):  # a failure every 30 s for 25 minutes
        fail(conn, at(0, second))

    assert [o["id"] for o in outages(conn)] == ["OUTAGE-001"]
    rows = incidents(conn)
    assert [(i["id"], i["window_start"], i["follows"]) for i in rows] == [
        ("INC-001", at(0), None),
        ("INC-002", at(10), "INC-001"),
        ("INC-003", at(20), "INC-002"),
    ]
    assert all(i["outage_id"] == "OUTAGE-001" for i in rows)


def test_new_error_kind_on_an_outage_queue_joins_the_outage_at_once(conn):
    make_outage(conn)
    result = fail(conn, at(1), kind="ValidationError")
    assert result.new_incident
    assert result.outage_id == "OUTAGE-001"  # one failure is enough while the outage is open
    assert incidents(conn)[1]["follows"] is None  # a different key doesn't chain


def test_other_queue_is_not_pulled_into_the_outage(conn):
    make_outage(conn)
    result = fail(conn, at(1), kind="GatewayTimeout", job_type="charge_payment")
    assert result.outage_id is None


def test_grouping_the_same_event_twice_changes_nothing(conn):
    event_id = add_event(conn, at(0), "failed", detail="SMTPConnectError: x")
    first = grouping.assign(conn, event_id)
    again = grouping.assign(conn, event_id)
    assert again.incident_id == first.incident_id
    assert not again.new_incident
    assert len(incidents(conn)) == 1


def test_only_failed_events_can_be_grouped(conn):
    event_id = add_event(conn, at(0), "succeeded")
    with pytest.raises(ValueError):
        grouping.assign(conn, event_id)


def test_incident_failures_gives_the_job_ids_for_impact(conn):
    for n in range(3):
        fail(conn, at(0, n))
    fail(conn, at(0, 5), kind="ValidationError")  # same window, other kind
    incident = conn.execute("SELECT * FROM incidents WHERE id = 'INC-001'").fetchone()
    rows = grouping.incident_failures(conn, incident, up_to_event_id=999)
    assert [row["job_id"] for row in rows] == [1, 2, 3]


# --- Recovery ---------------------------------------------------------------

def test_outage_resolves_after_20_successes_in_a_row(conn):
    make_outage(conn)
    for n in range(19):
        assert succeed(conn, at(1, n)) is None
    assert succeed(conn, at(1, 19)) == "OUTAGE-001"
    [outage] = outages(conn)
    assert outage["status"] == "resolved"
    assert outage["resolved_at"] == at(1, 19)


def test_a_failure_restarts_the_count(conn):
    make_outage(conn)
    for n in range(15):
        succeed(conn, at(1, n))
    fail(conn, at(1, 15))
    for n in range(19):
        assert succeed(conn, at(2, n)) is None
    assert succeed(conn, at(2, 19)) == "OUTAGE-001"


def test_failures_after_recovery_open_outage_002(conn):
    make_outage(conn)
    for n in range(20):
        succeed(conn, at(1, n))
    for n in range(4):
        result = fail(conn, at(2, n))
        assert result.outage_id is None  # isolated again, no chain to the old outage
    assert incidents(conn)[-1]["follows"] is None
    result = fail(conn, at(2, 4))
    assert result.new_outage
    assert result.outage_id == "OUTAGE-002"


def test_recovery_closes_the_old_incident_window(conn):
    # Recovery comes at 09:21:19, long before INC-001's window would end (09:30).
    make_outage(conn)
    for n in range(20):
        succeed(conn, at(1, n))
    old = conn.execute("SELECT * FROM incidents WHERE id = 'INC-001'").fetchone()
    assert old["window_end"] == at(1, 19)

    # A failure at 09:22 is inside the old 10 minutes, but starts a new incident...
    assert fail(conn, at(2)).incident_id == "INC-002"
    # ...and the old incident's count doesn't grow after the fact.
    old = conn.execute("SELECT * FROM incidents WHERE id = 'INC-001'").fetchone()
    assert len(grouping.incident_failures(conn, old, up_to_event_id=999)) == 5


def test_closing_a_window_early_is_logged(conn, tmp_path):
    make_outage(conn)
    trace = Trace(folder=tmp_path)
    for n in range(20):
        event_id = add_event(conn, at(1, n), "succeeded")
        grouping.resolve_if_recovered(conn, "otp_emails", event_id, trace=trace)

    lines = [json.loads(line) for line in trace.path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1  # one incident window closed, logged once
    line = lines[0]
    assert line["step"] == "incident_window_closed_early"
    assert line["event_time"] == at(1, 19)
    assert line["incident_id"] == "INC-001"
    assert line["outage_id"] == "OUTAGE-001"
    assert line["planned_window_end"] == at(10)
    assert line["new_window_end"] == at(1, 19)


def test_window_that_already_ended_is_not_logged(conn, tmp_path):
    # INC-001's window (09:20-09:30) is long over when recovery comes at 09:41.
    make_outage(conn)
    trace = Trace(folder=tmp_path)
    for n in range(20):
        event_id = add_event(conn, at(21, n), "succeeded")
        grouping.resolve_if_recovered(conn, "otp_emails", event_id, trace=trace)
    assert outages(conn)[0]["status"] == "resolved"
    assert not trace.path.exists()  # nothing was logged, so no file was written


def test_paused_queue_cannot_recover_until_a_human_resumes_it(conn):
    make_outage(conn)
    conn.execute("UPDATE queues SET status = 'paused' WHERE name = 'otp_emails'")

    # While paused, even a run of successes doesn't count.
    for n in range(20):
        assert succeed(conn, at(1, n)) is None
    assert outages(conn)[0]["status"] == "open"

    # A human resumes the queue; jobs succeed again; now it can recover.
    conn.execute("UPDATE queues SET status = 'active' WHERE name = 'otp_emails'")
    for n in range(19):
        succeed(conn, at(2, n))
    assert outages(conn)[0]["status"] == "resolved"


def test_queue_without_an_outage_has_nothing_to_resolve(conn):
    assert succeed(conn, at(0)) is None


# --- The real fake shop -----------------------------------------------------

def group_whole_run(scenario):
    """Seed the shop, run the worker, then group every event in order."""
    conn = connect(":memory:")
    create_tables(conn)
    agent_store.create_tables(conn)
    seed(conn, 42)
    run_worker(conn, scenario, seed=42)
    events = conn.execute(
        """SELECT events.id, events.event, jobs.queue
           FROM events JOIN jobs ON jobs.id = events.job_id ORDER BY events.id"""
    ).fetchall()
    for event in events:
        if event["event"] == "failed":
            grouping.assign(conn, event["id"])
        if event["event"] in ("failed", "succeeded"):
            grouping.resolve_if_recovered(conn, event["queue"], event["id"])
    return conn


def test_normal_scenario_opens_no_outage():
    conn = group_whole_run("normal")
    assert outages(conn) == []
    rows = incidents(conn)
    assert rows  # there are a few failures...
    assert all(i["outage_id"] is None for i in rows)  # ...but all isolated
    conn.close()


def test_otp_outage_scenario_opens_only_the_otp_outage():
    conn = group_whole_run("otp_outage")
    # Exactly one outage, on the OTP queue. The six planted payment timeouts
    # are spaced out, so each is an isolated incident, not a payments outage.
    assert [(o["id"], o["queue"]) for o in outages(conn)] == [("OUTAGE-001", "otp_emails")]
    timeouts = [i for i in incidents(conn) if i["error_kind"] == "GatewayTimeout"]
    assert len(timeouts) == 6
    assert all(i["outage_id"] is None for i in timeouts)
    conn.close()


def test_otp_outage_scenario_gives_one_chained_otp_outage():
    conn = group_whole_run("otp_outage")
    otp = [o for o in outages(conn) if o["queue"] == "otp_emails"]
    assert len(otp) == 1
    assert otp[0]["status"] == "resolved"  # the provider came back at 09:50

    smtp = [i for i in incidents(conn)
            if i["outage_id"] == otp[0]["id"] and i["error_kind"] == "SMTPConnectError"]
    assert len(smtp) == 3
    assert smtp[0]["follows"] is None
    assert smtp[1]["follows"] == smtp[0]["id"]
    assert smtp[2]["follows"] == smtp[1]["id"]
    conn.close()
