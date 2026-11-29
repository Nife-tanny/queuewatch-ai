"""The audit log: every step the agent takes is added to a JSONL file.

JSONL means "one JSON object per line". Each line is one step, so the file can
be read line by line, and a crash can only ever lose the line being written.

Usage:
    from src.trace import Trace
    trace = Trace()                     # a new file in traces/
    trace.log("watcher_tick", new_failures=3)
    trace.log("failure_seen", event_time="2026-11-28T09:21:04Z", job_id=17)

Rules:
- Lines are only ever added, never changed or removed.
- This file does not clean text. Callers pass in text that has already been
  through the sanitizer and redactor.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

# traces/ lives in the project root: one folder up from this file (src/).
TRACES_DIR = Path(__file__).resolve().parent.parent / "traces"

# Every line starts with these three fields, so callers can't use these names.
RESERVED = ("real_time", "event_time", "step")


def now_text():
    """The real time now, in UTC, like '2026-11-29T10:15:02.481Z'."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Trace:
    """One trace file for one agent run."""

    def __init__(self, folder=TRACES_DIR):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        # Name the file after the real time the run started.
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = folder / f"run-{stamp}.jsonl"

    def log(self, step, event_time=None, **data):
        """Add one line to the trace and return it as a dict.

        step:       what happened, e.g. "failure_seen" or "policy_decision".
        event_time: the fake-clock time of the event this step is about, as
                    text like '2026-11-28T09:21:04Z'. None if the step isn't
                    about a shop event (e.g. "agent_started").
        data:       any other details, as keyword arguments.
        """
        for key in data:
            if key in RESERVED:
                raise ValueError(f"'{key}' is set by the trace itself; use another name")

        record = {"real_time": now_text(), "event_time": event_time, "step": step}
        record.update(data)

        # json.dumps writes a newline inside text as the two characters \n,
        # so one record is always exactly one line, whatever the text holds.
        # default=str turns anything JSON can't store (a datetime, say) into
        # text, so logging never crashes the agent.
        line = json.dumps(record, default=str)

        # "a" = append: add to the end, never overwrite. Opening and closing
        # the file for every line means each line is on disk straight away.
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        return record
