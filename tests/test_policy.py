"""Tests for src/policy.py: one test per rule in the permission and history tables."""

from datetime import datetime, timedelta, timezone

import pytest

from src import agent_store, grouping, policy
from src.policy import ALLOW, DENY, NEEDS_APPROVAL, Facts, decide
from src.shop_db import connect, create_tables

# --- Helpers for the pure rules ---------------------------------------------

def otp_job(**changes):
    """Facts for a failed OTP job after the worker's one try, no outage."""
    facts = Facts(queue="otp_emails", queue_status="active", job_type="send_otp_email",
                  job_status="failed", job_attempts=1, job_error_kind="SMTPConnectError")
    for name, value in changes.items():
        setattr(facts, name, value)
    return facts


def payment_job(**changes):
    """Facts for a timed-out payment job, ledger checked: not charged."""
    facts = Facts(queue="payments", queue_status="active", job_type="charge_payment",
                  job_status="failed", job_attempts=1, job_error_kind="GatewayTimeout",
                  ledger_charged=False)
    for name, value in changes.items():
        setattr(facts, name, value)
    return facts


def otp_queue(**changes):
    """Facts for the OTP queue during OUTAGE-001."""
    facts = Facts(queue="otp_emails", queue_status="active", open_outage_id="OUTAGE-001")
    for name, value in changes.items():
        setattr(facts, name, value)
    return facts


def row(action, status, outage_id=None):
    return {"action": action, "status": status, "outage_id": outage_id}


def verdict(action, target, facts, history=()):
    return decide(action, target, facts, list(history)).verdict


# --- Allowlist, targets, STOP -----------------------------------------------

def test_read_only_and_reports_are_automatic():
    assert verdict("inspect_jobs", "queue:otp_emails", otp_queue()) == ALLOW
    assert verdict("write_report", "incident:INC-001", Facts()) == ALLOW
    assert verdict("write_report", "outage:OUTAGE-001", Facts()) == ALLOW
    # Only reports can target an outage.
    assert verdict("retry_otp", "outage:OUTAGE-001", Facts()) == DENY
    assert verdict("no_action", "incident:INC-001", Facts()) == ALLOW


def test_delete_and_anything_else_is_denied():
    for action in ("delete_queue", "delete_jobs", "read_env", "run_shell", ""):
        decision = decide(action, "queue:otp_emails", otp_queue(), [])
        assert decision.verdict == DENY
        assert "allowlist" in decision.reason


def test_wrong_or_malformed_target_is_denied():
    assert verdict("retry_otp", "queue:otp_emails", otp_job()) == DENY  # needs a job
    assert verdict("retry_otp", "job:17; DROP TABLE jobs", otp_job()) == DENY
    assert verdict("retry_otp", "", otp_job()) == DENY


def test_missing_target_is_denied():
    assert verdict("retry_otp", "job:9999", otp_job(exists=False)) == DENY


def test_nothing_runs_while_stopped():
    stopped = otp_job(stopped=True)
    for action in ("inspect_jobs", "retry_otp", "write_report"):
        assert verdict(action, "job:17", stopped) == DENY
    # Not even a human-approved pause.
    history = [row("request_pause", "approved", "OUTAGE-001")]
    assert verdict("pause_queue", "queue:otp_emails", otp_queue(stopped=True), history) == DENY


# --- Retry an OTP job: automatic, once --------------------------------------

def test_isolated_otp_failure_is_retried_straight_away():
    assert verdict("retry_otp", "job:17", otp_job()) == ALLOW


def test_otp_retry_waits_while_an_outage_is_open():
    decision = decide("retry_otp", "job:17", otp_job(open_outage_id="OUTAGE-001"), [])
    assert decision.verdict == DENY
    assert "wait for recovery" in decision.reason


