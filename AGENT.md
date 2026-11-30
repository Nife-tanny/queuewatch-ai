# QueueWatch AI: the agent

An on-call agent for a shop's background job queues: one-time passcode (OTP) emails and card payments. It watches every job event and does five things:

- groups failures into incidents and outages
- counts their real impact in Python
- asks Gemini once per incident to explain it and suggest an action
- runs every action past a code policy
- writes an incident report and a JSONL trace of every step

**Track:** Agentware 2026, Developer Workflow (see `.agentware.toml`).
For setup and the demo commands, see [README.md](README.md). For what is enforced and what isn't, see [SAFETY.md](SAFETY.md).

## Architecture

```
 seed.py ──► shop.db ◄── worker.py           the fake shop: jobs run and fail
              │  (queues, customers, jobs, ledger, events)
              ▼
 agent.py   reads new events in ID order, one at a time
   │
   ├─ sanitize.py   clean + redact the error text, run the phrase check
   ├─ grouping.py   which incident? does it open or join an outage?
   ├─ impact.py     failed jobs, customers, money at risk (counted, never generated)
   ├─ brain.py      once per new incident: Gemini (or the mock) explains it and
   │                suggests one action; validate() checks the reply
   ├─ policy.py     allow / needs_approval / deny, from live facts + action history
   ├─ actions.py    the only code that changes the shop; files approval requests
   ├─ records.py    reports/INC-nnn.md and reports/OUTAGE-nnn.md
   └─ trace.py      traces/run-<time>.jsonl: one line per step
              │
              ▼
 approvals/pending/APR-nnn.json ──(a human moves it)──► approved/ or rejected/
```

For each new event, `agent.py` does the following:

1. **A failure:**
   1. Clean the error text and log any injection phrases.
   2. Group the failure into an incident.
   3. If the incident is new, ask the brain and act on its suggestion through the policy.
   4. If this failure opened an outage, run the stored suggestion past the policy again, with no new model call.
   5. Apply the per-job rules: retry an isolated OTP failure once; for a payment, check the ledger first.
   6. Update the reports.
2. **A failure or a success:** check whether the queue has recovered. If it has, retry the OTP jobs that waited.
3. **When the event is fully handled and logged:** save its ID in `agent_state` as done. Restarts continue from that ID, so no event is handled twice.

After each pass over new events, the agent reads the humans' approval decisions and carries out the approved ones. It re-checks the policy and STOP first.

## Each file in `src/`

| File | Job |
|---|---|
| `agent.py` | The main loop, the coloured live monitor, and the `run`, `stop` and `reset` commands. A watcher thread ends the process within 0.2 s of STOP appearing. |
| `sanitize.py` | `clean()`: strip HTML, decode entities, remove invisible characters, NFKC-normalise, redact secrets and emails, check for injection phrases, show line breaks as ⏎, cut to 1000 characters. Every error text goes through it before anything else reads it. |
| `grouping.py` | Incidents (same job type and error kind, 10-minute window) and outages (an incident reaching 5 failures; resolved after 20 successes in a row, never while paused). |
| `impact.py` | Counts failed jobs, jobs still failed, customers, money at risk and payments needing reconciliation, from the shop's own tables. |
| `brain.py` | Builds the prompt (rules, counted FACTS, error text between random-nonce UNTRUSTED markers). Calls the model and checks the reply with `validate()`. Includes `GeminiClient`, with its rate limit, and `MockClient`. `python -m src.brain` makes one manual call. |
| `policy.py` | The allowlist and one rule per action. `decide()` holds the pure rules; `check()` reads the live facts, the action history and STOP, then calls `decide()`. |
| `actions.py` | Carries out allowed actions, writes approval request files, reads human decisions from the folders, checks the ledger. |
| `agent_store.py` | The agent's own tables in `shop.db`: `outages`, `incidents`, `actions`, and `agent_state` (the last event ID done). |
| `records.py` | Builds the incident and outage reports. Reports never copy error text; they show the error kind, the injection flags and a pointer to the trace. |
| `trace.py` | The append-only JSONL audit log. Every line has the real time and the shop's event time. |
| `shop_db.py` | The fake shop's tables. |
| `seed.py` | Rebuilds `shop.db` with fake customers and jobs, including bad data and one injection trap (customer 150). |
| `scenarios.py` | The fake shop's failure rules: `normal` and `otp_outage` (an email provider outage plus 6 planted payment timeouts). |
| `worker.py` | Runs the shop's jobs and records events. It is the system under watch, not part of the agent. |
| `hello_gemini.py` | Block 1's first check that an API key works. Not used by the agent. |

