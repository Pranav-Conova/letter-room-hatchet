# The Letter Room

A fault-tolerant letter-processing system for Santa's workshop, orchestrated with **Hatchet**, **Pydantic AI**, **FastAPI**, **Postgres**, and **React**.

- Design overview: [`DESIGN.html`](DESIGN.html)
- Key architectural decisions: [`DECISIONS.md`](DECISIONS.md)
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
- **Elf's Desk (React UI):** http://localhost:5173
- **Hatchet Dashboard (DAG view):** http://localhost:8888 (`admin@example.com` / `Admin123!!`)
- **API Docs (Swagger):** http://localhost:8000/docs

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
   - clears `run_logs/outcomes.jsonl`,
   - runs a scripted Elf that approves every open approval through the desk API (`POST /api/approvals/{case_ref}/decision`), as `PACK.md` requires; it needs `api` running (`--api` changes the URL, `--no-scripted-elf` turns it off when the worker uses `--auto-approve`),
   - triggers all 12 letters in `take_home_pack/flag_pack/flag_letters.jsonl` concurrently via Hatchet,
   - waits for all 12 runs to finish (Docker automatically restarts `worker` after `f4`/`f6` `kill_worker_after_commit` faults via `restart: unless-stopped`), and
   - runs `take_home_pack/flag_pack/digest.py` to print the `LR-XXXX-XXXX-XXXX` flag.

3. Open [`take_home_pack/flag_pack/check.html`](take_home_pack/flag_pack/check.html) locally in your browser and paste the printed flag to verify it.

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
| `groq` | Uses Groq (`groq:${GROQ_MODEL:-llama-3.3-70b-versatile}`) with `HatchetDurability` enabled so model calls are checkpointed as Hatchet child tasks. |

To run with Groq in Docker Compose:

```powershell
$env:LLM_MODE = "groq"
$env:GROQ_API_KEY = "your-groq-api-key"
docker compose up -d --build worker
```

---

## Useful Commands

```powershell
# Run unit & API tests
.venv\Scripts\python -m pytest -v

# Run the 36-letter reader evaluation (fake baseline, or groq with GROQ_API_KEY)
.venv\Scripts\python scripts\run_eval.py --mode fake
.venv\Scripts\python scripts\run_eval.py --mode groq --compare last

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

## Current Status & What's Left

- **Implemented:** Simulators (`letter_room/sims/`), JSON-backed fake & Groq reader (`letter_room/reader/`), Hatchet workflow & worker (`letter_room/worker/`), Postgres read model (`letter_room/db/`), FastAPI REST + SSE API (`letter_room/api/`), React Elf's desk (`web/`), 36-letter evaluation suite (`evals/`, `letter_room/evals/`, `scripts/run_eval.py`), and `docker-compose.yml`.
- **Remaining:** Automated subprocess worker-kill integration tests (`R3`), `elf_gate` restart/timeout tests (`R4`), and running the eval suite with `LLM_MODE=groq` + iterating on a prompt change (`R5`).
