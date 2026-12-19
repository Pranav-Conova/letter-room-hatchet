"""Submit the 12 flag-pack letters to Hatchet, wait for completion, and run digest.py.

Start the simulators (fresh) and the worker first, then run this script:
    docker compose restart sims                       # fresh counters, stock and logs
    .venv/Scripts/python scripts/run_flag_pack.py --logs run_logs

Before submitting anything, the script checks that every simulator is fresh
(call counter 0). The fault schedule is keyed by call number, so a run on
simulators that already took calls would fire the wrong faults and give a
wrong flag. Pass --allow-dirty to skip the check.

It then empties the desk's database (letters, steps, tool calls, approvals),
so the Elf's desk shows only this run. Pass --keep-db to keep earlier letters.

PACK.md scripts every Elf approval as "approve". While the letters run, a
scripted Elf polls the desk API for open approvals and approves each one
through the real path (POST /api/approvals/{case_ref}/decision, which pushes
the Hatchet event the waiting elf_gate listens for). Pass --no-scripted-elf
when the worker runs with --auto-approve instead.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

from letter_room.db.store import LetterRoomStore
from letter_room.reader.models import LetterInput
from letter_room.worker.hatchet_app import create_hatchet
from letter_room.worker.outcomes import clear_outcomes
from letter_room.worker.sim_client import SimEndpoints
from letter_room.worker.workflow import WORKFLOW_NAME

DEFAULT_PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"
DEFAULT_API = os.getenv("LETTER_ROOM_API", "http://127.0.0.1:8000")
SCRIPTED_ELF_NAME = "Flag pack script"

# Approve only approvals at least this old. elf_gate opens the approval row a
# moment before it starts waiting for the decision event; an event pushed in
# that gap could be missed, so the scripted Elf gives the wait time to start.
APPROVAL_MIN_AGE_SECONDS = 2.0
POLL_SECONDS = 2.0


def load_letters(pack_dir: Path) -> list[LetterInput]:
    """Read flag_letters.jsonl from a pack directory."""
    path = pack_dir / "flag_letters.jsonl"
    return [
        LetterInput.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def check_fresh_sims(endpoints: SimEndpoints) -> list[str]:
    """Return a problem per simulator that is unreachable or has already taken calls."""
    problems = []
    for service in ("stockroom", "workshop", "sleigh"):
        url = f"{endpoints.url_for(service)}/state"  # type: ignore[arg-type]
        try:
            state = httpx.get(url, timeout=3.0).json()
        except httpx.HTTPError as exc:
            problems.append(f"{service}: not reachable at {url} ({exc})")
            continue
        if state.get("calls", 0) != 0:
            problems.append(f"{service}: has already taken {state['calls']} calls")
    return problems


def clear_desk_db(store_factory=LetterRoomStore) -> str | None:
    """Empty the desk's read model before a run. Returns an error message, or None."""
    try:
        store_factory().clear_all()
    except Exception as exc:  # psycopg errors, DB not running, ...
        return f"{type(exc).__name__}: {exc}"
    return None


def _choose_sku(approval: dict) -> str | None:
    """The SKU the scripted Elf approves: the proposed one, else the first candidate."""
    if approval.get("proposed_sku"):
        return approval["proposed_sku"]
    candidates = approval.get("candidates") or []
    return candidates[0] if candidates else None


def _age_seconds(approval: dict) -> float:
    """Seconds since the approval row was created (0 if the timestamp is missing)."""
    created = approval.get("created_at")
    if not created:
        return 0.0
    created_at = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - created_at).total_seconds()


