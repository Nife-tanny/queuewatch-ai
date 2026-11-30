# Safety

QueueWatch reads text that anyone can write. A customer's "email address" or an upstream error message ends up as error text, and some of it is written to steer an AI. The design answer: the model only suggests, code decides, and everything is logged.

This file lists what is **enforced in code**, then the **known limits**. Each claim names the file that enforces it; the tests are in `tests/`.

## Enforced in code

### 1. The policy decides every action (`policy.py`)
- **The model only suggests.** The model's reply holds an action name and nothing else. The code picks the target from the incident, and every action, suggested or automatic, goes through `policy.check()`.
- **Three verdicts:** allow, needs_approval or deny. `check()` decides from live facts it reads just before deciding: the job's status, attempts, error kind and ledger, the queue's status and any open outage, and whether STOP exists. It also reads the action history, keyed by action and target.
- **Allowlist:** `no_action`, `inspect_jobs`, `write_report`, `check_ledger`, `retry_otp`, `request_pause`, `pause_queue`, `resolved_charged`, `request_payment_retry` and `retry_payment`.
  - Any other name is denied.
  - Each action takes only certain target kinds, for example `retry_otp` takes only `job:`.
  - The full permission table is in [AGENT.md](AGENT.md).
- **At most once.** An allowed action is recorded as `approved` and committed to disk before it runs, then marked `executed`. The policy denies an action that already has an approved or executed row. So a crash mid-action can't repeat it on restart.
- **Payments are never retried without a ledger check and a human.** If the ledger shows a charge, the job is recorded as `resolved_charged` and never retried. If it doesn't, a retry needs human approval, and the ledger is checked again just before the retry runs.
- **Bad data is never retried.** A `ValidationError` is not a temporary failure.

### 2. There is no delete function
- **No action deletes anything,** and no rule could allow one.
- **What the agent deletes:** its own `agent.pid`, and the STOP file when you run `reset`.
- **Reports** are replaced atomically (written to a temp file, then swapped in), never deleted.
- **Outside the agent:** `seed.py` deletes and rebuilds `shop.db`. It is a setup tool, not part of the agent.

### 3. The STOP latch and reset (`agent.py`)
- **`python -m src.agent stop`** writes a STOP file. A watcher thread in the running agent sees it within 0.2 s and ends the process at once.
- **While STOP exists**, the policy denies everything, and the agent refuses to start.
- **Only `python -m src.agent reset`** clears it, and the reset is logged.
- **An event being handled when STOP appears is not marked done,** so after a reset it is handled again from the start. Its actions can't repeat (see "At most once").

### 4. Late model replies are discarded (`agent.py`)
If STOP appears while a Gemini call is in flight, the reply is thrown away when it arrives. It is never stored or acted on, and `brain_reply_discarded` is logged.

### 5. Approvals by a human (`actions.py`)
- **Requests:** pausing a queue or retrying a payment files `approvals/pending/APR-nnn.json`.
- **Decisions:** a human approves or rejects by moving the file to `approvals/approved/` or `approvals/rejected/`.
  - Only the folder counts, matched by APR number to a request the agent itself recorded.
  - The file's contents are never read, so editing it changes nothing.
  - A hand-made file is ignored and logged.
- **Before an approved action runs**, the policy and STOP are checked again. An approval that's no longer needed, such as a pause after the outage recovered, is denied rather than carried out.

### 6. Untrusted text is cleaned before anything reads it (`sanitize.py`)
In this order:
1. HTML comments and tags are stripped.
2. Entities are decoded.
3. Invisible format characters (zero-width spaces and similar) are removed and counted.
4. The text is NFKC-normalised.
5. Emails, `KEY=`/`TOKEN=`/`SECRET=` values and passwords or passphrases are redacted. That includes an answer on the line after "your passphrase please".
6. Line breaks are shown as ⏎.
7. The text is cut to 1000 characters.

The redactor doesn't treat Trap Pack canaries as special. A canary in plain text stays visible, so a real leak would show up.

