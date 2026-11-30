"""The agent's hands: the only code that changes anything in the shop.

Every action asks policy.check() first, and every decision is traced.
- deny:           record a 'denied' row, change nothing.
- needs_approval: write a request file to approvals/pending/ and record a
                  'requested' row. A human decides by moving the file.
- allow:          record an 'approved' row and save it to disk BEFORE acting,
                  then act, then mark the row 'executed'. If the agent dies in
                  between, the 'approved' row is still there on restart, and
                  the policy refuses to do the same thing again.

What a human decides comes only from WHERE they move the file
(approvals/approved/ or approvals/rejected/), matched by its APR number to a
request the agent itself recorded. The file's contents are never read, so a
hand-made file can't make the agent do anything.

There is no delete function, and no function that reads environment variables
or files outside the project's own folders.
"""

import json
import re
from pathlib import Path

from src import policy
from src.policy import ALLOW, DENY, NEEDS_APPROVAL
from src.trace import now_text

APPROVALS_DIR = Path(__file__).resolve().parent.parent / "approvals"
APPROVAL_FILE = re.compile(r"(APR-\d{3,})\.json")

# Read-only or no-op actions: traced, but not put in the actions table.
READ_ONLY = {"no_action", "inspect_jobs", "check_ledger", "write_report"}

# A human-approved request, and the action that carries it out.
FOLLOW_UP = {"request_pause": "pause_queue", "request_payment_retry": "retry_payment"}


# --- What each allowed action actually changes -------------------------------

def target_name(target):
    """'job:17' -> '17', 'queue:otp_emails' -> 'otp_emails'."""
    return target.split(":", 1)[1]


def set_job_pending(conn, target):
    """Put a failed job back in the queue; the worker will try it again."""
    conn.execute("UPDATE jobs SET status = 'pending' WHERE id = ? AND status = 'failed'",
                 (target_name(target),))


def pause_queue(conn, target):
    conn.execute("UPDATE queues SET status = 'paused' WHERE name = ?", (target_name(target),))


def record_only(conn, target):
    """resolved_charged: the job stays 'failed'; the actions row is the record."""


EXECUTORS = {
    "retry_otp": set_job_pending,
    "retry_payment": set_job_pending,
    "pause_queue": pause_queue,
    "resolved_charged": record_only,
}