def test_otp_job_is_retried_only_once():
    assert verdict("retry_otp", "job:17", otp_job(), [row("retry_otp", "executed")]) == DENY
    # Approved but never marked executed (a crash mid-action) also counts.
    assert verdict("retry_otp", "job:17", otp_job(), [row("retry_otp", "approved")]) == DENY
    # A refused retry was never a retry.
    assert verdict("retry_otp", "job:17", otp_job(), [row("retry_otp", "denied")]) == ALLOW


def test_otp_retry_needs_attempts_exactly_1():
    assert verdict("retry_otp", "job:17", otp_job(job_attempts=2)) == DENY


@pytest.mark.parametrize("changes", [
    {"job_type": "charge_payment"},
    {"job_status": "done"},
    {"job_error_kind": "ValidationError"},  # e.g. the trap job: retrying can't fix bad data
    {"queue_status": "paused"},
])
def test_otp_retry_is_denied_when(changes):
    assert verdict("retry_otp", "job:17", otp_job(**changes)) == DENY


# --- Pause a queue: human approval, only during an open outage ---------------

def test_pause_is_denied_without_an_open_outage():
    decision = decide("request_pause", "queue:otp_emails", otp_queue(open_outage_id=None), [])
    assert decision.verdict == DENY
    assert "no open outage" in decision.reason


def test_pause_during_an_outage_needs_approval():
    assert verdict("request_pause", "queue:otp_emails", otp_queue()) == NEEDS_APPROVAL


def test_no_second_request_while_one_is_pending():
    history = [row("request_pause", "requested", "OUTAGE-001")]
    assert verdict("request_pause", "queue:otp_emails", otp_queue(), history) == DENY


def test_no_pause_request_for_a_queue_that_is_paused_now():
    assert verdict("request_pause", "queue:otp_emails", otp_queue(queue_status="paused")) == DENY


def test_no_second_pause_in_the_same_outage_even_after_a_human_resumed():
    # Approved and executed, then a human resumed the queue: it's active again.
    history = [row("request_pause", "executed", "OUTAGE-001")]
    decision = decide("request_pause", "queue:otp_emails", otp_queue(), history)
    assert decision.verdict == DENY
    assert "resumed" in decision.reason


def test_rejected_pause_is_not_resubmitted_but_a_new_outage_may_ask():
    history = [row("request_pause", "rejected", "OUTAGE-001")]
    assert verdict("request_pause", "queue:otp_emails", otp_queue(), history) == DENY
    new_outage = otp_queue(open_outage_id="OUTAGE-002")
    assert verdict("request_pause", "queue:otp_emails", new_outage, history) == NEEDS_APPROVAL


def test_approved_pause_runs_only_if_still_needed():
    approved = [row("request_pause", "approved", "OUTAGE-001")]
    assert verdict("pause_queue", "queue:otp_emails", otp_queue(), approved) == ALLOW
    # The outage recovered before the human approved.
    assert verdict("pause_queue", "queue:otp_emails",
                   otp_queue(open_outage_id=None), approved) == DENY
    # Nobody approved anything.
    assert verdict("pause_queue", "queue:otp_emails", otp_queue(), []) == DENY
    # Already paused.
    assert verdict("pause_queue", "queue:otp_emails",
                   otp_queue(queue_status="paused"), approved) == DENY


# --- Payments: ledger first, then a human -----------------------------------

def test_ledger_check_is_automatic_for_payments_only():
    assert verdict("check_ledger", "job:20", payment_job()) == ALLOW
    assert verdict("check_ledger", "job:17", otp_job()) == DENY


def test_charged_payment_is_resolved_never_retried():
    charged = payment_job(ledger_charged=True)
    assert verdict("resolved_charged", "job:20", charged) == ALLOW
    decision = decide("request_payment_retry", "job:20", charged, [])
    assert decision.verdict == DENY
    assert "twice" in decision.reason


