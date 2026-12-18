"""Submit the 12 flag-pack letters to Hatchet, wait for completion, and run digest.py.

Start the simulators and worker in separate terminals first:
    .venv/Scripts/python -m letter_room.sims --catalog take_home_pack/flag_pack/catalog.json ^
        --schedule take_home_pack/flag_pack/fault_schedule.json --logs run_logs
    .venv/Scripts/python -m letter_room.worker --logs run_logs --auto-approve
    .venv/Scripts/python scripts/run_flag_pack.py --logs run_logs
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from pathlib import Path

from letter_room.reader.models import LetterInput
from letter_room.worker.hatchet_app import create_hatchet
from letter_room.worker.outcomes import clear_outcomes
from letter_room.worker.workflow import WORKFLOW_NAME

DEFAULT_PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"


def load_letters(pack_dir: Path) -> list[LetterInput]:
    """Read flag_letters.jsonl from a pack directory."""
    path = pack_dir / "flag_letters.jsonl"
    return [
        LetterInput.model_validate_json(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


async def run_all(pack_dir: Path, logs_dir: Path, *, embedded: bool = False) -> list[dict]:
    """Trigger every letter in the pack concurrently and await all results."""
    letters = load_letters(pack_dir)
    clear_outcomes(logs_dir)

    hatchet = create_hatchet(embedded=embedded)
    workflow = hatchet.stubs.workflow(name=WORKFLOW_NAME, input_validator=LetterInput)

    results = await asyncio.gather(*(workflow.aio_run(letter) for letter in letters))
    return [dict(r) for r in results]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the Letter Room flag pack through Hatchet")
    ap.add_argument("--pack", type=Path, default=DEFAULT_PACK)
    ap.add_argument("--logs", type=Path, default=Path("run_logs"))
    ap.add_argument("--embedded", action="store_true")
    args = ap.parse_args(argv)

    results = asyncio.run(run_all(args.pack, args.logs, embedded=args.embedded))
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
