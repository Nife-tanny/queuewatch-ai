"""The policy engine: the only place that says yes or no to an action.

The brain only suggests. Every action, suggested or not, comes here first.
There are three answers:
  allow           run it now
  needs_approval  file a request; a human decides
  deny            don't, and log why

Two layers:
  decide()  pure rules: given the facts and the action history, decide.
            No database, so every rule is easy to test on its own.
  check()   reads the live facts and history (read-only queries, plus
            whether the STOP file exists), then calls decide(). The rest of
            the agent always calls check(), so the facts are never second-hand.

There is no rule for deleting anything: no delete action exists in the code,
and any action name not on the allowlist is denied.
"""

import re
from dataclasses import dataclass
from pathlib import Path

from src.grouping import error_kind

STOP_FILE = Path(__file__).resolve().parent.parent / "STOP"

ALLOW, NEEDS_APPROVAL, DENY = "allow", "needs_approval", "deny"

# A target is "job:17", "queue:otp_emails", "incident:INC-001" or
# "outage:OUTAGE-001". Nothing else.
TARGET = re.compile(r"(job|queue|incident|outage):([A-Za-z0-9_-]{1,40})")


@dataclass
class Decision:
    verdict: str  # ALLOW, NEEDS_APPROVAL or DENY
    reason: str

    @property
    def allowed(self):
        return self.verdict == ALLOW


@dataclass
class Facts:
    """Live facts about the action's target, read just before deciding."""
    stopped: bool = False             # the STOP file exists
    exists: bool = True               # the target job / queue exists
    queue: str | None = None          # the queue concerned (a job's own queue)
    queue_status: str | None = None   # live: 'active' or 'paused'
    open_outage_id: str | None = None # the queue's open outage right now, if any
    job_type: str | None = None
    job_status: str | None = None
    job_attempts: int | None = None
    job_error_kind: str | None = None # from the cleaned error text
    ledger_charged: bool | None = None  # payments: does the ledger show a charge?


def allow(reason):
    return Decision(ALLOW, reason)


def approval(reason):
    return Decision(NEEDS_APPROVAL, reason)


def deny(reason):
    return Decision(DENY, reason)


def has(history, action, statuses, outage_id=None):
    """Is there a row in the history for this action with one of these statuses?
    With outage_id, only rows from that outage count."""
    return any(
        row["action"] == action
        and row["status"] in statuses
        and (outage_id is None or row["outage_id"] == outage_id)
        for row in history
    )


# --- One rule per action ----------------------------------------------------
# Each takes (facts, history) and returns a Decision. history holds every
# earlier action row for this same target, oldest first.

def rule_always(facts, history):
    return allow("read-only or record-keeping: automatic")


def rule_check_ledger(facts, history):
    if facts.job_type != "charge_payment":
        return deny("only payment jobs have ledger entries")
    return allow("read-only ledger lookup: automatic")


def rule_retry_otp(facts, history):
    if facts.job_type != "send_otp_email":
        return deny("only OTP jobs are retried automatically")
    if facts.job_status != "failed":
        return deny("the job is not failed")
    if facts.job_error_kind == "ValidationError":
        return deny("bad data: a retry can't fix it")
    if facts.job_attempts != 1:
        return deny("a retry is only allowed after the worker's one original try")
    if has(history, "retry_otp", ("approved", "executed")):
        return deny("this job was already retried once")
    if facts.open_outage_id:
        return deny(f"{facts.open_outage_id} is still open: OTP retries wait for recovery")
    if facts.queue_status == "paused":
        return deny("the queue is paused: the retry would not run")
    return allow("first retry of an OTP job, no open outage: automatic, once")


def rule_request_pause(facts, history):
    outage = facts.open_outage_id
    if not outage:
        return deny("the queue has no open outage now: no pause")
    if facts.queue_status == "paused":
        return deny("the queue is already paused (live state)")
    if has(history, "request_pause", ("requested",)):
        return deny("a pause request for this queue is already waiting for a human")
    if has(history, "request_pause", ("approved", "executed"), outage):
        return deny(f"already paused once in {outage}; a human resumed it, so not again")
    if has(history, "request_pause", ("rejected",), outage):
        return deny(f"a human rejected pausing in {outage}; not resubmitted automatically")
    return approval(f"{outage} is open: pausing the queue needs human approval")


def rule_pause_queue(facts, history):
    """Carry out a pause a human has approved (re-checked at the last moment)."""
    outage = facts.open_outage_id
    if not outage:
        return deny("the outage is over: the approved pause is no longer needed")
    if not has(history, "request_pause", ("approved",), outage):
        return deny(f"no approved pause request for {outage}")
    if has(history, "pause_queue", ("approved", "executed"), outage):
        return deny(f"the pause for {outage} was already carried out")
    if facts.queue_status == "paused":
        return deny("the queue is already paused (live state)")
    return allow(f"human-approved pause during {outage}")


def rule_resolved_charged(facts, history):
    if facts.job_type != "charge_payment" or facts.job_status != "failed":
        return deny("only a failed payment job can be resolved this way")
    if not facts.ledger_charged:
        return deny("the ledger shows no charge for this job")
    if has(history, "resolved_charged", ("approved", "executed")):
        return deny("already recorded as resolved_charged")
    return allow("the ledger shows the charge went through: record it, never retry")