async def scripted_elf(api: str, stop: asyncio.Event,
                       transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Approve every open approval until `stop` is set (PACK.md: approvals are scripted).

    `transport` lets tests swap in a fake API.
    """
    warned_unreachable = False
    async with httpx.AsyncClient(base_url=api, timeout=5.0, transport=transport) as client:
        while not stop.is_set():
            try:
                resp = await client.get("/api/approvals", params={"status": "open"})
                resp.raise_for_status()
                approvals = resp.json().get("approvals", [])
            except httpx.HTTPError as exc:
                if not warned_unreachable:
                    print(f"scripted elf: desk API not reachable at {api} ({exc}); "
                          "letters that need an Elf will wait", file=sys.stderr)
                    warned_unreachable = True
                approvals = []

            for approval in approvals:
                if _age_seconds(approval) < APPROVAL_MIN_AGE_SECONDS:
                    continue  # let elf_gate start waiting first
                case_ref = approval["case_ref"]
                sku = _choose_sku(approval)
                # Approving needs a catalog SKU; with none on offer, refuse kindly instead.
                decision = {"approved": sku is not None, "sku": sku, "elf_name": SCRIPTED_ELF_NAME}
                try:
                    r = await client.post(f"/api/approvals/{case_ref}/decision", json=decision)
                    if r.status_code == 409:
                        continue  # already decided
                    r.raise_for_status()
                    verdict = f"approved {sku}" if sku else "refused (no SKU to approve)"
                    print(f"scripted elf: {case_ref} {verdict}")
                except httpx.HTTPError as exc:
                    print(f"scripted elf: {case_ref} decision failed ({exc}); will retry", file=sys.stderr)

            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except asyncio.TimeoutError:
                pass


async def run_all(pack_dir: Path, logs_dir: Path, *, embedded: bool = False,
                  api: str | None = DEFAULT_API) -> list[dict]:
    """Trigger every letter in the pack concurrently and await all results."""
    letters = load_letters(pack_dir)
    clear_outcomes(logs_dir)

    hatchet = create_hatchet(embedded=embedded)
    workflow = hatchet.stubs.workflow(name=WORKFLOW_NAME, input_validator=LetterInput)

    stop = asyncio.Event()
    elf = asyncio.create_task(scripted_elf(api, stop)) if api else None
    try:
        results = await asyncio.gather(*(workflow.aio_run(letter) for letter in letters))
    finally:
        stop.set()
        if elf:
            await elf
    return [dict(r) for r in results]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the Letter Room flag pack through Hatchet")
    ap.add_argument("--pack", type=Path, default=DEFAULT_PACK)
    ap.add_argument("--logs", type=Path, default=Path("run_logs"))
    ap.add_argument("--embedded", action="store_true")
    ap.add_argument("--api", default=DEFAULT_API, help="desk API the scripted Elf approves through")
    ap.add_argument("--no-scripted-elf", action="store_true",
                    help="don't approve via the API (use when the worker runs with --auto-approve)")
    ap.add_argument("--allow-dirty", action="store_true",
                    help="skip the check that the simulators are fresh")
    ap.add_argument("--keep-db", action="store_true",
                    help="don't empty the desk's database before the run")
    args = ap.parse_args(argv)

    if not args.allow_dirty:
        problems = check_fresh_sims(SimEndpoints.from_env())
        if problems:
            print("Simulators are not fresh, so the fault schedule would misfire:", file=sys.stderr)
            for p in problems:
                print(f"  - {p}", file=sys.stderr)
            print("Restart them first (docker compose restart sims), or pass --allow-dirty.",
                  file=sys.stderr)
            return 2

    # Start the desk from empty so it shows only this run's 12 letters.
    if not args.keep_db:
        error = clear_desk_db()
        if error:
            print(f"Could not empty the desk database ({error}).", file=sys.stderr)
            print("Is Postgres running (docker compose up -d)? Or pass --keep-db.", file=sys.stderr)
            return 2
        print("Desk database emptied.")

    api = None if args.no_scripted_elf else args.api
    results = asyncio.run(run_all(args.pack, args.logs, embedded=args.embedded, api=api))
    for row in sorted(results, key=lambda r: r.get("case_ref", "")):
        print(json.dumps(row))

    print("\n--- digest.py ---")
    proc = subprocess.run(
        [sys.executable, str(args.pack / "digest.py"), "--pack", str(args.pack), "--logs", str(args.logs)],
        check=False,
    )
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