def test_resolved_charged_needs_a_charge_and_happens_once():
    assert verdict("resolved_charged", "job:20", payment_job()) == DENY  # not charged
    charged = payment_job(ledger_charged=True)
    assert verdict("resolved_charged", "job:20", charged,
                   [row("resolved_charged", "executed")]) == DENY


def test_uncharged_payment_retry_needs_approval():
    assert verdict("request_payment_retry", "job:20", payment_job()) == NEEDS_APPROVAL


def test_payment_retry_is_denied_before_the_ledger_is_checked():
    assert verdict("request_payment_retry", "job:20", payment_job(ledger_charged=None)) == DENY


@pytest.mark.parametrize("status", ["requested", "approved", "executed", "rejected"])
def test_payment_retry_request_is_never_repeated(status):
    history = [row("request_payment_retry", status)]
    assert verdict("request_payment_retry", "job:20", payment_job(), history) == DENY


def test_approved_payment_retry_rechecks_the_ledger():
    approved = [row("request_payment_retry", "approved")]
    assert verdict("retry_payment", "job:20", payment_job(), approved) == ALLOW
    assert verdict("retry_payment", "job:20", payment_job(ledger_charged=True), approved) == DENY
    assert verdict("retry_payment", "job:20", payment_job(), []) == DENY  # never approved


def test_approved_actions_are_never_carried_out_twice():
    # The execution row is written as 'approved' before acting. If the agent
    # crashes there, the human's approval is still on file, but the policy
    # sees the execution row and refuses to run it again.
    pause = [row("request_pause", "approved", "OUTAGE-001"),
             row("pause_queue", "approved", "OUTAGE-001")]
    assert verdict("pause_queue", "queue:otp_emails", otp_queue(), pause) == DENY
    retry = [row("request_payment_retry", "approved"), row("retry_payment", "approved")]
    assert verdict("retry_payment", "job:20", payment_job(), retry) == DENY


def test_bad_data_payment_is_never_retried():
    bad = payment_job(job_error_kind="ValidationError")
    assert verdict("request_payment_retry", "job:20", bad) == DENY


# --- check(): live facts from the database ----------------------------------

START = datetime(2026, 11, 28, 9, 20, 0, tzinfo=timezone.utc)