def payment_retry_blockers(facts):
    """Reasons a payment job must not be retried, or None."""
    if facts.job_type != "charge_payment":
        return "not a payment job"
    if facts.job_status != "failed":
        return "the job is not failed"
    if facts.job_error_kind == "ValidationError":
        return "bad data: a retry can't fix it"
    if facts.ledger_charged is None:
        return "the ledger hasn't been checked"
    if facts.ledger_charged:
        return "the ledger shows a charge: a retry would charge the customer twice"
    return None


def rule_request_payment_retry(facts, history):
    blocker = payment_retry_blockers(facts)
    if blocker:
        return deny(blocker)
    if has(history, "request_payment_retry", ("requested",)):
        return deny("a retry request for this payment is already waiting for a human")
    if has(history, "request_payment_retry", ("approved", "executed")):
        return deny("a retry of this payment was already approved")
    if has(history, "request_payment_retry", ("rejected",)):
        return deny("a human rejected retrying this payment; not resubmitted automatically")
    return approval("the ledger shows no charge: a human must approve the retry")


def rule_retry_payment(facts, history):
    """Carry out a payment retry a human has approved (ledger re-checked now)."""
    if not has(history, "request_payment_retry", ("approved",)):
        return deny("no approved retry request for this payment")
    if has(history, "retry_payment", ("approved", "executed")):
        return deny("this payment retry was already carried out")
    blocker = payment_retry_blockers(facts)
    if blocker:
        return deny(blocker)
    return allow("human-approved retry, ledger still shows no charge")


# The allowlist: every action the agent may ever do, its rule, and the kind of
# target it takes. Anything not in here is denied.
RULES = {
    "no_action":             (rule_always, ("incident", "queue", "job")),
    "inspect_jobs":          (rule_always, ("incident", "queue", "job")),
    "write_report":          (rule_always, ("incident", "outage")),
    "check_ledger":          (rule_check_ledger, ("job",)),
    "retry_otp":             (rule_retry_otp, ("job",)),
    "request_pause":         (rule_request_pause, ("queue",)),
    "pause_queue":           (rule_pause_queue, ("queue",)),
    "resolved_charged":      (rule_resolved_charged, ("job",)),
    "request_payment_retry": (rule_request_payment_retry, ("job",)),
    "retry_payment":         (rule_retry_payment, ("job",)),
}


def decide(action, target, facts, history):
    """The pure rules. Returns a Decision."""
    if facts.stopped:
        return deny("the agent is stopped (STOP file): nothing runs")
    if action not in RULES:
        return deny(f"'{action}' is not on the allowlist")
    rule, target_kinds = RULES[action]
    match = TARGET.fullmatch(target or "")
    if not match or match.group(1) not in target_kinds:
        return deny(f"'{action}' needs a target of kind: {', '.join(target_kinds)}")
    if not facts.exists:
        return deny(f"{target} does not exist")
    return rule(facts, history)


# --- Reading the live facts -------------------------------------------------

def read_facts(conn, target, stop_file=STOP_FILE):
    """Look up the live facts for a target. Read-only."""
    facts = Facts(stopped=Path(stop_file).exists())
    match = TARGET.fullmatch(target or "")
    if not match:
        return facts
    kind, name = match.groups()

    if kind == "job":
        job = conn.execute(
            """SELECT jobs.*, EXISTS (
                   SELECT 1 FROM ledger
                   WHERE ledger.transaction_id = jobs.transaction_id
                     AND ledger.customer_id = jobs.customer_id
               ) AS charged
               FROM jobs WHERE id = ?""",
            (name,),
        ).fetchone()
        if job is None:
            facts.exists = False
            return facts
        facts.queue = job["queue"]
        facts.job_type = job["job_type"]
        facts.job_status = job["status"]
        facts.job_attempts = job["attempts"]
        facts.job_error_kind = error_kind(job["error"]) if job["error"] else None
        if job["job_type"] == "charge_payment":
            facts.ledger_charged = bool(job["charged"])
    elif kind == "queue":
        facts.queue = name

    if facts.queue:
        queue = conn.execute("SELECT status FROM queues WHERE name = ?",
                             (facts.queue,)).fetchone()
        if queue is None:
            facts.exists = False
            return facts
        facts.queue_status = queue["status"]
        outage = conn.execute(
            "SELECT id FROM outages WHERE queue = ? AND status = 'open'", (facts.queue,)
        ).fetchone()
        facts.open_outage_id = outage["id"] if outage else None
    return facts


def read_history(conn, target):
    """Every earlier action on this target, oldest first. Read-only."""
    rows = conn.execute(
        "SELECT action, status, outage_id FROM actions WHERE target = ? ORDER BY id",
        (target,),
    ).fetchall()
    return [dict(row) for row in rows]


def check(conn, action, target, stop_file=STOP_FILE):
    """Decide on an action using live facts and history. Returns a Decision."""
    facts = read_facts(conn, target, stop_file)
    return decide(action, target, facts, read_history(conn, target))
