# How I used AI coding tools

I built The Letter Room with two coding agents, working in the same repository:

- **Claude Code** (Claude Opus): design, simulators, tests, the reliability fixes, the Flow view, and most of the last two days.
- **Antigravity CLI** (Gemini), in the middle of the project (18 Dec, about 19:45 to 01:30 IST): the first Hatchet worker, the API and database, the Elf's desk, the eval runner and the Docker setup.

The transcripts are in [`transcripts/`](transcripts/):

| File | Tool | What it covers |
|---|---|---|
| [`2026-12-18-45268cd8.md`](transcripts/2026-12-18-45268cd8.md) | Claude Code | The whole build: design, simulators, flag runs, tests, desk Flow view, evals |
| [`2026-12-18-antigravity-f2575edd.md`](transcripts/2026-12-18-antigravity-f2575edd.md) | Antigravity CLI | Worker, Docker Compose, API, Postgres store, desk, evals, Gemini to Groq |

They were exported with [`scripts/export_transcripts.py`](scripts/export_transcripts.py). It shortens tool output, leaves out the models' internal reasoning, and redacts e-mail addresses, API keys, tokens and my local user name. Two short Claude Code sessions are left out: one only said "hi", and one wrote the demo video script. Antigravity IDE conversations are stored encrypted, so only the CLI session could be exported.

## What I delegated

I made the choices; the agents wrote most of the code. The choices I made myself (all visible in the transcripts):

- keep the design simple, with a flat task chain and no child workflows for the tools;
- FastAPI for the simulators, for readable code, even though it cannot drop a connection silently (a long "hold" stands in);
- Pydantic AI with `HatchetDurability` for model calls, a JSON-backed fake model as the default, and Groq instead of Gemini after Gemini kept returning 503;
- SSE rather than WebSockets on the desk, no connection pooling, transactions only where reads must be consistent;
- the Flow view layout (letters, worker and outcome store, simulators as three columns);
- hand-written fixture answers for the 36 eval letters, clearly marked as fixtures;
- SKU cleaning over a stricter output schema, for now.

Delegated to Claude Code:
- `DESIGN.html` and `DECISIONS.md`;
- the simulators (`letter_room/sims/`) and their tests;
- the flag-pack guards (fresh simulators, scripted Elf, emptying the desk DB) and the model-failure fallback in the reader;
- the worker-kill (R3) and Elf restart/timeout (R4) integration tests;
- the Flow view, 500 ms simulator latency, SKU cleaning, the `READ_RPM` rate limit and the eval answer log.

Delegated to Antigravity:
- the Hatchet workflow and worker (`letter_room/worker/`), the reader agent and fake model;
- Docker Compose with Hatchet Lite;
- the FastAPI desk API, Postgres read model and the React desk (inbox, letter page, approvals);
- the first eval runner and the 36 eval letters, and the README.

## What I checked, and how

- **Asked for explanations before accepting code.** Most of my messages are questions: what `_next_fault` does, why Pydantic AI over the raw Gemini API, how the Hatchet decorators form the flow, whether the log lock serialises the simulators, how the DB connection is handled, whether a transaction is needed. I changed things when an answer did not convince me (the fake model became a plain JSON lookup; a transaction was added; pooling was not).
- **Tests.** 52 unit tests (`pytest`) and 3 integration tests (`pytest -m integration`) that run against the real Hatchet engine. The integration tests kill the worker container with SIGKILL mid-run and read the simulators' own effect logs, not what the worker believes happened.
- **The flag.** `digest.py` must print no warnings, and the flag must match the check page's hash. Final run: `LR-18BB-AE38-D6EF`, 8/8 faults fired, logs in [`handin/final_run/`](handin/final_run/).
- **Live runs.** Letters sent through the desk, faults injected on demand, screenshots of the Flow view, and the worker killed by hand while letters were in flight.
- **Measurements instead of guesses.** When a timeout looked too long, I measured it (a 60 s Elf timeout with a kill 15 s in finished at 58 s), which showed the agent's first explanation was wrong.
- **Before every push:** a scan of the diff for keys and tokens; `.env` is git-ignored.

## Mistakes the agents made that I caught or that the checks caught

- Claude restarted the simulator container as a side effect of rebuilding other services, which emptied the flag run's effect logs. The run was repeated, and rebuilds now use `--no-deps`.
- Claude decided that a worker restart resets Hatchet's durable sleep and "fixed" it. Hatchet then failed the task with `NonDeterminismError`. A cleaner measurement showed Hatchet already resumes the sleep, so the change was reverted, and the test now checks it.
- A stale `run_logs/` folder once produced a wrong flag (`LR-227A-B228-6E70`). The flag script now refuses to run on simulators that already took calls.
- In Groq mode, qwen returned the SKU `'/>BIKE-RED</'`. The guard sent the letter to the Elf, the scripted Elf refused it and the flag was wrong with no warning. Fixed with `clean_sku()` (DECISIONS.md, decision 2).
- Groq retired the model the code used (`llama-3.3-70b-versatile`); the default is now `qwen/qwen3.8-27b`.

## What I do not fully trust

- **The live reader's accuracy.** The 36/36 fake eval only proves the pipeline runs; the fixture answers are written from the labels. Groq (qwen) has not yet been scored on all 36 letters, and its answers vary between runs. The official flag uses fake mode for that reason.
- **Groq free-tier limits.** About 100 requests per reset period and 8,000 tokens per minute. `READ_RPM` keeps a burst under the token limit, but a long eval can still run out of requests.
- **Timing inside the integration tests.** They kill the worker at points chosen by watching the logs, and they allow slack for Hatchet to notice a dead worker. They have passed on this machine every time, but the slack values are measured here, not guaranteed.
- **The approve-before-wait race.** If an Elf approves before `elf_gate` has started waiting, the event could be missed. The scripted Elf works around it by skipping approvals younger than 2 s; the workflow itself does not prevent it.
- **The desk UI.** It is checked by hand and with screenshots only; there are no automated UI tests.
- **Parts written by Antigravity that I reviewed by asking questions rather than line by line,** mainly the React pages and the API's SSE streams.
- **`DESIGN.html`** still describes Gemini as the live model in places.