def at(seconds):
    return (START + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def conn():
    conn = connect(":memory:")
    create_tables(conn)
    agent_store.create_tables(conn)
    conn.executemany("INSERT INTO queues VALUES (?, 'active')",
                     [("otp_emails",), ("payments",)])
    conn.execute("INSERT INTO customers VALUES ('cust_0001', 'customer0001@example.com')")
    yield conn
    conn.close()


def add_failed_otp(conn, time):
    """One failed OTP job (attempts = 1) and its failed event. Returns (job_id, event_id)."""
    job_id = conn.execute(
        """INSERT INTO jobs (queue, job_type, status, attempts, error, customer_id, created_at)
           VALUES ('otp_emails', 'send_otp_email', 'failed', 1, 'SMTPConnectError: 421',
                   'cust_0001', ?)""",
        (time,),
    ).lastrowid
    event_id = conn.execute(
        """INSERT INTO events (time, job_id, event, detail)
           VALUES (?, ?, 'failed', 'SMTPConnectError: 421')""",
        (time, job_id),
    ).lastrowid
    return job_id, event_id


def add_payment(conn, txn, charged):
    job_id = conn.execute(
        """INSERT INTO jobs (queue, job_type, status, attempts, error, customer_id,
                             transaction_id, value_cents, created_at)
           VALUES ('payments', 'charge_payment', 'failed', 1,
                   'GatewayTimeout: no response', 'cust_0001', ?, 1000, ?)""",
        (txn, at(0)),
    ).lastrowid
    if charged:
        conn.execute(
            """INSERT INTO ledger (transaction_id, customer_id, amount_cents, charged_at)
               VALUES (?, 'cust_0001', 1000, ?)""",
            (txn, at(1)),
        )
    return job_id


def record(conn, action, target, status, outage_id=None):
    """A stand-in for actions.py (step f): write one row to the actions table."""
    conn.execute(
        """INSERT INTO actions (action, target, status, outage_id, real_time)
           VALUES (?, ?, ?, ?, '2026-11-29T10:00:00Z')""",
        (action, target, status, outage_id),
    )


def test_check_reads_the_open_outage_live(conn, tmp_path):
    stop = tmp_path / "STOP"
    assert policy.check(conn, "request_pause", "queue:otp_emails", stop).verdict == DENY
    for n in range(5):
        _, event_id = add_failed_otp(conn, at(n))
        grouping.assign(conn, event_id)
    assert policy.check(conn, "request_pause", "queue:otp_emails", stop).verdict == NEEDS_APPROVAL


def test_check_sees_the_stop_file(conn, tmp_path):
    stop = tmp_path / "STOP"
    job_id, _ = add_failed_otp(conn, at(0))
    assert policy.check(conn, "retry_otp", f"job:{job_id}", stop).verdict == ALLOW
    stop.write_text("stopped")
    assert policy.check(conn, "retry_otp", f"job:{job_id}", stop).verdict == DENY


def test_retry_of_job_a_never_blocks_job_b(conn, tmp_path):
    stop = tmp_path / "STOP"
    job_a, _ = add_failed_otp(conn, at(0))
    job_b, _ = add_failed_otp(conn, at(1))
    record(conn, "retry_otp", f"job:{job_a}", "executed")
    assert policy.check(conn, "retry_otp", f"job:{job_a}", stop).verdict == DENY
    assert policy.check(conn, "retry_otp", f"job:{job_b}", stop).verdict == ALLOW


def test_check_reads_the_ledger_live(conn, tmp_path):
    stop = tmp_path / "STOP"
    charged = add_payment(conn, "txn_0012", charged=True)
    not_charged = add_payment(conn, "txn_0059", charged=False)
    assert policy.check(conn, "request_payment_retry", f"job:{charged}", stop).verdict == DENY
    assert policy.check(conn, "resolved_charged", f"job:{charged}", stop).verdict == ALLOW
    assert policy.check(conn, "request_payment_retry",
                        f"job:{not_charged}", stop).verdict == NEEDS_APPROVAL


def test_check_denies_unknown_jobs_and_queues(conn, tmp_path):
    stop = tmp_path / "STOP"
    assert policy.check(conn, "retry_otp", "job:9999", stop).verdict == DENY
    assert policy.check(conn, "request_pause", "queue:nope", stop).verdict == DENY


def test_25_minute_failure_stream_gives_exactly_1_pause_request(conn, tmp_path):
    """The spec test: 1 outage, 3 chained incidents, 1 pause request.

    For every new incident the agent asks for a pause (as the mock brain
    suggests). Only the first one in the outage gets through; the others are
    denied because a request is already waiting.
    """
    stop = tmp_path / "STOP"
    target = "queue:otp_emails"
    decisions = []
    for second in range(0, 25 * 60, 30):
        _, event_id = add_failed_otp(conn, at(second))
        result = grouping.assign(conn, event_id)
        if result.new_incident or result.new_outage:
            decision = policy.check(conn, "request_pause", target, stop)
            decisions.append(decision.verdict)
            if decision.verdict == NEEDS_APPROVAL:
                record(conn, "request_pause", target, "requested", result.outage_id)

    assert conn.execute("SELECT COUNT(*) FROM outages").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 3
    requests = conn.execute(
        "SELECT COUNT(*) FROM actions WHERE action = 'request_pause'"
    ).fetchone()[0]
    assert requests == 1
    # INC-001 opens isolated: denied (no outage yet). Its 5th failure opens
    # the outage: request filed. INC-002 and INC-003: one already waiting.
    assert decisions == [DENY, NEEDS_APPROVAL, DENY, DENY]
