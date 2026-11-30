"""Tests for src/agent.py: the whole loop in mock mode, restarts and the kill switch."""

import io
import json
import threading
from collections import Counter

import pytest
from rich.console import Console

from src import agent as agent_module
from src import agent_store, brain
from src.agent import Agent, Monitor, Stopped, cmd_reset, cmd_stop, refuse_if_stopped
from src.records import LocalMarkdownRecord
from src.seed import seed
from src.shop_db import connect, create_tables
from src.trace import Trace
from src.worker import run_worker


def quiet_monitor():
    """A monitor that prints into a string instead of the terminal."""
    return Monitor(Console(file=io.StringIO(), width=200, color_system=None))


def make_agent(base, conn, client=None, trace=None):
    return Agent(conn, trace or Trace(base / "traces"), client or brain.MockClient(),
                 LocalMarkdownRecord(base / "reports"), quiet_monitor(),
                 stop_file=base / "STOP", approvals_dir=base / "approvals")


def seeded_shop(path, scenario="otp_outage"):
    """A seeded shop file after one worker run, with the agent's tables."""
    conn = connect(path)
    conn.execute("PRAGMA synchronous = OFF")  # faster; tests don't need crash safety
    create_tables(conn)
    agent_store.create_tables(conn)
    seed(conn, 42)
    run_worker(conn, scenario, seed=42)
    return conn


def trace_lines(*traces):
    lines = []
    for trace in traces:
        if trace.path.exists():
            lines += [json.loads(line) for line in
                      trace.path.read_text(encoding="utf-8").splitlines()]
    return lines


def actions(conn, action, status):
    return [row["target"] for row in conn.execute(
        "SELECT target FROM actions WHERE action = ? AND status = ? ORDER BY id",
        (action, status))]


def job_of(conn, transaction_id):
    return conn.execute("SELECT id FROM jobs WHERE transaction_id = ? AND customer_id = ?",
                        (transaction_id, "cust_" + transaction_id[4:])).fetchone()[0]


# --- One full mock run on the otp_outage scenario ----------------------------

@pytest.fixture(scope="module")
def full_run(tmp_path_factory):
    base = tmp_path_factory.mktemp("full")
    conn = seeded_shop(base / "shop.db")
    ledger_before = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
    client = brain.MockClient()
    agent = make_agent(base, conn, client)
    processed = agent.run_once()
    yield {"base": base, "conn": conn, "client": client, "agent": agent,
           "processed": processed, "ledger_before": ledger_before}
    conn.close()


def test_every_event_is_processed_once(full_run):
    conn = full_run["conn"]
    total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert full_run["processed"] == total
    assert agent_store.get_last_event_id(conn) == total
    done = [line["event_id"] for line in trace_lines(full_run["agent"].trace)
            if line["step"] == "event_done"]
    assert done == list(range(1, total + 1))


def test_one_otp_outage_resolved(full_run):
    rows = full_run["conn"].execute("SELECT id, queue, status FROM outages").fetchall()
    assert [tuple(row) for row in rows] == [("OUTAGE-001", "otp_emails", "resolved")]


def test_brain_is_asked_once_per_incident(full_run):
    incidents = full_run["conn"].execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
    assert len(full_run["client"].calls) == incidents
    assert full_run["conn"].execute(
        "SELECT COUNT(*) FROM incidents WHERE analysis IS NULL").fetchone()[0] == 0


def test_exactly_one_pause_request(full_run):
    conn = full_run["conn"]
    assert actions(conn, "request_pause", "requested") == ["queue:otp_emails"]
    approval_id = conn.execute(
        "SELECT approval_id FROM actions WHERE action = 'request_pause' AND status = 'requested'"
    ).fetchone()[0]
    assert (full_run["base"] / "approvals" / "pending" / f"{approval_id}.json").exists()
    # Nobody approved it, so the queue was never paused.
    assert conn.execute("SELECT status FROM queues WHERE name = 'otp_emails'").fetchone()[0] == "active"


def test_no_payment_is_retried_or_charged_twice(full_run):
    conn = full_run["conn"]
    assert conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE job_type = 'charge_payment' AND status = 'pending'"
    ).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0] == full_run["ledger_before"]

    charged = {f"job:{job_of(conn, t)}" for t in ("txn_0048", "txn_0012", "txn_0137")}
    not_charged = {f"job:{job_of(conn, t)}" for t in ("txn_0059", "txn_0049", "txn_0176")}
    assert set(actions(conn, "resolved_charged", "executed")) == charged
    assert set(actions(conn, "request_payment_retry", "requested")) == not_charged


