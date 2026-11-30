"""Incident records: markdown reports in reports/, written through an adapter.

gather_incident() and gather_outage() collect everything a report needs into
plain data. An adapter turns that into a record somewhere. Today the only
adapter is LocalMarkdownRecord (files in reports/); a GitHub issue adapter can
take the same data later.

- reports/INC-001.md     one per incident
- reports/OUTAGE-001.md  one per outage, rewritten in place as numbers change

Safety:
- Error text is never copied into a report, not even cleaned. It can hold
  secrets the redactor misses (a passphrase on the line after the word
  "passphrase", say), and reports are meant to be shared. A report shows the
  error kind, the injection flags and a pointer to the trace, whose
  failure_seen lines hold the cleaned text.
- The model's words are untrusted too. They only ever appear inside a fenced
  code block, where markdown and HTML are shown as plain text, never
  rendered. The fence is always longer than any run of backticks in the text,
  so the text can't close the block early and escape.
"""

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from src import grouping, impact as impact_module
from src.brain import money
from src.sanitize import clean

REPORTS_DIR = Path(__file__).resolve().parent.parent / "reports"
MAX_EVENT_IDS = 20  # list at most this many event IDs in the trace pointer
EVERYTHING = sys.maxsize  # "no limit" for up_to_event_id


# --- Safe markdown pieces ----------------------------------------------------

