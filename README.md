# The Letter Room

A fault-tolerant letter-processing system for Santa's workshop, orchestrated with **Hatchet**, **Pydantic AI**, **FastAPI**, **Postgres**, and **React**.

- Design overview: [`DESIGN.html`](DESIGN.html)
- Key architectural decisions: [`DECISIONS.md`](DECISIONS.md)
- How AI coding tools were used (and the session transcripts): [`AI_USAGE.md`](AI_USAGE.md), [`transcripts/`](transcripts/)
- Flag pack specification: [`take_home_pack/flag_pack/PACK.md`](take_home_pack/flag_pack/PACK.md)

---

## Architecture & Startup Order

```text
  web (React SPA :5173)
         │  REST + SSE (/api/*)
         ▼
  api (FastAPI :8000) ──────────▶ hatchet-lite (:7077 gRPC / :8888 UI)
         │                                  │           ▲
         │ reads                            │ dispatches │ Postgres
         ▼                                  ▼           ▼
  postgres (letterroom + hatchet DBs) ◀── worker ──▶ sims (:8101–8103)
```

When you run Docker Compose, services start in this dependency order automatically:

1. **`postgres`** (`5432`) — starts first and passes its `pg_isready` health check.
2. **`hatchet-lite`** (`8888` UI/REST, `7077` gRPC) — waits for `postgres`, runs migrations, and seeds the default tenant/admin user.
3. **`hatchet-init`** — runs `scripts/ensure_hatchet_token.py`, logs into `hatchet-lite`, and writes `.hatchet/hatchet.token` (shared by `worker`, `api`, and host scripts).
4. **`sims`** (`8101` Stockroom, `8102` Workshop, `8103` Sleigh) — clears `run_logs/` effect/fault logs and serves the three faulty simulated services.
5. **`worker`** — waits for `hatchet-init`, `postgres`, and `sims`; initializes the `letterroom` database schema; and runs the `letter-room` workflow (`read -> elf_gate -> reserve -> build -> book -> finish` + `compensate`).
6. **`api`** (`8000`) — waits for `hatchet-init`, `postgres`, and `sims`; serves REST + SSE endpoints for the Elf's desk.
7. **`web`** (`5173`) — waits for `api`; serves the React Elf's desk and proxies `/api/*` to `api:8000`.

---

## Quick Start (Docker Compose — Recommended)

### 1. Start the full stack

From the repository root:

```powershell
docker compose up -d --build
```

Verify everything is up (`hatchet-init` should show `Exited (0)` because it is a one-shot setup container):

```powershell
docker compose ps
```

Open:
- **Elf's Desk (React UI):** http://localhost:5173 (opens on the **Flow** view; **Inbox** and **Approvals** are in the top bar)
- **Hatchet Dashboard (DAG view):** http://localhost:8888 (`admin@example.com` / `Admin123!!`)
- **API Docs (Swagger):** http://localhost:8000/docs

### The Elf's desk

| Page | Route | What it is for |
|---|---|---|
| Flow | `/flow` | Live picture of every letter. Left: letters. Middle: the worker (read, Elf gate, outcome, undo) and the outcome store (booked / refused). Right: Stockroom, Workshop, Sleigh. Each letter is a coloured token that moves to the step it is on; a red pulse means a fault hit and it is retrying, amber means it waits for an Elf. Each simulator shows one dot per committed effect, so a booked letter appears exactly once in each (1/1/1); ↻ marks a replayed call. |
| Inbox | `/inbox` | Letters by state: needs you, in progress, done. |
| Letter | `/letters/:caseRef` | The agent's reasoning, each step and every tool call (slow, retrying, waiting, failed). Deep-linkable. |
| Approvals | `/approvals`, `/approvals/:caseRef` | Decisions the agent handed up. |

Flow updates through one SSE stream (`GET /api/flow/events`, snapshot at `GET /api/flow`).

> **Note:** On the Elf's desk, click **+ Send letter** to test a wish. Letters recorded in `letter_room/reader/fake_decisions.json` are granted/refused automatically; unrecorded letters (e.g., `"Surprise me!"`) pause at `elf_gate` and appear under **Needs you** / **Approvals**.

---

## Running the Flag Pack (`letter-room-pranav`)

One-time Python venv setup on the host (for running `run_flag_pack.py`, `digest.py`, and `pytest`):

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

Run the 12-letter flag pack cleanly from fresh simulator state:

1. **Reset `sims` first** so call counters, stock (`50` each), and `run_logs/*.jsonl` start empty (required because `fault_schedule.json` triggers by 1-based call count):

   ```powershell
   docker compose restart sims
   ```

