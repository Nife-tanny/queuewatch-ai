"""Tests for src/impact.py. Every expected number can be counted by eye."""

import pytest

from src.impact import BUSINESS_MAP, Impact, analyze, business_meaning
from src.shop_db import connect, create_tables


@pytest.fixture
def conn():
    """A tiny shop in memory with hand-made jobs."""
    conn = connect(":memory:")
    create_tables(conn)
    conn.executemany("INSERT INTO queues VALUES (?, 'active')",
                     [("otp_emails",), ("payments",)])
    conn.executemany("INSERT INTO customers VALUES (?, ?)",
                     [(f"cust_{n}", f"customer{n}@example.com") for n in range(1, 8)])

    jobs = [
        # id, type, status, customer, transaction, value_cents
        (1, "send_otp_email", "failed", "cust_1", None, None),
        (2, "send_otp_email", "failed", "cust_1", None, None),   # same customer again
        (3, "send_otp_email", "done",   "cust_2", None, None),   # failed, then retried OK
        (10, "charge_payment", "failed", "cust_3", "txn_3", 1000),  # timed out, charged anyway
        (11, "charge_payment", "failed", "cust_4", "txn_4", 2500),  # timed out, not charged
        (12, "charge_payment", "failed", "cust_5", "txn_5", -500),  # negative amount
        (13, "charge_payment", "failed", "cust_6", "txn_3", 700),   # reuses cust_3's txn ID
        (14, "charge_payment", "done",   "cust_7", "txn_7", 900),   # failed, then fixed
    ]
    for job_id, job_type, status, customer, txn, value in jobs:
        queue = "otp_emails" if job_type == "send_otp_email" else "payments"
        conn.execute(
            """INSERT INTO jobs (id, queue, job_type, status, customer_id,
                                 transaction_id, value_cents, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, '2026-11-28T09:20:00Z')""",
            (job_id, queue, job_type, status, customer, txn, value),
        )
    conn.executemany(
        """INSERT INTO ledger (transaction_id, customer_id, amount_cents, charged_at)
           VALUES (?, ?, ?, '2026-11-28T09:21:00Z')""",
        [("txn_3", "cust_3", 1000), ("txn_7", "cust_7", 900)],
    )
    yield conn
    conn.close()


def test_otp_failures(conn):
    impact = analyze(conn, [1, 2, 3])
    assert impact == Impact(
        failed_jobs=3,
        still_failed=2,      # job 3 was fixed
        customers=2,         # cust_1 twice, cust_2 once
        money_at_risk_cents=0,
        needs_reconciliation=0,
        needs_reconciliation_cents=0,
    )


def test_payment_failures(conn):
    impact = analyze(conn, [10, 11, 12, 13, 14])
    assert impact.failed_jobs == 5
    assert impact.still_failed == 4
    assert impact.customers == 5
    # 2500 (job 11, not charged) + 700 (job 13: the ledger charge for txn_3
    # belongs to cust_3, not cust_6). Not job 10 (charged), not job 12
    # (negative), not job 14 (fixed).
    assert impact.money_at_risk_cents == 3200
    # Job 10: failed, but the ledger shows the money was taken.
    assert impact.needs_reconciliation == 1
    assert impact.needs_reconciliation_cents == 1000


def test_repeated_ids_count_once(conn):
    assert analyze(conn, [11, 11, 11]).failed_jobs == 1


def test_no_jobs_gives_all_zeros(conn):
    assert analyze(conn, []) == Impact(0, 0, 0, 0, 0, 0)


def test_business_map_covers_every_job_type():
    assert set(BUSINESS_MAP) == {"send_otp_email", "charge_payment"}
    assert "signup" in business_meaning("send_otp_email")


def test_unknown_job_type_gets_a_fallback():
    assert "Unknown job type" in business_meaning("ship_parcel")


def test_job_waiting_for_its_retry_is_not_fixed_yet(conn):
    # Job 11 (uncharged timeout) was approved for a retry and is back to
    # 'pending'. Until the retry works it is still broken and still at risk.
    conn.execute("UPDATE jobs SET status = 'pending' WHERE id = 11")
    impact = analyze(conn, [11])
    assert impact.still_failed == 1
    assert impact.money_at_risk_cents == 2500