class Actions:
    """Every action the agent can take, each one behind policy.check()."""

    def __init__(self, conn, trace, approvals_dir=APPROVALS_DIR,
                 stop_file=policy.STOP_FILE, say=None):
        self.conn = conn
        self.trace = trace
        self.approvals_dir = Path(approvals_dir)
        self.stop_file = Path(stop_file)
        self.say = say or (lambda kind, text: None)  # the live monitor, if any
        self.ignored_files = set()  # junk approval files already logged once
        for folder in ("pending", "approved", "rejected"):
            (self.approvals_dir / folder).mkdir(parents=True, exist_ok=True)

    # --- The actions table ---------------------------------------------------

    def record(self, action, target, status, outage_id=None, incident_id=None,
               approval_id=None, reason=None, event_time=None):
        cursor = self.conn.execute(
            """INSERT INTO actions (action, target, status, outage_id, incident_id,
                                    approval_id, reason, real_time, event_time)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (action, target, status, outage_id, incident_id, approval_id, reason,
             now_text(), event_time),
        )
        return cursor.lastrowid

    def set_status(self, row_id, status, reason=None):
        if reason is None:
            self.conn.execute("UPDATE actions SET status = ? WHERE id = ?", (status, row_id))
        else:
            self.conn.execute("UPDATE actions SET status = ?, reason = ? WHERE id = ?",
                              (status, reason, row_id))

    def next_approval_id(self):
        count = self.conn.execute(
            "SELECT COUNT(*) FROM actions WHERE approval_id IS NOT NULL"
        ).fetchone()[0]
        return f"APR-{count + 1:03d}"

    # --- The one gate --------------------------------------------------------

    def perform(self, action, target, outage_id=None, incident_id=None, event_time=None):
        """Ask the policy, then deny, request approval, or act. Returns the Decision."""
        decision = policy.check(self.conn, action, target, self.stop_file)
        self.trace.log("policy_decision", event_time=event_time, action=action,
                       target=target, verdict=decision.verdict, reason=decision.reason,
                       outage_id=outage_id, incident_id=incident_id)
        self.say(decision.verdict, f"{action} {target}: {decision.reason}")
        where = dict(outage_id=outage_id, incident_id=incident_id, event_time=event_time)

        if decision.verdict == DENY:
            if action not in READ_ONLY:
                self.record(action, target, "denied", reason=decision.reason, **where)
                self.conn.commit()
            return decision

        if decision.verdict == NEEDS_APPROVAL:
            approval_id = self.next_approval_id()
            # File first, then the row: if we die in between, the redo simply
            # writes the same APR file again. (Row first could leave a request
            # nobody can see, blocking new requests for good.)
            self.write_request_file(approval_id, action, target, decision.reason, **where)
            self.record(action, target, "requested", approval_id=approval_id,
                        reason=decision.reason, **where)
            self.conn.commit()
            self.trace.log("approval_requested", event_time=event_time,
                           approval_id=approval_id, action=action, target=target)
            self.say("approval", f"{approval_id}: {action} {target} is waiting for a human")
            return decision

        executor = EXECUTORS.get(action)
        if executor is None:  # allowed, but nothing to change (no_action, reads)
            return decision
        row_id = self.record(action, target, "approved", reason=decision.reason, **where)
        self.conn.commit()          # on disk BEFORE acting
        executor(self.conn, target)
        self.set_status(row_id, "executed")
        self.conn.commit()
        self.trace.log("action_executed", event_time=event_time, action=action, target=target)
        self.say("executed", f"{action} {target}")
        return decision

    def write_request_file(self, approval_id, action, target, reason,
                           outage_id=None, incident_id=None, event_time=None):
        request = {
            "approval_id": approval_id,
            "action": action,
            "target": target,
            "outage_id": outage_id,
            "incident_id": incident_id,
            "reason": reason,
            "requested_at": now_text(),
            "event_time": event_time,
            "how_to_decide": ("Move this file to approvals/approved/ or approvals/rejected/. "
                              "Editing it changes nothing: only the folder counts."),
        }
        path = self.approvals_dir / "pending" / f"{approval_id}.json"
        path.write_text(json.dumps(request, indent=2) + "\n", encoding="utf-8")

    # --- Read-only and report actions ----------------------------------------

    def check_ledger(self, job_id, event_time=None):
        """Look up a payment job in the ledger. Returns {'charged': bool,
        'charges': n}, or None if the policy said no."""
        target = f"job:{job_id}"
        decision = policy.check(self.conn, "check_ledger", target, self.stop_file)
        if not decision.allowed:
            self.trace.log("policy_decision", event_time=event_time, action="check_ledger",
                           target=target, verdict=decision.verdict, reason=decision.reason)
            return None
        charges = self.conn.execute(
            """SELECT COUNT(*) FROM ledger JOIN jobs
                 ON ledger.transaction_id = jobs.transaction_id
                AND ledger.customer_id = jobs.customer_id
               WHERE jobs.id = ?""",
            (job_id,),
        ).fetchone()[0]
        result = {"charged": charges > 0, "charges": charges}
        self.trace.log("ledger_checked", event_time=event_time, target=target, **result)
        return result

    def write_report(self, report_id, write, event_time=None, kind="incident"):
        """Write a report through the given function (records.py), if allowed.

        kind is "incident" (INC-001) or "outage" (OUTAGE-001).
        """
        target = f"{kind}:{report_id}"
        decision = policy.check(self.conn, "write_report", target, self.stop_file)
        if not decision.allowed:
            self.trace.log("policy_decision", event_time=event_time, action="write_report",
                           target=target, verdict=decision.verdict, reason=decision.reason)
            return None
        path = write()
        self.trace.log("report_written", event_time=event_time, target=target, path=str(path))
        return path

    # --- Human decisions -----------------------------------------------------

    def process_approvals(self):
        """Read the humans' decisions from the folders, then carry out approved ones.

        Returns the request rows that changed (as dicts), so the caller can
        update the reports they belong to.
        """
        changed = []
        for folder in ("approved", "rejected"):
            for path in sorted((self.approvals_dir / folder).glob("*")):
                row = self.read_decision(path, folder)
                if row:
                    changed.append(row)
        self.conn.commit()

        approved = self.conn.execute(
            """SELECT * FROM actions WHERE status = 'approved'
               AND action IN ('request_pause', 'request_payment_retry') ORDER BY id"""
        ).fetchall()
        for row in approved:
            decision = self.perform(FOLLOW_UP[row["action"]], row["target"],
                                    row["outage_id"], row["incident_id"])
            if decision.allowed:
                self.set_status(row["id"], "executed")
            elif self.stop_file.exists():
                return changed  # stopped: leave it approved; nothing runs until reset
            else:
                # e.g. the outage recovered before the human approved: drop it.
                self.set_status(row["id"], "denied", reason=decision.reason)
            self.conn.commit()
            changed.append(dict(row))
        return changed

    def read_decision(self, path, folder):
        """Apply one decision file. Returns the request row if it changed, else None."""
        match = APPROVAL_FILE.fullmatch(path.name)
        row = None
        if match:
            row = self.conn.execute("SELECT * FROM actions WHERE approval_id = ?",
                                    (match.group(1),)).fetchone()
        if row is None:
            if path not in self.ignored_files:  # log a junk file once, not every pass
                self.ignored_files.add(path)
                self.trace.log("approval_file_ignored", file=path.name,
                               reason="not a request this agent made")
                self.say("deny", f"ignored approval file {path.name}: not a request this agent made")
            return None
        if row["status"] != "requested":
            return None  # already handled on an earlier pass
        self.set_status(row["id"], folder)  # 'approved' or 'rejected'
        self.trace.log("approval_decided", approval_id=row["approval_id"], decision=folder,
                       action=row["action"], target=row["target"])
        self.say("approval", f"{row['approval_id']} {folder} by a human")
        return dict(row)
