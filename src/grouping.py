"""Incident and outage grouping: turn single failures into a few readable groups.

Incident: failures with the same job type and the same error kind inside a
  fixed 10-minute window. The window starts at the incident's first failure
  and is never extended. A matching failure after the window opens a new
  incident, which records the one it follows ("continues INC-001") if both
  belong to the same open outage.

Outage: groups a queue's incidents while something is really wrong.
  - It opens only when an incident reaches 5 failures in its window. Below
    that, the incident is isolated: no outage.
  - While a queue has an open outage, every new incident on that queue joins
    it straight away, even with one failure (another error kind, say).
  - It resolves after 20 successful jobs in a row on its queue. Zero failures
    alone doesn't count, because a paused or empty queue has zero failures
    too. A paused queue can't recover at all: its outage stays open until a
    human resumes the queue.
  - When it resolves, its incidents' windows end at the recovery time, so a
    later failure starts a fresh incident instead of joining the old one.

Which failures belong to an incident isn't stored; it is looked up from the
events table (see incident_failures). Every lookup only counts events up to
the one being processed, so running ahead of the agent can't change its
answers, and processing the same event twice gives the same result.

Nothing here commits. The caller commits once the whole event is done.
"""

import re
from dataclasses import dataclass
from datetime import timedelta

from src.agent_store import next_id
from src.sanitize import clean
from src.worker import parse_time, to_text

WINDOW = timedelta(minutes=10)
OUTAGE_THRESHOLD = 5   # failures in one window that make an outage
RECOVERY_RUN = 20      # successes in a row that end an outage

# The error kind is the word before the first colon: "SMTPConnectError: ..."
# Only letters, digits and _, at most 40 characters, so error text can't sneak
# anything else into the kind (it ends up in reports and prompts).
KIND_PATTERN = re.compile(r"([A-Za-z][A-Za-z0-9_]{0,39}):")


def error_kind(detail):
    """The kind of an error message, e.g. 'GatewayTimeout'. The text is cleaned
    first, like every error text, so hidden characters can't change the kind."""
    match = KIND_PATTERN.match(clean(detail).text)
    return match.group(1) if match else "UnknownError"


@dataclass
class Assignment:
    """Where one failure ended up."""
    incident_id: str
    outage_id: str | None     # None = isolated incident
    new_incident: bool        # this failure opened the incident
    new_outage: bool          # this failure opened the outage
    failures_in_window: int   # the incident's failures so far, this one included


# --- Looking things up ------------------------------------------------------

def open_outage(conn, queue):
    """The queue's open outage row, or None. There is never more than one."""
    return conn.execute(
        "SELECT * FROM outages WHERE queue = ? AND status = 'open'", (queue,)
    ).fetchone()


def incident_failures(conn, incident, up_to_event_id):
    """The failed events that belong to an incident, oldest first.

    Each row has the event's id, job_id and time. Only events up to
    up_to_event_id count. The job IDs are what impact.analyze() needs.
    """
    rows = conn.execute(
        """SELECT events.id, events.job_id, events.time, events.detail
           FROM events JOIN jobs ON jobs.id = events.job_id
           WHERE events.event = 'failed'
             AND jobs.job_type = ?
             AND events.time >= ? AND events.time < ?
             AND events.id <= ?
           ORDER BY events.id""",
        (incident["job_type"], incident["window_start"], incident["window_end"],
         up_to_event_id),
    ).fetchall()
    # The SQL picks the job type and window; the error kind is checked here,
    # with the same error_kind() that named the incident.
    return [row for row in rows if error_kind(row["detail"]) == incident["error_kind"]]


# --- Grouping one failure ---------------------------------------------------

