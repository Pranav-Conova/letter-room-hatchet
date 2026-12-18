# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## State of the repo

This is a take-home exercise ("The Letter Room"). Right now the repo holds only the input pack in `take_home_pack/flag_pack/` (also zipped as `take_home_pack.zip`). No system code exists yet. The task is to build a system that processes children's letters to Santa through three faulty simulated services, then prove correctness with a flag. Read `take_home_pack/flag_pack/PACK.md` first; it is the spec.

There is no build tool or test suite yet. Add the commands for them here once they exist. The design is in `DESIGN.html` and the key decisions in `DECISIONS.md`.

## Commands

```
python digest.py --pack take_home_pack/flag_pack/ --logs run_logs/
```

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
