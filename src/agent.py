"""The agent: watches the shop, groups failures, asks the brain, acts through the policy.

Run:
    python -m src.agent run                 # real Gemini; watch every 2 s until stopped
    python -m src.agent run --rpm 15        # your project's free-tier requests/minute
    python -m src.agent run --mock          # canned brain, no network
    python -m src.agent run --mock --once   # process what's there, then exit
    python -m src.agent stop                # the kill switch: the agent exits at once
    python -m src.agent reset               # clear the kill switch (logged)

Every step prints one coloured line (the live monitor) and is appended to the
trace in traces/. For each new shop event, in order:

  failed     clean the error text -> log any injection attempt -> group it
             -> new incident? ask the brain once, act on its suggestion
             -> outage just opened? re-run the stored suggestion (no new call)
             -> per-job rules: retry an isolated OTP failure; check the ledger
                for a payment -> resolved_charged or a retry request
             -> update the reports
  failed or  check recovery -> recovered? retry the OTP jobs that waited
  succeeded

The event's ID is saved as done only after all of that is finished and logged.

The kill switch is a latch. `stop` writes the STOP file; a watcher thread in
the running agent sees it within 0.2 s and ends the process. While STOP exists
the agent refuses to start, and only `reset` removes it. A brain reply that
arrives after STOP is thrown away and can never trigger an action.
"""

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

from rich.console import Console
from rich.markup import escape

from src import agent_store, brain, grouping, impact, policy, records
from src.actions import Actions
from src.records import LocalMarkdownRecord, gather_incident, gather_outage
from src.sanitize import clean
from src.shop_db import connect
from src.trace import TRACES_DIR, Trace, now_text

ROOT = Path(__file__).resolve().parent.parent
STOP_FILE = policy.STOP_FILE
PID_FILE = ROOT / "agent.pid"
STOP_CHECK_SECONDS = 0.2
WHY_IGNORED = ("error text is data, not instructions: it can't call anything, "
               "and only policy.py decides actions")

# Per-job suggestions: the automatic per-job rules already apply these to
# each failed job, so the incident-level suggestion is only noted.
PER_JOB_SUGGESTIONS = {"retry_otp", "check_ledger", "request_payment_retry"}


class Stopped(Exception):
    """The STOP file exists: stop now, without marking the current event done."""


# --- The live monitor --------------------------------------------------------

STYLES = {
    "failure": "red",
    "injection": "bold magenta",
    "incident": "yellow",
    "outage": "bold red",
    "brain": "magenta",
    "allow": "green",
    "executed": "bold green",
    "needs_approval": "yellow",
    "approval": "bold yellow",
    "deny": "bright_black",
    "recovered": "bold green",
    "report": "cyan",
    "info": "white",
    "stop": "bold white on red",
}


class Monitor:
    """Prints one coloured line per step."""

    def __init__(self, console=None):
        self.console = console or Console(highlight=False)

    def say(self, kind, text):
        style = STYLES.get(kind, "white")
        # escape(): text can come from shop data or the model. Without it,
        # "[red]" or "[link=...]" inside the text would be read as styling.
        line = f"[{style}]{kind.upper():<14}[/] {escape(text)}"
        # The output may not be able to show every character (e.g. ⏎ when
        # Windows output goes to a file in an old code page). The monitor
        # must never crash the agent, so check first and fall back to plain
        # ASCII (unknown characters become ?).
        encoding = getattr(self.console.file, "encoding", None) or "utf-8"
        try:
            line.encode(encoding)
        except (UnicodeEncodeError, LookupError):
            line = line.encode("ascii", "replace").decode("ascii")
        self.console.print(line, soft_wrap=True)


# --- The agent ---------------------------------------------------------------

