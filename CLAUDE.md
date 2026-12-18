# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## State of the repo

This is a take-home exercise ("The Letter Room"). The task is to build a system that processes children's letters to Santa through three faulty simulated services, then prove correctness with a flag. Read `take_home_pack/flag_pack/PACK.md` first; it is the spec. The design is in `DESIGN.html` and the key decisions in `DECISIONS.md`.

Built so far: the simulators in `letter_room/sims/`: three FastAPI apps (`stockroom.py`, `workshop.py`, `sleigh.py`, two effect endpoints each) sharing `utils.py`, which holds the call flow, logs and admin endpoints. Tests are in `tests/test_sims.py`. The Hatchet workflow, LLM reader and Elf's desk don't exist yet.

## Commands

```
python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"  # one-time setup
.venv/Scripts/python -m pytest                                        # all tests
.venv/Scripts/python -m pytest tests/test_sims.py -k lost_response   # one test

# run the simulators (clears --logs at start)
.venv/Scripts/python -m letter_room.sims --catalog take_home_pack/flag_pack/catalog.json \
    --schedule take_home_pack/flag_pack/fault_schedule.json --logs run_logs   # ports 8101-8103

python take_home_pack/flag_pack/digest.py --pack take_home_pack/flag_pack/ --logs run_logs/
```

Simulator contract (see the docstring in `letter_room/sims/utils.py`): Stockroom `POST /reserve|/release` on 8101, Workshop `POST /build|/cancel` on 8102, Sleigh `POST /book|/cancel` on 8103, each with body `{case_ref, sku, qty}` and an `Idempotency-Key` header (default `case_ref:op`). A repeated key returns the stored result with `"replayed": true` and logs nothing. Faults: `timeout` (no commit) and `lose_response_after_commit` (commit) hold the reply past the client's timeout, because FastAPI can't drop a connection silently, so the worker's call timeout must stay below `--timeout-hold` (6 s); `error` returns 500; `rate_limit` returns 429; `kill_worker_after_commit` replies `{"kill": true}`, and the client must exit the worker process. On-demand faults (`POST /faults`) log to `manual_faults.jsonl`, never `faults.jsonl`, so they can't change the flag's fault count.

`digest.py` uses only the standard library. On this Windows machine use `python`, not `python3`. Paste the printed flag (`LR-XXXX-XXXX-XXXX`) into `take_home_pack/flag_pack/check.html`, opened locally. The page compares a PBKDF2 hash of the flag and only says right or wrong.

## What the system must do (from PACK.md)

- Input: 12 letters in `flag_letters.jsonl` (`{case_ref, child, body}`). Some ask for a catalog toy (grant), some ask for impossible things such as "the actual moon" (refuse). Deciding which is the system's job. Match on the toy asked for, not on keywords: NP-S3Q8 mentions the moon but asks for a telescope.
- Catalog: 9 SKUs in `catalog.json`, stock 50 each. Seed the stockroom simulator from it, starting from empty state.
- A granted letter = stockroom `reserve` + workshop `build` + sleigh `book`, one unit each. Elf approvals are scripted as approve.
- Each letter must end as `booked` or `refused`.

## Fault injection rules

`fault_schedule.json` lists 8 faults as `{id, service, call, fault}`. `call` is the 1-based count of calls to that service across the whole run. Retries and compensations count. A fault fires on whatever call hits that number, regardless of letter. All faults are transient.

- `timeout`, `error`, `slow`, `rate_limit`: fail or delay the call. Retry.
- `lose_response_after_commit`: the effect commits but the caller sees a failure. A naive retry double-commits. Service calls must be idempotent (for example keyed by `case_ref` + operation) or the caller must reconcile.
- `kill_worker_after_commit`: the effect commits, then the worker handling the letter dies. Letter progress must be durable so another worker resumes without repeating or losing steps.

Every scheduled fault must actually fire and be logged: the fault count is part of the hashed flag.

## Log contract read by digest.py

One directory, JSONL files, one object per line:

| File | Writer | Line |
|---|---|---|
| `stockroom.jsonl` | stockroom sim, per committed effect | `{"op": "reserve"\|"release", "case_ref", "sku", "qty"}` |
| `workshop.jsonl` | workshop sim, per committed effect | `{"op": "build"\|"cancel", "case_ref", "sku", "qty"}` |
| `sleigh.jsonl` | sleigh sim, per committed effect | `{"op": "book"\|"cancel", "case_ref", "sku", "qty"}` |
| `outcomes.jsonl` | the system, at final outcome | `{"case_ref", "outcome": "booked"\|"refused"}` |
| `faults.jsonl` | simulators, when a fault fires | `{"id"}` |

Simulators log what they committed, not what workers believe happened. Compensations are allowed; `digest.py` counts only net effect per letter. The flag is a hash over sorted per-letter lines `ref|outcome|sku|net_reserve|net_build|net_book` plus `faults|N`. So it requires:

- booked letters: net 1/1/1 and exactly one SKU ever touched;
- refused letters: net 0/0/0 and ideally no effects at all;
- no effect lines without an outcome, and no outcome that changes;
- all 8 distinct fault ids in `faults.jsonl`.

Any `warning:` line from `digest.py` means the flag will be wrong. A correct run gives the same flag every time, whatever the letter order, retry count or which letter a fault lands on.

## Hand-in

The effect logs and the flag from the final run of the pack.