2. **Submit the 12 letters and compute the flag:**

   ```powershell
   .venv\Scripts\python scripts\run_flag_pack.py --logs run_logs
   ```

   This script:
   - refuses to start unless all three simulators are fresh (call counter 0), because the fault schedule is keyed by call number (`--allow-dirty` skips this),
   - empties the desk database (letters, steps, tool calls, approvals; not Hatchet's own database) so the desk shows only this run (`--keep-db` skips this),
   - clears `run_logs/outcomes.jsonl`,
   - runs a scripted Elf that approves every open approval through the desk API (`POST /api/approvals/{case_ref}/decision`), as `PACK.md` requires; it needs `api` running (`--api` changes the URL, `--no-scripted-elf` turns it off when the worker uses `--auto-approve`),
   - triggers all 12 letters in `take_home_pack/flag_pack/flag_letters.jsonl` concurrently via Hatchet,
   - waits for all 12 runs to finish (Docker automatically restarts `worker` after `f4`/`f6` `kill_worker_after_commit` faults via `restart: unless-stopped`), and
   - runs `take_home_pack/flag_pack/digest.py` to print the `LR-XXXX-XXXX-XXXX` flag.

3. Open [`take_home_pack/flag_pack/check.html`](take_home_pack/flag_pack/check.html) locally in your browser and paste the printed flag to verify it.

The effect logs and flag from the final run are in [`handin/final_run/`](handin/final_run/) (flag `LR-18BB-AE38-D6EF`, 8/8 faults fired).

> Restarting the `sims` container empties `run_logs/`. Copy the logs first if you need them.

### Simulator latency

Every simulator call waits 0.5 s before it runs, like a real network service (`--latency`, `0` turns it off). Fault timings stay on the same side of the worker's 4 s call timeout: `slow` takes 2.5 s and succeeds; `timeout` and `lose_response_after_commit` hold 6.5 s and the worker times out.

---

## Running Services Manually (Local Dev Without App Containers)

If you want to run the Python services and Vite dev server directly on your machine (using Docker only for Postgres and Hatchet Lite), start them in this order:

1. **Start infrastructure (`postgres` + `hatchet-lite` + token init):**
   ```powershell
   docker compose up -d postgres hatchet-lite hatchet-init
   ```

2. **Terminal 1 — Simulators (start before the worker):**
   ```powershell
   .venv\Scripts\python -m letter_room.sims `
     --catalog take_home_pack/flag_pack/catalog.json `
     --schedule take_home_pack/flag_pack/fault_schedule.json `
     --logs run_logs
   ```

3. **Terminal 2 — Hatchet worker:**
   ```powershell
   $env:APP_DATABASE_URL = "postgresql://hatchet:hatchet@127.0.0.1:5432/letterroom?sslmode=disable"
   .venv\Scripts\python -m letter_room.worker --logs run_logs
   ```

4. **Terminal 3 — FastAPI desk API:**
   ```powershell
   $env:APP_DATABASE_URL = "postgresql://hatchet:hatchet@127.0.0.1:5432/letterroom?sslmode=disable"
   .venv\Scripts\python -m letter_room.api --port 8000
   ```

5. **Terminal 4 — React frontend (`npm install` once first):**
   ```powershell
   cd web
   npm install
   npm run dev
   ```
   Open http://localhost:5173 (Vite proxies `/api` to `http://127.0.0.1:8000`).

---

## LLM Modes (`fake` vs `groq`)

| `LLM_MODE` | Behavior |
|---|---|
| `fake` (default) | Uses [`letter_room/reader/fake_decisions.json`](letter_room/reader/fake_decisions.json) via Pydantic AI `FunctionModel`. No API key required; unrecorded letters route to `ask_elf`. The file holds hand-written answers for the 12 flag-pack letters and the 36 eval letters (marked `"source": "fixture..."`), not model output, so a `--mode fake` eval scores 36/36 by construction and only proves the pipeline runs. Score the real reader with `--mode groq`. |
| `groq` | Uses Groq (`groq:${GROQ_MODEL:-qwen/qwen3.8-27b}`) with `HatchetDurability` enabled so model calls are checkpointed as Hatchet child tasks. |

To run with Groq in Docker Compose:

```powershell
$env:LLM_MODE = "groq"
$env:GROQ_API_KEY = "your-groq-api-key"
docker compose up -d --build worker
```

---

## Useful Commands

```powershell
# Run unit & API tests (fast, no Docker needed)
.venv\Scripts\python -m pytest -v

# Run the integration tests: worker kill (R3) and Elf gate restart/timeout (R4)
# Needs `docker compose up`; about 2.5 minutes
.venv\Scripts\python -m pytest -m integration -s

# Run the 36-letter reader evaluation (fake baseline, or groq with GROQ_API_KEY)
.venv\Scripts\python scripts\run_eval.py --mode fake
.venv\Scripts\python scripts\run_eval.py --mode groq --compare last
# Worker in groq mode: READ_RPM=5 in .env caps model reads per minute (Hatchet rate limit on `read`), keeping a burst under Groq's 8,000 tokens/minute
# Letters are read one at a time by default; --concurrency 3 reads three at once (mind Groq's free-tier limits)
# Each letter's model answer goes to evals/responses.jsonl (emptied at the start of every run; --responses changes the path)

# Build-check the frontend
cd web; npm run build

# Watch worker logs
docker compose logs -f worker

# Simulate a worker crash mid-run (Docker restarts it automatically)
docker compose kill -s SIGKILL worker

# Stop just the worker cleanly (stays stopped)
docker compose stop worker

# Stop the entire Docker Compose stack
docker compose down
```

---

## Worker-kill test (R3)

[`tests/test_worker_kill.py`](tests/test_worker_kill.py) proves "never do a thing twice, never drop a wish" with real kills, not a description:

1. It starts its own simulator container (host ports 8201-8203, fresh logs, 0.4 s latency so calls are in flight) and a worker container in a private Hatchet namespace. The stack's own simulators and worker are not touched.
2. It submits 8 grantable letters.
3. It runs `docker kill` (SIGKILL, no cleanup) on the worker twice: after the first reserve commits, and after the first build commits. A new worker starts after each kill.
4. When every run has finished, it reads the simulators' effect logs and asserts: every letter booked, exactly one reserve, one build and one book per letter with the right SKU, no undo effects, one outcome per letter.

A typical run prints:

```
effects committed at kill 1: {'stockroom': 8, 'workshop': 0, 'sleigh': 0}
effects committed at kill 2: {'stockroom': 8, 'workshop': 2, 'sleigh': 0}
calls received per simulator: {'stockroom': 8, 'workshop': 10, 'sleigh': 8} (effects per simulator: 8)
```

Workshop got 10 calls for 8 effects: two builds committed just as the worker died, Hatchet ran those steps again on the new worker, and the simulator answered from its idempotency record (`replayed`) instead of building twice.

## Elf gate restart and timeout tests (R4)

[`tests/test_elf_gate_restart.py`](tests/test_elf_gate_restart.py) sends a letter the fake reader has no answer for, so `elf_gate` waits durably for the event `elf:decision:<case_ref>` or a timer. While it waits, the worker container is SIGKILLed and a new one started.

| Test | What happens | Asserted |
|---|---|---|
| Approval after a restart | The Elf's decision (the same event the desk's approve button pushes) arrives after the kill. | Run completes; `decision_source` is `elf`; exactly one reserve, build and book of the SKU the Elf chose; outcome `booked`. |
| Timeout after a restart | Nobody answers. The worker runs with a 60 s Elf timeout and is killed 15 s into the wait. | Run completes; `decision_source` is `timeout`; kind "please write to us again" reply; no simulator call at all; outcome `refused`; the deadline was not extended by the restart (measured 58 s in total for 60 s). |