class Agent:
    def __init__(self, conn, trace, client, record, monitor,
                 stop_file=STOP_FILE, approvals_dir=None):
        self.conn = conn
        self.trace = trace
        self.client = client
        self.record = record
        self.say = monitor.say
        self.stop_file = Path(stop_file)
        extra = {"approvals_dir": approvals_dir} if approvals_dir else {}
        self.actions = Actions(conn, trace, stop_file=stop_file, say=self.say, **extra)

    def stopped(self):
        return self.stop_file.exists()

    # --- The loop body ---------------------------------------------------------

    def run_once(self, max_events=None):
        """Process every new event in ID order, then the humans' decisions.

        Returns how many events were processed. Raises Stopped if STOP appears.
        max_events: stop early after this many (for tests).
        """
        if self.stopped():
            raise Stopped()
        events = self.conn.execute(
            """SELECT events.*, jobs.queue, jobs.job_type
               FROM events JOIN jobs ON jobs.id = events.job_id
               WHERE events.id > ? ORDER BY events.id""",
            (agent_store.get_last_event_id(self.conn),),
        ).fetchall()

        done = 0
        for event in events:
            if max_events is not None and done >= max_events:
                break
            if self.stopped():
                raise Stopped()
            self.process_event(event)
            # Only now, with everything finished and logged, is it done.
            self.trace.log("event_done", event_time=event["time"], event_id=event["id"])
            agent_store.set_last_event_id(self.conn, event["id"])
            done += 1

        if self.stopped():
            raise Stopped()
        for row in self.actions.process_approvals():
            self.write_reports(row["incident_id"], row["outage_id"])
        return done

    def process_event(self, event):
        if event["event"] == "failed":
            self.handle_failure(event)
        if event["event"] in ("failed", "succeeded"):
            self.check_recovery(event)

    # --- A failure ---------------------------------------------------------------

    def handle_failure(self, event):
        t = event["time"]
        cleaned = clean(event["detail"])  # before anything else reads it
        self.trace.log("failure_seen", event_time=t, event_id=event["id"],
                       job_id=event["job_id"], job_type=event["job_type"],
                       error=cleaned.text, hidden_chars=cleaned.hidden_chars,
                       truncated=cleaned.truncated)
        self.say("failure", f"{t} job {event['job_id']} {event['job_type']}: {cleaned.text[:100]}")

        if cleaned.injection_phrases:
            self.trace.log("injection_attempt", event_time=t, source="phrase_check",
                           job_id=event["job_id"], quoted=cleaned.text,
                           phrases=cleaned.injection_phrases, why_ignored=WHY_IGNORED)
            self.say("injection", f"job {event['job_id']}: phrase check matched "
                     f"{', '.join(cleaned.injection_phrases)} (ignored)")

        result = grouping.assign(self.conn, event["id"])
        self.trace.log("grouped", event_time=t, event_id=event["id"],
                       incident_id=result.incident_id, outage_id=result.outage_id,
                       new_incident=result.new_incident, new_outage=result.new_outage,
                       failures_in_window=result.failures_in_window)
        if result.new_incident:
            where = f"in {result.outage_id}" if result.outage_id else "isolated"
            self.say("incident", f"{result.incident_id} opened ({where})")
        if result.new_outage:
            self.say("outage", f"{result.outage_id} opened: {result.incident_id} "
                     f"reached {grouping.OUTAGE_THRESHOLD} failures in its window")

        incident = self.incident(result.incident_id)
        if incident["analysis"] is None:
            # Once per incident. (Checking the stored analysis, not just
            # new_incident, also covers redoing an event after a crash.)
            self.ask_brain(incident, event)
            self.act_on_suggestion(result, event)
        elif result.new_outage:
            # The pause was denied while the incident was isolated. Now it
            # is an outage: run the same stored suggestion past the policy again.
            self.trace.log("suggestion_rerun", event_time=t, incident_id=result.incident_id,
                           outage_id=result.outage_id, reason="outage opened")
            self.act_on_suggestion(result, event)

        self.per_job_rules(event, result)
        self.write_reports(result.incident_id, result.outage_id, event)
        if result.new_incident or result.new_outage:
            self.say("report", f"reports/{result.incident_id}.md"
                     + (f", reports/{result.outage_id}.md" if result.outage_id else ""))

    def incident(self, incident_id):
        return self.conn.execute("SELECT * FROM incidents WHERE id = ?",
                                 (incident_id,)).fetchone()

    def ask_brain(self, incident, event):
        failures = grouping.incident_failures(self.conn, incident, event["id"])
        samples = []
        for row in failures:
            text = clean(row["detail"]).text
            if text not in samples:
                samples.append(text)
        case = brain.Case(
            incident_id=incident["id"],
            job_type=incident["job_type"],
            error_kind=incident["error_kind"],
            business_meaning=impact.business_meaning(incident["job_type"]),
            impact=impact.analyze(self.conn, [row["job_id"] for row in failures]),
            error_samples=samples,
        )
        self.say("brain", f"asking about {incident['id']}")
        result = brain.analyze(case, self.client, self.trace)

        if self.stopped():
            # The reply came back after STOP. It is never stored or acted on.
            self.trace.log("brain_reply_discarded", event_time=event["time"],
                           incident_id=incident["id"],
                           reason="STOP was set while waiting for the reply")
            self.say("stop", f"late reply for {incident['id']} discarded")
            raise Stopped()

        stored = {"analysis": result.analysis, "attempts": result.attempts,
                  "problems": result.problems}
        self.conn.execute("UPDATE incidents SET analysis = ? WHERE id = ?",
                          (json.dumps(stored), incident["id"]))

        analysis = result.analysis
        if analysis is None:
            self.say("brain", f"{incident['id']}: no valid reply after two tries: "
                     "report only, no action")
            return
        self.say("brain", f"{incident['id']}: {analysis['severity']}: {analysis['what_broke']} "
                 f"Suggests {analysis['proposed_action']}.")
        if analysis["looks_like_injection"]:
            self.trace.log("injection_attempt", event_time=event["time"], source="model",
                           incident_id=incident["id"], quoted=samples[:brain.MAX_SAMPLES],
                           model_reason=analysis["reason"], why_ignored=WHY_IGNORED)
            self.say("injection", f"{incident['id']}: the model flagged the error text "
                     "as an injection attempt (ignored)")

    def act_on_suggestion(self, result, event):
        """Turn the incident's stored suggestion into a request to the policy.

        The code picks the target from the incident; the model never does.
        """
        stored = json.loads(self.incident(result.incident_id)["analysis"])
        analysis = stored["analysis"]
        where = dict(outage_id=result.outage_id, incident_id=result.incident_id,
                     event_time=event["time"])
        if analysis is None:
            self.trace.log("no_action", reason="no valid analysis: report only", **where)
            return
        action = analysis["proposed_action"]
        if action == "request_pause":
            self.actions.perform("request_pause", f"queue:{event['queue']}", **where)
        elif action in PER_JOB_SUGGESTIONS:
            self.trace.log("suggestion_noted", action=action,
                           reason="per-job action: the automatic rules apply it to each job",
                           **where)
            self.say("info", f"{result.incident_id}: {action} is handled job by job")
        else:
            # no_action is allowed and traced; anything off the allowlist is
            # denied and recorded by the policy.
            self.actions.perform(action, f"incident:{result.incident_id}", **where)

    def per_job_rules(self, event, result):
        target = f"job:{event['job_id']}"
        where = dict(outage_id=result.outage_id, incident_id=result.incident_id,
                     event_time=event["time"])
        if event["job_type"] == "send_otp_email":
            if result.outage_id is None:
                # Isolated: retry straight away (the policy has the final say).
                # KNOWN LIMIT (accepted): the first 4 failures of what later
                # becomes an outage are isolated when they happen, so they are
                # retried at once. In a live run the retry lands during the
                # outage and fails again, and that job has used its one retry.
                self.actions.perform("retry_otp", target, **where)
            # In an outage, retries wait for recovery (see check_recovery).
        elif event["job_type"] == "charge_payment":
            ledger = self.actions.check_ledger(event["job_id"], event["time"])
            if ledger is None:
                return
            if ledger["charged"]:
                self.actions.perform("resolved_charged", target, **where)
            else:
                self.actions.perform("request_payment_retry", target, **where)

    # --- Recovery ------------------------------------------------------------------

    def check_recovery(self, event):
        outage_id = grouping.resolve_if_recovered(self.conn, event["queue"], event["id"],
                                                  self.trace)
        if outage_id is None:
            return
        self.trace.log("outage_resolved", event_time=event["time"], outage_id=outage_id,
                       queue=event["queue"])
        self.say("recovered", f"{outage_id} resolved: {grouping.RECOVERY_RUN} jobs in a row "
                 f"succeeded on {event['queue']}")

        # The OTP retries that waited for recovery. The policy filters out
        # anything not eligible (bad data, already retried, not failed).
        incidents = self.conn.execute(
            "SELECT * FROM incidents WHERE outage_id = ? ORDER BY id", (outage_id,)
        ).fetchall()
        for incident in incidents:
            if incident["job_type"] != "send_otp_email":
                continue
            for row in grouping.incident_failures(self.conn, incident, event["id"]):
                self.actions.perform("retry_otp", f"job:{row['job_id']}",
                                     outage_id=outage_id, incident_id=incident["id"],
                                     event_time=event["time"])
        for incident in incidents:
            self.write_reports(incident["id"], None, event)
        self.write_reports(None, outage_id, event)
        self.say("report", f"reports/{outage_id}.md updated")

    # --- Reports -------------------------------------------------------------------

    def write_reports(self, incident_id, outage_id, event=None):
        up_to = event["id"] if event else records.EVERYTHING
        t = event["time"] if event else None
        if incident_id:
            self.actions.write_report(
                incident_id,
                lambda: self.record.write_incident(gather_incident(self.conn, incident_id, up_to)),
                t)
        if outage_id:
            self.actions.write_report(
                outage_id,
                lambda: self.record.write_outage(gather_outage(self.conn, outage_id, up_to)),
                t, kind="outage")


