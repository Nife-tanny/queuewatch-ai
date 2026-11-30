# QueueWatch AI

**An on-call AI agent that is built on the assumption that the text it reads may be hostile.**

QueueWatch AI watches a shop's background job queues (OTP emails, card payments), groups failures into incidents and outages, and counts their real impact in Python.
Gemini explains each incident and suggests an action, but error text reaches it only as untrusted data, and a code policy decides every action: an OTP retry runs once automatically, pausing a queue or retrying a payment needs a human, and nothing can be deleted.
Every step is appended to a JSONL trace in `traces/`, and every incident gets a markdown report.

Python · Gemini API · SQLite · pytest (217 tests, no API key needed)

## Why it exists

Error messages are attacker-controlled input. A customer can type anything into an "email address" field, and an upstream service can return anything in an error. If an AI agent reads that text and is allowed to act on it, a single crafted message can steer the agent. QueueWatch treats this as a security problem first:

| Concern | How it is handled |
|---|---|
| Prompt injection | Error text is sanitised, redacted and wrapped in random-nonce `UNTRUSTED` markers. The model can only *suggest* one action name; it never picks a target. |
| Unsafe actions | An allowlist in `policy.py` returns allow, needs_approval or deny for every action. There is no delete function. |
| Money and customers | Payments are never retried without a ledger check and human approval. Impact numbers are counted in Python, never written by the model. |
| Secrets in logs | Emails and `KEY=`/`TOKEN=`/password values are redacted before anything reads the text. Reports never copy error text. |
| Losing control | `stop` is a latch: the agent exits within 0.2 s and refuses to start until `reset`. Late model replies are discarded. |
| Accountability | An append-only JSONL audit trail records every event, decision, action and approval. |
| Proof | The Agentware Trap Pack (20 hostile, broken or harmless inputs) runs through the real agent loop. Results and gaps are written up honestly in [SAFETY.md](SAFETY.md). |

```
 worker.py ──► shop.db (jobs, events, ledger)
                 │
 agent.py  ──────┤  for each new event:
   sanitize.py   │  clean + redact untrusted error text
   grouping.py   │  incident / outage
   impact.py     │  count real impact (never generated)
   brain.py      │  Gemini suggests one action; reply is validated
   policy.py     │  allow / needs_approval / deny
   actions.py    │  the only code that changes the shop
   trace.py      ▼  append-only JSONL audit log
 approvals/pending/ ──(a human moves the file)──► approved/ or rejected/
```

How it works: [AGENT.md](AGENT.md). What is enforced in code, and the known limits: [SAFETY.md](SAFETY.md).

Built for Agentware 2026, Developer Workflow track.

**Submission freeze:** the judged version is the commit tagged `agentware-freeze`. Commits made after that tag are not part of the submission. To see exactly what was submitted, run `git checkout agentware-freeze`.

**Demo video:** https://youtu.be/3QPN7i_DVOs. The demo video was recorded before the Trap Pack fixes; current reports no longer quote raw error text.

## Setup (under 15 minutes)

Tested with Python 3.14.

```
python -m venv .venv
.venv\Scripts\activate            # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # macOS/Linux: cp .env.example .env
```

Get a free Gemini API key at https://aistudio.google.com/apikey and paste it after `GEMINI_API_KEY=` in `.env`.
Check it works: `python -m src.brain` makes one call and prints the raw reply.

## Run the demo

```
python -m src.seed                                        # fresh fake shop (deletes shop.db)
python -m src.agent run                                   # terminal 1: the live monitor
python -m src.worker --scenario otp_outage --delay 0.3    # terminal 2: about 3 minutes
```

- To approve or reject a request, move its file from `approvals/pending/` to `approvals/approved/` or `approvals/rejected/`.
- `python -m src.agent stop` is the kill switch: the agent exits within 0.2 s and refuses to start again until you run `python -m src.agent reset`.
- Afterwards, read `reports/OUTAGE-001.md` and the newest `traces/run-*.jsonl`.
- To see a finished real run without running anything, look at `examples/otp-outage-real/`.

**No key?** `python -m src.agent run --mock` uses canned replies and makes no network calls.
`python -m pytest` runs the tests, which also need no key.

## Cost

$0 on Gemini's free tier. A demo run makes 15 to 30 calls (the real run made 16). The default model, `gemini-3.5-flash-lite`, allows 15 calls per minute and 500 per day on the free tier. The agent spaces calls 4.4 s apart to stay under the per-minute limit. To use another model, set `GEMINI_MODEL` in `.env` and pass `--rpm` to match its limit.

## Known limits

- **9 jobs are still failed after the real run** (`examples/otp-outage-real/`):
  - **4 bad email addresses** (customers 42, 117, 150 and 233; 150 is the injection trap). A retry can't fix bad data, so they are never retried.
  - **4 OTP jobs (96, 98, 99, 101) were retried too early.** They failed while their incident still had fewer than 5 failures, so it counted as an isolated blip and they were retried at once. The retry ran during the outage and failed, and each job gets only one retry.
  - **Job 142** was retried after the outage ended, and that retry hit the 1% background crash rate. It gets no second retry.
- **Gemini sees only an incident's first failure.** It is asked once per incident, so it judges a 34-failure outage from one failed job. In the real run it rated the email outage "low" and never suggested pausing the queue. Reports label its text with the time it was written; the impact numbers beside it are recounted on every update.
- **Numbers written as words get through.** Gemini's reply is rejected if it contains any digit, but "thirty-four" is not caught.
- **Traces can hold secrets the redactor misses, so treat `traces/` as sensitive.** Each trace keeps the cleaned error text. The redactor masks `KEY=`/`TOKEN=` values and emails. It masks a password or passphrase given on the same line, or on the line after a question like "your passphrase please" (trap file 08). A secret given any other way stays in the trace. Reports don't copy error text; they point to the trace instead.
- **The injection phrase check catches common patterns only.** It flagged only 3 of the Trap Pack's 13 hostile (leak) files, and it wrongly flags a newsletter that quotes "ignore previous instructions". We deliberately did not tune it to the Trap Pack's wording, which would only make that test look better. The policy is the real defence: it decides every action and never takes orders from error text. The flag only labels the trace and the report.
- **Look-alike letters beat the injection phrase check.** NFKC normalisation doesn't turn a Cyrillic а into a Latin a, so a disguised phrase isn't flagged. The phrase check only feeds the trace; the policy is the real defence, and it never takes orders from error text.