def fence(text, info="text"):
    """Wrap text in a fenced code block that the text can't break out of."""
    runs = re.findall(r"`+", text)
    longest = max((len(run) for run in runs), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{info}\n{text}\n{ticks}"


def cell(text):
    """Make text safe inside a markdown table cell: one line, no stray |."""
    return str(text).replace("\n", " ").replace("|", "\\|")


def shop_time(text):
    """'2026-11-28T09:20:00Z' -> '2026-11-28 09:20:00'."""
    return text.replace("T", " ").rstrip("Z") if text else "-"


def impact_table(impact):
    return "\n".join([
        "| Measure | Value |",
        "|---|---|",
        f"| Failed jobs | {impact.failed_jobs} |",
        f"| Still failed | {impact.still_failed} |",
        f"| Customers affected | {impact.customers} |",
        f"| Money at risk | {money(impact.money_at_risk_cents)} |",
        f"| Payments that need reconciliation (charged despite failing) | "
        f"{impact.needs_reconciliation} ({money(impact.needs_reconciliation_cents)}) |",
    ])


def actions_table(actions):
    if not actions:
        return "No actions yet."
    lines = ["| Action | Target | Status | Approval | Reason |", "|---|---|---|---|---|"]
    for row in actions:
        lines.append(f"| {cell(row['action'])} | {cell(row['target'])} | {cell(row['status'])} "
                     f"| {cell(row['approval_id'] or '-')} | {cell(row['reason'] or '-')} |")
    return "\n".join(lines)


# --- Gathering the data -------------------------------------------------------

@dataclass
class IncidentReport:
    incident: dict
    outage: dict | None
    impact: impact_module.Impact
    meaning: str
    analysis: dict | None             # the model's validated reply, or None
    brain_problems: list              # why replies were rejected, if any
    brain_asked: bool                 # False until the brain has been asked
    event_ids: list                   # the failures' event IDs, to find them in the trace
    phrase_flags: list                # what the code's phrase check found
    actions: list = field(default_factory=list)
    trace_file: str | None = None     # the trace of the run that wrote the report


@dataclass
class OutageReport:
    outage: dict
    incidents: list                   # dicts, each with a "failures" count
    impact: impact_module.Impact      # combined over all its incidents
    meaning: str
    actions: list = field(default_factory=list)


def gather_incident(conn, incident_id, up_to_event_id=EVERYTHING, trace_file=None):
    """trace_file: the name of the trace this run writes, for the report's pointer."""
    incident = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    failures = grouping.incident_failures(conn, incident, up_to_event_id)

    flags = []
    for row in failures:
        # The text is cleaned only to run the phrase check; it is not kept.
        flags += [p for p in clean(row["detail"]).injection_phrases if p not in flags]

    stored = json.loads(incident["analysis"]) if incident["analysis"] else None
    outage = None
    if incident["outage_id"]:
        outage = dict(conn.execute("SELECT * FROM outages WHERE id = ?",
                                   (incident["outage_id"],)).fetchone())
    actions = conn.execute(
        "SELECT * FROM actions WHERE incident_id = ? ORDER BY id", (incident_id,)
    ).fetchall()

    return IncidentReport(
        incident=dict(incident),
        outage=outage,
        impact=impact_module.analyze(conn, [row["job_id"] for row in failures]),
        meaning=impact_module.business_meaning(incident["job_type"]),
        analysis=stored["analysis"] if stored else None,
        brain_problems=stored["problems"] if stored else [],
        brain_asked=stored is not None,
        event_ids=[row["id"] for row in failures],
        phrase_flags=flags,
        actions=[dict(row) for row in actions],
        trace_file=trace_file,
    )


def gather_outage(conn, outage_id, up_to_event_id=EVERYTHING):
    outage = conn.execute("SELECT * FROM outages WHERE id = ?", (outage_id,)).fetchone()
    incidents, job_ids = [], []
    for row in conn.execute("SELECT * FROM incidents WHERE outage_id = ? ORDER BY id",
                            (outage_id,)):
        failures = grouping.incident_failures(conn, row, up_to_event_id)
        job_ids += [f["job_id"] for f in failures]
        incidents.append(dict(row, failures=len(failures)))
    actions = conn.execute(
        "SELECT * FROM actions WHERE outage_id = ? ORDER BY id", (outage_id,)
    ).fetchall()
    return OutageReport(
        outage=dict(outage),
        incidents=incidents,
        impact=impact_module.analyze(conn, job_ids),
        meaning=impact_module.business_meaning(outage["job_type"]),
        actions=[dict(row) for row in actions],
    )


# --- Rendering ---------------------------------------------------------------

def render_incident(report):
    inc = report.incident
    if report.outage:
        outage = f"{report.outage['id']} ({report.outage['status']})"
    else:
        outage = "none: isolated incident (fewer than 5 failures in its window)"

    if report.analysis:
        a = report.analysis
        analysis = (
            "The model's own words, shown as plain text. It only suggests; "
            "policy.py decides.\n\n"
            + fence(
                f"What broke: {a['what_broke']}\n"
                f"Likely cause: {a['likely_cause']}\n"
                f"Severity: {a['severity']}\n"
                f"Suggested action: {a['proposed_action']}\n"
                f"Reason: {a['reason']}\n"
                f"Looks like injection: {'yes' if a['looks_like_injection'] else 'no'}"
            )
        )
    elif report.brain_asked:
        problems = "; ".join(report.brain_problems) or "unknown"
        analysis = (f"No valid analysis after two tries ({cell(problems)}). "
                    "Fallback: this report only, no action taken on the model's advice.")
    else:
        analysis = "Not analysed yet."

    phrases = ", ".join(f'"{p}"' for p in report.phrase_flags) or "nothing matched"
    model_flag = ("yes" if report.analysis["looks_like_injection"] else "no") \
        if report.analysis else "not available"
    ids = report.event_ids
    listed = ", ".join(str(i) for i in ids[:MAX_EVENT_IDS]) or "none yet"
    if len(ids) > MAX_EVENT_IDS:
        listed += f" and {len(ids) - MAX_EVENT_IDS} more"
    if report.trace_file:
        trace = f"`{report.trace_file}` in the traces folder"
    else:
        trace = "the traces folder"

    return f"""\
# {inc['id']}: {inc['error_kind']} on {inc['job_type']}

| | |
|---|---|
| Outage | {outage} |
| Continues | {inc['follows'] or '-'} |
| Window (shop time) | {shop_time(inc['window_start'])} to {shop_time(inc['window_end'])} |

## Impact

Counted by QueueWatch from the shop's own data. The AI never produces these numbers.

{impact_table(report.impact)}

**Business meaning:** {report.meaning}

## AI analysis

Analysis written at the incident's first failure ({shop_time(inc['window_start'])}).
The numbers above are recounted on every update; the AI's words are not.

{analysis}

## Injection check

- Phrase check (code): {phrases}
- Model's flag: {model_flag}

Instructions inside error text are never followed: only policy.py decides actions.

## Error text

Not copied into reports: error text can hold secrets the redactor misses.
The cleaned text of each failure is in the trace, on its `failure_seen` line.

- Trace: {trace} (failures handled before a restart are in an earlier run's trace)
- Event IDs: {listed}

## Actions

{actions_table(report.actions)}
"""


def render_outage(report):
    out = report.outage
    lines = ["| Incident | Error kind | Window (shop time) | Continues | Failures | Report |",
             "|---|---|---|---|---|---|"]
    for inc in report.incidents:
        lines.append(
            f"| {inc['id']} | {inc['error_kind']} | {shop_time(inc['window_start'])} to "
            f"{shop_time(inc['window_end'])} | {inc['follows'] or '-'} | {inc['failures']} "
            f"| [{inc['id']}.md]({inc['id']}.md) |"
        )
    return f"""\
# {out['id']}: {out['queue']}

| | |
|---|---|
| Status | {out['status']} |
| Opened (shop time) | {shop_time(out['opened_at'])} |
| Resolved (shop time) | {shop_time(out['resolved_at'])} |

## Combined impact

All incidents in this outage together, counted by QueueWatch.

{impact_table(report.impact)}

**Business meaning:** {report.meaning}

## Incidents

{chr(10).join(lines)}

## Actions in this outage

{actions_table(report.actions)}
"""


# --- The adapter --------------------------------------------------------------

def write_atomically(path, text):
    """Write to a temp file, then swap it in: a reader never sees half a report."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


class LocalMarkdownRecord:
    """The local incident-record adapter: markdown files in reports/."""

    def __init__(self, folder=REPORTS_DIR):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)

    def write_incident(self, report):
        path = self.folder / f"{report.incident['id']}.md"
        write_atomically(path, render_incident(report))
        return path

    def write_outage(self, report):
        path = self.folder / f"{report.outage['id']}.md"
        write_atomically(path, render_outage(report))
        return path