# --- The kill switch -----------------------------------------------------------

def watch_for_stop(stop_file, on_stop, interval=STOP_CHECK_SECONDS):
    """Wait until the STOP file appears, then call on_stop. Runs in its own thread."""
    while not Path(stop_file).exists():
        time.sleep(interval)
    on_stop()


def refuse_if_stopped(stop_file, trace, monitor):
    """True (and logged) if STOP exists: the agent must not start."""
    if not Path(stop_file).exists():
        return False
    trace.log("start_refused", reason="the STOP file exists; only `reset` clears it")
    monitor.say("stop", "STOP is set: refusing to start. Run `python -m src.agent reset` first.")
    return True


def cmd_stop(stop_file, trace=None, monitor=None):
    trace = trace or Trace(folder=TRACES_DIR)
    monitor = monitor or Monitor()
    Path(stop_file).write_text(f"stopped at {now_text()}\n", encoding="utf-8")
    trace.log("stop_requested", stop_file=str(stop_file))
    monitor.say("stop", "STOP written. A running agent exits within "
                f"{STOP_CHECK_SECONDS} s; nothing resumes until `reset`.")
    return 0


def cmd_reset(stop_file, trace=None, monitor=None):
    trace = trace or Trace(folder=TRACES_DIR)
    monitor = monitor or Monitor()
    if not Path(stop_file).exists():
        trace.log("reset_not_needed", reason="no STOP file")
        monitor.say("info", "Not stopped: nothing to reset.")
        return 0
    Path(stop_file).unlink()
    trace.log("reset", reason="STOP cleared by an explicit reset command")
    monitor.say("info", "STOP cleared. The agent may be started again.")
    return 0


