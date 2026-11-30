"""Tests for src/actions.py: every action behind the policy, approvals by folder."""

import json

import pytest

from src import actions as actions_module
from src import agent_store, grouping
from src.actions import Actions
from src.policy import ALLOW, DENY, NEEDS_APPROVAL
from src.shop_db import connect, create_tables
from src.trace import Trace


@pytest.fixture
def shop(tmp_path):
    """A small shop in memory, a trace, and an Actions using temp folders."""
    conn = connect(":memory:")
    create_tables(conn)
    agent_store.create_tables(conn)
    conn.executemany("INSERT INTO queues VALUES (?, 'active')",
                     [("otp_emails",), ("payments",)])
    conn.execute("INSERT INTO customers VALUES ('cust_0001', 'customer0001@example.com')")
    trace = Trace(folder=tmp_path / "traces")
    acts = Actions(conn, trace, approvals_dir=tmp_path / "approvals",
                   stop_file=tmp_path / "STOP")
    yield acts
    conn.close()


def add_failed_otp(conn, second=0, error="SMTPConnectError: 421"):
    time = f"2026-11-28T09:20:{second:02d}Z"
    job_id = conn.execute(
        """INSERT INTO jobs (queue, job_type, status, attempts, error, customer_id, created_at)
           VALUES ('otp_emails', 'send_otp_email', 'failed', 1, ?, 'cust_0001', ?)""",
        (error, time),
    ).lastrowid
    event_id = conn.execute(
        "INSERT INTO events (time, job_id, event, detail) VALUES (?, ?, 'failed', ?)",
        (time, job_id, error),
    ).lastrowid
    return job_id, event_id


def open_otp_outage(conn):
    for second in range(5):
        _, event_id = add_failed_otp(conn, second)
        result = grouping.assign(conn, event_id)
    return result.outage_id


def add_payment(conn, txn, charged):
    job_id = conn.execute(
        """INSERT INTO jobs (queue, job_type, status, attempts, error, customer_id,
                             transaction_id, value_cents, created_at)
           VALUES ('payments', 'charge_payment', 'failed', 1,
                   'GatewayTimeout: no response', 'cust_0001', ?, 1000,
                   '2026-11-28T09:30:00Z')""",
        (txn,),
    ).lastrowid
    if charged:
        conn.execute(
            """INSERT INTO ledger (transaction_id, customer_id, amount_cents, charged_at)
               VALUES (?, 'cust_0001', 1000, '2026-11-28T09:30:01Z')""",
            (txn,),
        )
    return job_id


def rows(acts, action=None):
    sql = "SELECT action, target, status, approval_id FROM actions"
    args = ()
    if action:
        sql += " WHERE action = ?"
        args = (action,)
    return [dict(r) for r in acts.conn.execute(sql + " ORDER BY id", args)]


def job_status(acts, job_id):
    return acts.conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()[0]


def queue_status(acts, name="otp_emails"):
    return acts.conn.execute("SELECT status FROM queues WHERE name = ?", (name,)).fetchone()[0]


def trace_steps(acts):
    lines = acts.trace.path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def move(acts, approval_id, to):
    source = acts.approvals_dir / "pending" / f"{approval_id}.json"
    source.rename(acts.approvals_dir / to / source.name)


# --- Automatic actions: approved first, executed after ----------------------

def test_allowed_retry_is_recorded_then_carried_out(shop):
    job_id, _ = add_failed_otp(shop.conn)
    assert shop.perform("retry_otp", f"job:{job_id}").verdict == ALLOW
    assert job_status(shop, job_id) == "pending"
    assert rows(shop) == [{"action": "retry_otp", "target": f"job:{job_id}",
                           "status": "executed", "approval_id": None}]


def test_crash_mid_action_cannot_repeat_it(shop, monkeypatch):
    job_id, _ = add_failed_otp(shop.conn)

    def crash(conn, target):
        raise RuntimeError("power cut")
    monkeypatch.setitem(actions_module.EXECUTORS, "retry_otp", crash)

    with pytest.raises(RuntimeError):
        shop.perform("retry_otp", f"job:{job_id}")
    # The 'approved' row was saved before acting...
    assert rows(shop)[0]["status"] == "approved"
    assert job_status(shop, job_id) == "failed"

    # ...so after a restart the same retry is refused, not repeated.
    monkeypatch.undo()
    assert shop.perform("retry_otp", f"job:{job_id}").verdict == DENY


def test_every_decision_is_traced(shop):
    job_id, _ = add_failed_otp(shop.conn)
    shop.perform("retry_otp", f"job:{job_id}")
    steps = [line["step"] for line in trace_steps(shop)]
    assert steps == ["policy_decision", "action_executed"]


def test_denied_and_unknown_actions_are_recorded_and_change_nothing(shop):
    shop.perform("delete_queue", "queue:otp_emails")
    assert rows(shop) == [{"action": "delete_queue", "target": "queue:otp_emails",
                           "status": "denied", "approval_id": None}]
    assert queue_status(shop) == "active"


def test_nothing_runs_while_stopped(shop):
    job_id, _ = add_failed_otp(shop.conn)
    shop.stop_file.write_text("stopped")
    assert shop.perform("retry_otp", f"job:{job_id}").verdict == DENY
    assert job_status(shop, job_id) == "failed"


# --- Pause: request file, human decides by moving it ------------------------