Hatchet replays the durable wait after a restart, so the timer keeps counting from when the wait began. Changing the wait's duration in code between attempts makes Hatchet fail the task with `NonDeterminismError`.

Both integration test files share [`tests/integration_stack.py`](tests/integration_stack.py) (a private simulator container, worker containers and a private Hatchet namespace per test).

The integration tests are marked `integration` and skipped by plain `pytest`. Workers run in containers because the Hatchet SDK's worker does not start natively on Windows (it registers `SIGQUIT`). If your compose project is not called `tryagain`, set `KILLTEST_NETWORK`, `KILLTEST_WORKER_IMAGE` and `KILLTEST_SIMS_IMAGE`.

---

## Current Status & What's Left

- **Implemented:** Simulators (`letter_room/sims/`), JSON-backed fake & Groq reader (`letter_room/reader/`), Hatchet workflow & worker (`letter_room/worker/`), Postgres read model (`letter_room/db/`), FastAPI REST + SSE API (`letter_room/api/`), React Elf's desk (`web/`), 36-letter evaluation suite (`evals/`, `letter_room/evals/`, `scripts/run_eval.py`), and `docker-compose.yml`.
- **Done since:** Flow view on the desk, worker-kill integration test (`R3`, `tests/test_worker_kill.py`), 0.5 s default simulator latency, flag-pack run empties the desk DB, final run logs in `handin/final_run/`.
- **Also done:** `elf_gate` restart/timeout integration tests (`R4`, `tests/test_elf_gate_restart.py`).
- **Remaining:** running the eval suite with `LLM_MODE=groq` + one prompt change measured by it (`R5`).
