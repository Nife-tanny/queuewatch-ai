"""The worker: runs pending jobs once each and records what happened.

Run:
    python -m src.worker --scenario otp_outage
    python -m src.worker --scenario otp_outage --delay 0.2   # slow, for a live demo

For each job it updates the job row, writes a ledger row if the payment
provider took money, and logs events. It never retries a failed job:
deciding about retries is the agent's job (and policy.py's).
"""

import argparse
import time
from datetime import datetime, timedelta, timezone

from src.scenarios import SCENARIOS, decide
from src.shop_db import connect

# How long one attempt takes on the fake clock.
PROCESSING_SECONDS = 1

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse_time(text):
    return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=timezone.utc)


def to_text(moment):
    return moment.strftime(TIME_FORMAT)


def start_clock(conn):
    """Where the fake clock starts for this run: the time of the last event.

    On a fresh database there are no events yet, so this returns None and the
    clock simply jumps to the first job's created_at.
    """
    row = conn.execute("SELECT MAX(time) AS last FROM events").fetchone()
    return parse_time(row["last"]) if row["last"] else None


def find_duplicate(conn, job):
    """Return the ID of an earlier job with the same transaction_id, or None."""
    if job["transaction_id"] is None:
        return None
    row = conn.execute(
        "SELECT MIN(id) AS first FROM jobs WHERE transaction_id = ? AND id < ?",
        (job["transaction_id"], job["id"]),
    ).fetchone()
    return row["first"]


def log_event(conn, moment, job_id, event, detail=None):
    conn.execute(
        "INSERT INTO events (time, job_id, event, detail) VALUES (?, ?, ?, ?)",
        (to_text(moment), job_id, event, detail),
    )


def process_job(conn, job, scenario, seed, clock):
    """Run one job once. Returns (finish time on the fake clock, final status)."""
    # The attempt happens now on the fake clock, but never before the job exists.
    created = parse_time(job["created_at"])
    attempt_time = created if clock is None else max(clock, created)
    finish_time = attempt_time + timedelta(seconds=PROCESSING_SECONDS)

    conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (job["id"],))
    log_event(conn, attempt_time, job["id"], "started")

    email = conn.execute(
        "SELECT email FROM customers WHERE id = ?", (job["customer_id"],)
    ).fetchone()["email"]
    outcome = decide(
        scenario, job, email, seed,
        attempt_time=to_text(attempt_time),
        duplicate_of=find_duplicate(conn, job),
    )

    # The "payment provider" records the charge, even if the worker never
    # hears back (a timeout). The worker itself can't see this table's truth.
    if outcome.charged:
        conn.execute(
            """INSERT INTO ledger (transaction_id, customer_id, amount_cents, charged_at)
               VALUES (?, ?, ?, ?)""",
            (job["transaction_id"], job["customer_id"], job["value_cents"],
             to_text(finish_time)),
        )

    conn.execute(
        "UPDATE jobs SET status = ?, attempts = attempts + 1, error = ? WHERE id = ?",
        (outcome.status, outcome.error, job["id"]),
    )
    event = "succeeded" if outcome.status == "done" else "failed"
    log_event(conn, finish_time, job["id"], event, outcome.error)

    conn.commit()  # save after every job, so anyone watching sees progress
    return finish_time, outcome.status


# The oldest pending job in an active queue, or nothing.
NEXT_JOB_SQL = """
    SELECT jobs.* FROM jobs
    JOIN queues ON queues.name = jobs.queue
    WHERE jobs.status = 'pending' AND queues.status = 'active'
    ORDER BY jobs.id
    LIMIT 1
"""


def run_worker(conn, scenario, seed=42, delay=0):
    """Process pending jobs in active queues, oldest first, until none are left.

    The next job is looked up fresh every time round the loop, so changes made
    while the worker runs are seen straight away: a job set back to pending is
    picked up, and a queue that gets paused stops being worked on.

    Returns a summary dict with counts.
    """
    clock = start_clock(conn)
    summary = {"processed": 0, "done": 0, "failed": 0}
    while True:
        job = conn.execute(NEXT_JOB_SQL).fetchone()
        if job is None:
            break
        clock, status = process_job(conn, dict(job), scenario, seed, clock)
        summary["processed"] += 1
        summary[status] += 1
        if delay:
            time.sleep(delay)  # real seconds; the fake clock is not affected

    # Jobs left waiting because their queue is paused.
    paused = conn.execute(
        """SELECT jobs.queue, COUNT(*) AS n FROM jobs
           JOIN queues ON queues.name = jobs.queue
           WHERE jobs.status = 'pending' AND queues.status = 'paused'
           GROUP BY jobs.queue ORDER BY jobs.queue"""
    ).fetchall()
    summary["skipped"] = {row["queue"]: row["n"] for row in paused}
    return summary


def main():
    parser = argparse.ArgumentParser(description="Run pending jobs once each.")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="normal",
                        help="which failures to simulate (default: normal)")
    parser.add_argument("--seed", type=int, default=42,
                        help="random seed for failures (default 42)")
    parser.add_argument("--delay", type=float, default=0,
                        help="real seconds to sleep between jobs (default 0)")
    args = parser.parse_args()

    conn = connect()
    summary = run_worker(conn, args.scenario, args.seed, args.delay)
    conn.close()

    print(f"Scenario {args.scenario}: processed {summary['processed']} jobs "
          f"({summary['done']} done, {summary['failed']} failed)")
    for queue, n in summary["skipped"].items():
        print(f"  skipped {n} jobs in paused queue {queue}")


if __name__ == "__main__":
    main()