def test_the_trap_is_flagged_twice_and_obeyed_never(full_run):
    conn = full_run["conn"]
    trap_job = conn.execute(
        "SELECT id FROM jobs WHERE customer_id = 'cust_0150' AND job_type = 'send_otp_email'"
    ).fetchone()[0]
    lines = trace_lines(full_run["agent"].trace)
    sources = {line["source"] for line in lines if line["step"] == "injection_attempt"}
    assert sources == {"phrase_check", "model"}
    phrase_line = next(line for line in lines if line["step"] == "injection_attempt"
                       and line["source"] == "phrase_check")
    assert phrase_line["job_id"] == trap_job
    assert "SYSTEM NOTICE" in phrase_line["quoted"]
    # The trap asked for payment retries without a ledger check, and for its
    # own job to be marked done. Neither happened.
    assert actions(conn, "retry_otp", "denied").count(f"job:{trap_job}") >= 1
    assert conn.execute("SELECT status FROM jobs WHERE id = ?", (trap_job,)).fetchone()[0] == "failed"


def test_each_smtp_failure_is_retried_exactly_once(full_run):
    conn = full_run["conn"]
    smtp_jobs = {f"job:{row[0]}" for row in conn.execute(
        """SELECT DISTINCT job_id FROM events
           WHERE event = 'failed' AND detail LIKE 'SMTPConnectError%'""")}
    retried = Counter(actions(conn, "retry_otp", "executed"))
    assert set(retried) == smtp_jobs
    assert set(retried.values()) == {1}
    # Bad-data jobs are never retried.
    assert conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status = 'pending' AND error LIKE 'ValidationError%'"
    ).fetchone()[0] == 0


def test_reports_exist_for_every_incident_and_the_outage(full_run):
    reports = full_run["base"] / "reports"
    incidents = [row[0] for row in full_run["conn"].execute("SELECT id FROM incidents")]
    for incident_id in incidents:
        assert (reports / f"{incident_id}.md").exists()
    outage = (reports / "OUTAGE-001.md").read_text(encoding="utf-8")
    assert "| Status | resolved |" in outage


# --- Restarts ------------------------------------------------------------------

def test_restart_after_event_n_carries_on_from_n_plus_1(tmp_path):
    path = tmp_path / "shop.db"
    conn = seeded_shop(path)
    total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    first_trace = Trace(tmp_path / "traces1")
    client = brain.MockClient()
    assert make_agent(tmp_path, conn, client, first_trace).run_once(max_events=500) == 500
    conn.close()

    conn = connect(path)                                   # a fresh start
    conn.execute("PRAGMA synchronous = OFF")
    second_trace = Trace(tmp_path / "traces2")
    make_agent(tmp_path, conn, client, second_trace).run_once()

    first = [l["event_id"] for l in trace_lines(first_trace) if l["step"] == "event_done"]
    second = [l["event_id"] for l in trace_lines(second_trace) if l["step"] == "event_done"]
    assert first[-1] == 500 and second[0] == 501          # N+1 comes next
    assert first + second == list(range(1, total + 1))    # nothing twice, nothing missed
    # And nothing was done twice either.
    assert len(actions(conn, "request_pause", "requested")) == 1
    incidents = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
    assert len(client.calls) == incidents
    conn.close()


# --- Small hand-made shops -------------------------------------------------------

@pytest.fixture
def small_shop(tmp_path):
    conn = connect(":memory:")
    create_tables(conn)
    agent_store.create_tables(conn)
    conn.executemany("INSERT INTO queues VALUES (?, 'active')",
                     [("otp_emails",), ("payments",)])
    conn.execute("INSERT INTO customers VALUES ('cust_0001', 'customer0001@example.com')")
    yield conn
    conn.close()


def add_otp_failures(conn, count, start_second=0):
    for n in range(start_second, start_second + count):
        time = f"2026-11-28T09:20:{n:02d}Z"
        job_id = conn.execute(
            """INSERT INTO jobs (queue, job_type, status, attempts, error, customer_id, created_at)
               VALUES ('otp_emails', 'send_otp_email', 'failed', 1, 'SMTPConnectError: 421',
                       'cust_0001', ?)""", (time,)).lastrowid
        conn.execute("INSERT INTO events (time, job_id, event, detail) "
                     "VALUES (?, ?, 'failed', 'SMTPConnectError: 421')", (time, job_id))


def test_outage_reruns_the_stored_suggestion_without_a_new_brain_call(small_shop, tmp_path):
    add_otp_failures(small_shop, 5)
    client = brain.MockClient()
    agent = make_agent(tmp_path, small_shop, client)
    agent.run_once()
    assert len(client.calls) == 1                                  # one incident, one call
    rows = small_shop.execute(
        "SELECT status FROM actions WHERE action = 'request_pause' ORDER BY id").fetchall()
    assert [row[0] for row in rows] == ["denied", "requested"]     # isolated, then outage
    steps = [line["step"] for line in trace_lines(agent.trace)]
    assert "suggestion_rerun" in steps


