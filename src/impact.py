"""Impact analyzer: what a group of failed jobs means for the business, in numbers.

Every number here is counted in Python from the shop's own tables. Gemini is
given these numbers as facts and only writes the explanation around them, so
it can't invent "340 users".

This file doesn't decide which jobs belong together; grouping.py does that and
passes the job IDs in.
"""

from dataclasses import dataclass

# What each job type means to the business, in words a manager would use.
BUSINESS_MAP = {
    "send_otp_email": (
        "Users can't finish signup or log in: their one-time passcode email never arrives."
    ),
    "charge_payment": (
        "Orders aren't being paid. A timed-out payment may have charged the customer "
        "anyway, so it must never be retried blindly."
    ),
}


def business_meaning(job_type):
    """The business meaning of a job type, or a plain fallback for an unknown one."""
    return BUSINESS_MAP.get(job_type, f"Unknown job type '{job_type}': impact not mapped.")


@dataclass
class Impact:
    """The counted impact of a group of failed jobs."""
    failed_jobs: int                 # distinct jobs that failed
    still_failed: int                # of those, how many aren't fixed yet (not 'done')
    customers: int                   # distinct customers affected
    money_at_risk_cents: int         # payments still failed and NOT charged
    needs_reconciliation: int        # payments still failed but the ledger shows a charge
    needs_reconciliation_cents: int  # how much money that is


# One row per job: the facts we count with. "charged" is 1 if the ledger has
# a charge for this job's transaction AND this job's customer, else 0.
# Matching the customer too matters: customer 201's payment reuses customer
# 200's transaction ID, and 200's charge is not 201's money.
JOB_FACTS_SQL = """
    SELECT jobs.id, jobs.job_type, jobs.status, jobs.customer_id, jobs.value_cents,
           EXISTS (
               SELECT 1 FROM ledger
               WHERE ledger.transaction_id = jobs.transaction_id
                 AND ledger.customer_id = jobs.customer_id
           ) AS charged
    FROM jobs
    WHERE jobs.id IN ({placeholders})
"""


def analyze(conn, job_ids):
    """Count the impact of these failed jobs. Returns an Impact.

    job_ids: the IDs of jobs that failed (repeats are counted once).
    A job may have been fixed since (e.g. an OTP retry worked); it still counts
    as a failed job, but not as "still failed" or as money at risk. A job put
    back to 'pending' for a retry is not fixed yet, so it still counts.
    """
    job_ids = sorted(set(job_ids))
    if not job_ids:
        return Impact(0, 0, 0, 0, 0, 0)

    # One "?" per ID, so the IDs go in as data, never pasted into the SQL.
    placeholders = ", ".join("?" for _ in job_ids)
    rows = conn.execute(JOB_FACTS_SQL.format(placeholders=placeholders), job_ids).fetchall()

    customers = set()
    still_failed = 0
    money_at_risk = 0
    reconcile_count = 0
    reconcile_cents = 0

    for row in rows:
        customers.add(row["customer_id"])
        if row["status"] == "done":
            continue  # fixed since: not at risk any more
        # 'failed', or 'pending'/'running' while it waits for its retry:
        # not fixed until the retry has actually worked.
        still_failed += 1

        if row["job_type"] != "charge_payment":
            continue  # OTP emails carry no money
        value = row["value_cents"]
        if value <= 0:
            continue  # a zero or negative amount is bad data, not money owed
        if row["charged"]:
            # The provider took the money even though the job failed.
            # Not at risk: it needs checking against the order instead.
            reconcile_count += 1
            reconcile_cents += value
        else:
            money_at_risk += value

    return Impact(
        failed_jobs=len(rows),
        still_failed=still_failed,
        customers=len(customers),
        money_at_risk_cents=money_at_risk,
        needs_reconciliation=reconcile_count,
        needs_reconciliation_cents=reconcile_cents,
    )
