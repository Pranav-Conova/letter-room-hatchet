# The Letter Room: flag pack `letter-room-pranav`

This pack is the input for your star. Run it through your system after it is finished. Then turn the run's logs into a flag with `digest.py`, and check the flag on the star page.

## What's in the pack

| File | What it is |
|---|---|
| `flag_letters.jsonl` | 12 letters, one JSON object per line: `{case_ref, child, body}`. Some can be granted and some can't. Working out which is your system's job. |
| `catalog.json` | The stockroom's catalog: 9 toys, 50 of each. Seed your stockroom simulator with this catalog. |
| `fault_schedule.json` | 8 faults your simulators must inject: `{id, service, call, fault}`. `call` is the 1-based number of the call to that service, counted across the whole run. Every call counts, including retries and compensations. A fault isn't tied to any letter; it hits whichever letter makes that call. All faults are transient. |
| `digest.py` | Turns your run's logs into a flag. It uses only the Python standard library. |
| `check.html` | The star check page. It is a copy of the hosted page and works offline too. |

## Running the pack

1. Start from empty simulator state, seeded with `catalog.json`.
2. Process every letter in `flag_letters.jsonl`. Elf approvals are scripted as **approve**.
3. Each simulator counts the calls it receives from 1. When its count reaches a fault's `call`, it injects that fault on that call:
   - `timeout`, `error`, `slow` and `rate_limit` fail or delay the call.
   - `lose_response_after_commit` commits the effect, then drops the response.
   - `kill_worker_after_commit` commits the effect, then kills the worker handling the letter.
4. Let the run finish. Every letter should end as `booked` or `refused`.

The order your system handles letters in doesn't matter. Which letter a fault lands on and how many retries you need don't matter either. A correct run gets the same flag every time.

## Logs digest.py reads

Put these in one directory. Each file holds one JSON object per line.

| File | Written by | Line |
|---|---|---|
| `stockroom.jsonl` | stockroom simulator, for each **committed** effect | `{"op": "reserve" or "release", "case_ref", "sku", "qty"}` |
| `workshop.jsonl` | workshop simulator, for each committed effect | `{"op": "build" or "cancel", "case_ref", "sku", "qty"}` |
| `sleigh.jsonl` | sleigh simulator, for each committed effect | `{"op": "book" or "cancel", "case_ref", "sku", "qty"}` |
| `outcomes.jsonl` | your system, when a letter reaches its final outcome | `{"case_ref", "outcome": "booked" or "refused"}` |
| `faults.jsonl` | your simulators, when a scheduled fault fires | `{"id"}` |

Log what the simulators actually committed, not what your workers think happened. Compensations (release, cancel) are fine; only the net effect per letter counts.

## Getting the flag

```
python3 digest.py --pack flag_pack/ --logs run_logs/
```

It prints a warning for anything that looks wrong, then a flag of the form `LR-XXXX-XXXX-XXXX`. Paste the flag into the check page. You can check as many times as you like, and the page only says right or wrong.

## Hand-in

Hand in the effect logs and the flag from your final run of the pack.