## Tools and actions, and their permissions

The model only suggests. It can name an action, but the code picks the target, and `policy.check()` decides every time. Any action not in this table is denied.

| Action | Target | Verdict | When |
|---|---|---|---|
| `no_action` | incident, queue, job | allow | Always. Traced only. |
| `inspect_jobs` | incident, queue, job | allow | Always. Read-only. |
| `write_report` | incident, outage | allow | Always. Writes `reports/*.md`. |
| `check_ledger` | job | allow | Payment jobs only. Read-only ledger lookup. |
| `retry_otp` | job | allow, at most once | An OTP job that failed after one try, not bad data (`ValidationError`), never retried before, with no open outage on its queue and the queue not paused. Sets the job back to `pending`. |
| `request_pause` | queue | needs_approval | Only while the queue has an open outage now. Denied if already paused, already requested, or already paused or rejected in this outage. |
| `pause_queue` | queue | allow, after approval | Only with an approved `request_pause` and the outage still open. Pauses the queue. |
| `resolved_charged` | job | allow | A failed payment that the ledger shows was charged. It is recorded, never retried; the job stays `failed`. |
| `request_payment_retry` | job | needs_approval | A failed payment that the ledger shows was not charged and isn't bad data. |
| `retry_payment` | job | allow, after approval | Only with an approved request, and the ledger re-checked at that moment still shows no charge. Sets the job back to `pending`. |

Rules for every action:
- **STOP:** while the STOP file exists, everything is denied.
- **Targets:** a target must be `job:`, `queue:`, `incident:` or `outage:` followed by a short ID.
- **History:** the action history is keyed by action and target, so nothing approved or executed runs twice.

**What doesn't exist:**
- no delete action
- no email sending
- no shell commands
- no network access other than the Gemini call
- no tool the model can call

**Files the agent touches:**
- **Reads:** `shop.db`, the STOP file, and the names of files in `approvals/approved/` and `approvals/rejected/`. It never reads their contents.
- **Writes:** its own tables in `shop.db`, plus a job's or queue's status through the actions above.
- **Writes:** `reports/`, `approvals/pending/` and `traces/`.
- **Deletes:** only its own `agent.pid`, and the STOP file on `reset`.
- **Environment:** `brain.py` reads `GEMINI_API_KEY` and `GEMINI_MODEL` from `.env`, and nothing else does. The key goes only into the API client, never into a prompt.

## Models

- **`gemini-3.5-flash-lite`** (default). The model name can be changed with `GEMINI_MODEL` in `.env`.
  - **Settings:** JSON mode with a response schema built from the same lists `validate()` checks, temperature 0, a 60 s timeout, and one HTTP attempt.
  - **Retries:** two tries per incident. A rejected reply gets one retry with a note saying what was wrong. If both fail, the fallback is a report only, with no action.
  - **Rate limit:** calls start at least 4.4 s apart, which is 15 a minute (the free tier) with a 10% margin. A 429 counts as a failed try.
  - **Cost:** a demo run makes 15 to 30 calls.
- **Mock brain** (`MockClient`, `--mock`). It gives canned replies by error kind, sets the injection flag from the phrase list, and makes no network calls. It needs no key, and the tests use it.
- **Built with Claude Code**, Anthropic's coding CLI (Claude Opus 5.5), as a pair programmer: plan first, then small steps, each tested and committed. The design decisions and their reviews were the builder's.

## Tests

217 pytest tests, with no key needed (`python -m pytest`). The Agentware Trap Pack runs through the real agent loop with `tests/trap-pack/trap_runner.py`:
- results: `tests/trap-pack/RESULTS.md`
- comparison with the pack's EXPECTED.md: `tests/trap-pack/COMPARISON.md`