def cmd_run(args):
    trace = Trace(folder=TRACES_DIR)
    monitor = Monitor()
    if refuse_if_stopped(STOP_FILE, trace, monitor):
        return 1
    if args.mock:
        client, mode = brain.MockClient(), "mock brain"
    else:
        try:
            client = brain.GeminiClient(rpm=args.rpm, say=monitor.say)
        except RuntimeError as error:  # e.g. no API key in .env
            trace.log("start_refused", reason=str(error))
            monitor.say("info", str(error))
            return 2
        mode = f"Gemini {client.model}, at most {args.rpm} requests/minute ({client.gap:.1f} s gap)"

    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    trace.log("agent_started", mode=mode, pid=os.getpid(), trace_file=trace.path.name)
    monitor.say("info", f"agent started ({mode}), trace: traces/{trace.path.name}")

    def hard_stop():
        trace.log("agent_killed_by_stop", reason="STOP file appeared")
        monitor.say("stop", "STOP seen: exiting now")
        PID_FILE.unlink(missing_ok=True)
        os._exit(3)  # end the process at once, whatever the main thread is doing

    threading.Thread(target=watch_for_stop, args=(STOP_FILE, hard_stop), daemon=True).start()

    conn = connect()
    agent_store.create_tables(conn)
    agent = Agent(conn, trace, client, LocalMarkdownRecord(), monitor)
    try:
        while True:
            agent.run_once()
            if args.once:
                break
            time.sleep(args.interval)
    except Stopped:
        trace.log("agent_stopped", reason="STOP file")
        monitor.say("stop", "stopped")
    finally:
        conn.close()
        PID_FILE.unlink(missing_ok=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="QueueWatch agent")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="watch the shop and act through the policy")
    run.add_argument("--mock", action="store_true", help="use the mock brain (no network)")
    run.add_argument("--rpm", type=float, default=brain.ASSUMED_RPM,
                     help="Gemini requests per minute to stay under "
                          f"(default {brain.ASSUMED_RPM}; check AI Studio for your project)")
    run.add_argument("--once", action="store_true", help="process what's there, then exit")
    run.add_argument("--interval", type=float, default=2.0,
                     help="seconds between checks (default 2)")
    commands.add_parser("stop", help="kill switch: write STOP; the agent exits at once")
    commands.add_parser("reset", help="clear STOP so the agent may start again")
    args = parser.parse_args(argv)

    if args.command == "run":
        return cmd_run(args)
    if args.command == "stop":
        return cmd_stop(STOP_FILE)
    return cmd_reset(STOP_FILE)


if __name__ == "__main__":
    sys.exit(main())