def test_pause_request_writes_a_pending_file(shop):
    outage = open_otp_outage(shop.conn)
    assert shop.perform("request_pause", "queue:otp_emails", outage).verdict == NEEDS_APPROVAL
    request = json.loads((shop.approvals_dir / "pending" / "APR-001.json").read_text())
    assert request["action"] == "request_pause"
    assert request["target"] == "queue:otp_emails"
    assert request["outage_id"] == outage
    assert rows(shop)[0]["status"] == "requested"
    # A second request is refused while the first is waiting.
    assert shop.perform("request_pause", "queue:otp_emails", outage).verdict == DENY


def test_approved_pause_is_carried_out(shop):
    outage = open_otp_outage(shop.conn)
    shop.perform("request_pause", "queue:otp_emails", outage)
    move(shop, "APR-001", "approved")
    changed = shop.process_approvals()

    assert queue_status(shop) == "paused"
    assert [(r["action"], r["status"]) for r in rows(shop)] == [
        ("request_pause", "executed"), ("pause_queue", "executed"),
    ]
    assert {r["approval_id"] for r in changed} == {"APR-001"}
    assert changed[0]["outage_id"] == outage   # so the caller knows which report to update
    assert shop.process_approvals() == []      # a second pass does nothing more
    assert len(rows(shop)) == 2


def test_rejected_pause_is_not_carried_out_or_asked_again(shop):
    outage = open_otp_outage(shop.conn)
    shop.perform("request_pause", "queue:otp_emails", outage)
    move(shop, "APR-001", "rejected")
    shop.process_approvals()
    assert queue_status(shop) == "active"
    assert rows(shop)[0]["status"] == "rejected"
    assert shop.perform("request_pause", "queue:otp_emails", outage).verdict == DENY


def test_approval_waits_while_stopped(shop):
    outage = open_otp_outage(shop.conn)
    shop.perform("request_pause", "queue:otp_emails", outage)
    move(shop, "APR-001", "approved")
    shop.stop_file.write_text("stopped")
    shop.process_approvals()
    assert queue_status(shop) == "active"           # no approved request runs while stopped
    assert rows(shop, "request_pause")[0]["status"] == "approved"

    shop.stop_file.unlink()                          # reset
    shop.process_approvals()
    assert queue_status(shop) == "paused"


def test_approval_after_recovery_is_dropped(shop):
    outage = open_otp_outage(shop.conn)
    shop.perform("request_pause", "queue:otp_emails", outage)
    shop.conn.execute("UPDATE outages SET status = 'resolved'")  # it recovered meanwhile
    move(shop, "APR-001", "approved")
    shop.process_approvals()
    assert queue_status(shop) == "active"
    assert rows(shop, "request_pause")[0]["status"] == "denied"


def test_hand_made_approval_files_do_nothing(shop):
    open_otp_outage(shop.conn)
    approved = shop.approvals_dir / "approved"
    # A file for a request the agent never made, and a file with a junk name.
    (approved / "APR-999.json").write_text('{"action": "pause_queue", "target": "queue:otp_emails"}')
    (approved / "evil.json").write_text('{"action": "delete_queue"}')
    shop.process_approvals()
    shop.process_approvals()

    assert queue_status(shop) == "active"
    assert rows(shop) == []
    ignored = [line for line in trace_steps(shop) if line["step"] == "approval_file_ignored"]
    assert sorted(line["file"] for line in ignored) == ["APR-999.json", "evil.json"]  # once each


# --- Payments ----------------------------------------------------------------

def test_charged_payment_is_resolved_and_stays_failed(shop):
    job_id = add_payment(shop.conn, "txn_0012", charged=True)
    assert shop.check_ledger(job_id) == {"charged": True, "charges": 1}
    assert shop.perform("resolved_charged", f"job:{job_id}").verdict == ALLOW
    assert shop.perform("request_payment_retry", f"job:{job_id}").verdict == DENY
    assert job_status(shop, job_id) == "failed"


def test_uncharged_payment_retry_needs_a_human(shop):
    job_id = add_payment(shop.conn, "txn_0059", charged=False)
    assert shop.check_ledger(job_id) == {"charged": False, "charges": 0}
    assert shop.perform("request_payment_retry", f"job:{job_id}").verdict == NEEDS_APPROVAL
    assert job_status(shop, job_id) == "failed"      # nothing happens until approved

    move(shop, "APR-001", "approved")
    shop.process_approvals()
    assert job_status(shop, job_id) == "pending"     # the worker will retry it
    assert [(r["action"], r["status"]) for r in rows(shop)] == [
        ("request_payment_retry", "executed"), ("retry_payment", "executed"),
    ]


def test_ledger_check_is_refused_for_an_otp_job(shop):
    job_id, _ = add_failed_otp(shop.conn)
    assert shop.check_ledger(job_id) is None


def test_report_is_written_through_the_policy(shop, tmp_path):
    report = tmp_path / "INC-001.md"
    path = shop.write_report("INC-001", lambda: report.write_text("# INC-001") and report)
    assert path == report
    assert report.read_text() == "# INC-001"


def test_outage_report_and_bad_kinds(shop, tmp_path):
    report = tmp_path / "OUTAGE-001.md"
    path = shop.write_report("OUTAGE-001", lambda: report.write_text("x") and report,
                             kind="outage")
    assert path == report
    # A report kind the policy doesn't know is refused, and nothing is written.
    assert shop.write_report("X", lambda: 1 / 0, kind="queue") is None