def assign(conn, event_id):
    """Put one failed event into its incident (and outage). Returns an Assignment."""
    failure = conn.execute(
        """SELECT events.time, events.detail, jobs.job_type, jobs.queue
           FROM events JOIN jobs ON jobs.id = events.job_id
           WHERE events.id = ? AND events.event = 'failed'""",
        (event_id,),
    ).fetchone()
    if failure is None:
        raise ValueError(f"event {event_id} is not a failed event")

    kind = error_kind(failure["detail"])
    time = failure["time"]
    outage = open_outage(conn, failure["queue"])
    new_incident = False

    # An incident with the same key whose window this failure falls inside?
    incident = conn.execute(
        """SELECT * FROM incidents
           WHERE job_type = ? AND error_kind = ? AND window_start <= ? AND ? < window_end""",
        (failure["job_type"], kind, time, time),
    ).fetchone()

    if incident is None:
        new_incident = True
        incident_id = next_id(conn, "incidents")
        outage_id = outage["id"] if outage else None
        # Chain to the latest incident with the same key, but only if it is
        # in the same open outage. An old isolated blip doesn't chain.
        previous = conn.execute(
            """SELECT id, outage_id FROM incidents
               WHERE job_type = ? AND error_kind = ?
               ORDER BY window_start DESC LIMIT 1""",
            (failure["job_type"], kind),
        ).fetchone()
        follows = None
        if previous and outage_id and previous["outage_id"] == outage_id:
            follows = previous["id"]
        window_end = to_text(parse_time(time) + WINDOW)
        conn.execute(
            """INSERT INTO incidents (id, outage_id, job_type, error_kind,
                                      window_start, window_end, follows)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (incident_id, outage_id, failure["job_type"], kind, time, window_end, follows),
        )
        incident = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()

    count = len(incident_failures(conn, incident, event_id))
    new_outage = False

    if incident["outage_id"] is None and count >= OUTAGE_THRESHOLD:
        # Enough failures: this is an outage. Join the queue's open outage
        # if there is one (one outage per queue), otherwise open a new one.
        if outage is None:
            new_outage = True
            outage_id = next_id(conn, "outages")
            conn.execute(
                """INSERT INTO outages (id, queue, job_type, status, opened_at)
                   VALUES (?, ?, ?, 'open', ?)""",
                (outage_id, failure["queue"], failure["job_type"], incident["window_start"]),
            )
        else:
            outage_id = outage["id"]
        conn.execute("UPDATE incidents SET outage_id = ? WHERE id = ?",
                     (outage_id, incident["id"]))
    else:
        outage_id = incident["outage_id"]

    return Assignment(incident["id"], outage_id, new_incident, new_outage, count)


# --- Recovery ---------------------------------------------------------------

def resolve_if_recovered(conn, queue, up_to_event_id, trace=None):
    """Resolve the queue's open outage if it has recovered.

    Recovered means: the queue is not paused, and the last 20 finished jobs on
    it (up to up_to_event_id) all succeeded. Returns the resolved outage's ID,
    or None if nothing changed.

    trace: if given, every incident window that this closes early is logged.
    """
    outage = open_outage(conn, queue)
    if outage is None:
        return None

    # Live state, not history: a paused queue runs no jobs, so it can't show
    # recovery. Its outage waits until a human resumes the queue.
    status = conn.execute("SELECT status FROM queues WHERE name = ?", (queue,)).fetchone()
    if status["status"] == "paused":
        return None

    last_finished = conn.execute(
        """SELECT events.event, events.time
           FROM events JOIN jobs ON jobs.id = events.job_id
           WHERE jobs.queue = ? AND events.event IN ('succeeded', 'failed')
             AND events.id <= ?
           ORDER BY events.id DESC LIMIT ?""",
        (queue, up_to_event_id, RECOVERY_RUN),
    ).fetchall()
    if len(last_finished) < RECOVERY_RUN:
        return None
    if any(row["event"] != "succeeded" for row in last_finished):
        return None

    # Newest first, so row 0 is the 20th success: that's when it recovered.
    resolved_at = last_finished[0]["time"]
    conn.execute(
        "UPDATE outages SET status = 'resolved', resolved_at = ? WHERE id = ?",
        (resolved_at, outage["id"]),
    )
    # The outage is over, so its incidents are too: a window still open
    # ends now. (This only ever shortens a window, never extends it.)
    # Without this, a new failure inside an old window would join a resolved
    # outage, and the old incident's counts would keep growing.
    still_open = conn.execute(
        "SELECT id, window_end FROM incidents WHERE outage_id = ? AND window_end > ?",
        (outage["id"], resolved_at),
    ).fetchall()
    for incident in still_open:
        conn.execute("UPDATE incidents SET window_end = ? WHERE id = ?",
                     (resolved_at, incident["id"]))
        if trace is not None:
            trace.log("incident_window_closed_early", event_time=resolved_at,
                      incident_id=incident["id"], outage_id=outage["id"],
                      planned_window_end=incident["window_end"],
                      new_window_end=resolved_at,
                      reason="outage recovered before the 10-minute window ended")
    return outage["id"]