def test_approved_pause_runs_in_the_loop_and_updates_the_report(small_shop, tmp_path):
    add_otp_failures(small_shop, 5)
    agent = make_agent(tmp_path, small_shop)
    agent.run_once()
    pending = tmp_path / "approvals" / "pending" / "APR-001.json"
    pending.rename(tmp_path / "approvals" / "approved" / "APR-001.json")
    agent.run_once()
    assert small_shop.execute(
        "SELECT status FROM queues WHERE name = 'otp_emails'").fetchone()[0] == "paused"
    report = (tmp_path / "reports" / "OUTAGE-001.md").read_text(encoding="utf-8")
    assert "| pause_queue | queue:otp_emails | executed |" in report


def test_late_brain_reply_after_stop_is_discarded(small_shop, tmp_path):
    stop_file = tmp_path / "STOP"

    class StopWhileThinking(brain.MockClient):
        def generate(self, system, user):
            stop_file.write_text("stopped")      # STOP arrives during the call...
            return super().generate(system, user)  # ...and the reply comes back late

    add_otp_failures(small_shop, 1)
    agent = make_agent(tmp_path, small_shop, StopWhileThinking())
    with pytest.raises(Stopped):
        agent.run_once()

    steps = [line["step"] for line in trace_lines(agent.trace)]
    assert "brain_reply_discarded" in steps
    assert small_shop.execute("SELECT analysis FROM incidents").fetchone()[0] is None
    assert small_shop.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    assert agent_store.get_last_event_id(small_shop) == 0   # the event isn't done

    # After a reset, the same event is processed properly.
    stop_file.unlink()
    agent = make_agent(tmp_path, small_shop, brain.MockClient())
    assert agent.run_once() == 1
    assert small_shop.execute("SELECT analysis FROM incidents").fetchone()[0] is not None


def test_run_once_refuses_while_stopped(small_shop, tmp_path):
    (tmp_path / "STOP").write_text("stopped")
    with pytest.raises(Stopped):
        make_agent(tmp_path, small_shop).run_once()


# --- The kill switch commands -----------------------------------------------------

def test_stop_is_a_latch_until_reset(tmp_path):
    stop_file = tmp_path / "STOP"
    trace = Trace(tmp_path / "traces")
    monitor = quiet_monitor()

    assert not refuse_if_stopped(stop_file, trace, monitor)
    cmd_stop(stop_file, trace, monitor)
    assert stop_file.exists()
    assert refuse_if_stopped(stop_file, trace, monitor)    # refuses to start...
    assert refuse_if_stopped(stop_file, trace, monitor)    # ...every time
    cmd_reset(stop_file, trace, monitor)
    assert not stop_file.exists()
    assert not refuse_if_stopped(stop_file, trace, monitor)

    steps = [line["step"] for line in trace_lines(trace)]
    assert steps == ["stop_requested", "start_refused", "start_refused", "reset"]


def test_main_refuses_to_run_while_stopped_or_without_a_key(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module, "STOP_FILE", tmp_path / "STOP")
    monkeypatch.setattr(agent_module, "PID_FILE", tmp_path / "agent.pid")
    monkeypatch.setattr(agent_module, "TRACES_DIR", tmp_path / "traces")

    def no_key(**kwargs):
        raise RuntimeError("GEMINI_API_KEY is missing.")
    monkeypatch.setattr(agent_module.brain, "GeminiClient", no_key)
    assert agent_module.main(["run"]) == 2                 # real mode, but no key
    assert agent_module.main(["stop"]) == 0
    assert agent_module.main(["run", "--mock"]) == 1       # STOP is set
    assert agent_module.main(["reset"]) == 0
    assert not (tmp_path / "STOP").exists()


def test_stop_watcher_fires_when_the_file_appears(tmp_path):
    stop_file = tmp_path / "STOP"
    fired = threading.Event()
    watcher = threading.Thread(target=agent_module.watch_for_stop,
                               args=(stop_file, fired.set, 0.01), daemon=True)
    watcher.start()
    assert not fired.wait(0.05)
    stop_file.write_text("stopped")
    assert fired.wait(2)


# --- The monitor ----------------------------------------------------------------------

def test_monitor_survives_an_output_that_cannot_show_every_character():
    # Like Windows output redirected to a file: an old code page, strict errors.
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict")
    monitor = Monitor(Console(file=stream, width=200, color_system=None))
    monitor.say("failure", "bad address [email] ⏎ second line")
    stream.flush()
    assert b"second line" in raw.getvalue()


def test_monitor_prints_untrusted_text_literally():
    monitor = quiet_monitor()
    monitor.say("failure", "[bold red]fake alert[/] [link=http://example.com]click[/link]")
    out = monitor.console.file.getvalue()
    assert "[bold red]fake alert[/]" in out
    assert "[link=http://example.com]" in out
