# QueueWatch AI — Agentware 2026, Developer Workflow track

## Who I am
Solo builder, Python beginner. I must understand and explain every line.

## How to work with me
- Plan first, then code. Show the plan and wait for my OK.
- Small steps: one file or function at a time.
- After writing code, explain it in plain words.
- Python standard library where possible. Allowed extras: google-genai, python-dotenv, rich, pytest.
- Never put secrets in code or git. Keys live in .env only.

## Non-negotiable design rules
- The LLM only suggests actions. policy.py decides. No delete function exists.
- Impact numbers are counted in Python, never produced by Gemini.
- Payment jobs are never retried without a ledger check and human approval.
- STOP file is a latch: refuse to start while it exists; only `reset` clears it.
- Late Gemini replies after STOP are discarded.
- Action history is keyed by action + target.
- Every step is appended to traces/*.jsonl.

## Build order
Follow the blocks in the build plan. Don't start a block until the previous one works.
Current block: 5
[x] Add folders src/, tests/, traces/, reports/ and a .gitignore that lists .env
[x] Add .env.example with GEMINI_API_KEY= (no real key)
[x] Install packages and save them in requirements.txt
[x] Write a tiny script that sends "hello" to Gemini and prints the reply
[x] Read the Trap Pack and note what kinds of attacks it contains