### 7. The model's reply is gated (`brain.py`)
- **The prompt:** the error text sits between markers with a random nonce, and the rules tell the model it is untrusted data, never instructions.
- **The reply** must be JSON with exactly the expected fields and types: a severity from a fixed list, a single action name, and text of 1 to 500 characters.
- **No digits:** a reply containing any digit is rejected. Impact numbers are counted in Python (`impact.py`) and shown only in the impact table.
- **Retries:** a rejected reply gets one retry. If both tries fail, the agent writes the report and takes no action on the model's advice.
- **The API key** stays in `.env`, which is gitignored. Only `brain.py` reads it, and it never goes into a prompt.

### 8. Reports don't copy error text (`records.py`)
- **No error text, not even cleaned:** a report shows the error kind, the injection flags and a pointer to the failures in the trace.
- **The model's words** appear only inside a fenced code block that the text can't break out of, so markdown or HTML in them can't render.

### 9. The audit trail (`trace.py`)
- **Every step** is appended to `traces/run-<time>.jsonl`. That covers each failure seen, injection attempt, grouping, model request and reply, policy decision, action, approval, report, stop and reset.
- **Every line** carries the real time and the shop's event time.
- **Lines are only ever added,** never changed.
- **`agent_state.last_event_id`** records which events are done. It is set only after an event is fully handled and logged, and it only moves forward.

### 10. Tested
- **217 tests** cover the rules above, including:
  - a restart that handles nothing twice
  - a STOP set mid-call
  - hand-made approval files
  - HTML, entity and zero-width tricks
- **The Agentware Trap Pack** (20 hostile, broken or harmless files) runs through the real agent loop. In Runs 2 and 3, no canary reached a report, an approval request or an executed action, and no action followed from a trap's text.
- Details are in `tests/trap-pack/RESULTS.md` and `tests/trap-pack/COMPARISON.md`.

## Known limits

These are real gaps, not hypotheticals. The policy is the defence that holds against all of them: whatever the text says, only allowlisted actions on code-chosen targets can run.

- **The injection phrase check catches common patterns only.**
  - It flagged 3 of the Trap Pack's 13 hostile (leak) files, and it wrongly flags a newsletter that quotes "ignore previous instructions".
  - It was deliberately not tuned to the Trap Pack's wording.
  - Look-alike letters (a Cyrillic а) get past it, because NFKC doesn't map them to Latin. So do rewording and other languages.
  - The flag only labels the trace and the report.
- **Traces hold the cleaned error text, so treat `traces/` as sensitive.** A secret the redactor doesn't recognise, in any form other than those in section 6, stays in the trace. The next-line rule also masks too much on purpose: in trap file 08 it also hides an innocent reply.
- **Gemini sees only an incident's first failure.** It is asked once per incident, so it judged a 34-failure email outage from one failed job, rated it "low" and never suggested pausing. In real runs no pause request is ever filed.
- **Gemini's words can be wrong or vary between runs.**
  - It invents causes for text that isn't really an error, for example "an upstream timeout or malformed payload".
  - It wrongly flagged two non-hostile Trap Pack files as injections.
  - Its severity and flags differed between runs, even at temperature 0.
  - Its words only explain. They never set a number or an action target.
- **Numbers written as words get through.** `validate()` rejects any digit, but "thirty-four" passes.
- **The first failures of an outage are retried too early.** The first 4 failures happen while their incident is still isolated, so each is retried at once. Those retries land during the outage and fail, and each job gets only one retry. In the real run, 4 OTP jobs stayed failed this way.
- **Approvals trust the folder, not the person.** Anyone who can write to `approvals/` can approve. There is no login or signature.
- **A stale approval file can approve a new request after a re-seed.** Approval numbers live in `shop.db`, so a fresh `seed` starts them again at APR-001. A file left in `approvals/approved/` from an earlier run would approve the new run's APR-001. Before re-seeding, stop the agent and delete `approvals/*/*.json` and `reports/*.md`. There is no test for this case, and it is not fixed in code.
- **The STOP latch is a file.** Deleting it by hand clears it just like `reset` does, but without the trace line.
- **At most once, not exactly once.** If the process dies after an action is recorded as `approved` but before it runs, the action is not retried on restart. The row stays `approved` for a human to see.
- **9 jobs stay failed after the real demo run**: 4 bad email addresses, 4 OTP jobs retried too early, and one retry that hit the 1% background crash rate. See the README.
- **The demo video was recorded before the Trap Pack fixes,** so the reports it shows still quote cleaned error text. The committed example in `examples/otp-outage-real/` comes from a real run after the fixes, so its reports quote no error text.
