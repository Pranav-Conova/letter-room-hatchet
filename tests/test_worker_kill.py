"""R3: kill the worker mid-run and prove nothing is done twice and nothing is dropped.

Integration test: needs `docker compose up` (Hatchet engine, built images,
compose network). Skipped by default; run it with:

    .venv/Scripts/python -m pytest -m integration tests/test_worker_kill.py -s

What it does (helpers in tests/integration_stack.py):
  1. Starts its own simulator container on host ports 8201-8203 (fresh logs,
     0.4 s latency so calls are in flight when the worker dies) and a worker
     container in a private Hatchet namespace. The stack's own simulators and
     worker are not touched.
  2. Submits 8 grantable letters.
  3. Kills the worker container with `docker kill` (SIGKILL, like pulling the
     power cable) twice: after the first Stockroom reserve commits, and after
     the first Workshop build commits. A new worker starts after each kill.
  4. Waits for every run to finish, then checks the simulators' effect logs:
     every letter booked, exactly one reserve, one build and one book per letter,
     no undo effects, and one outcome line per letter.
"""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from integration_stack import EFFECT_OP, ROOT, SERVICES, Stack, hatchet_reachable, wait_for

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not hatchet_reachable(), reason="needs `docker compose up` (Hatchet on localhost:7077 + token)"),
]


def _grant_letters(run_id: str, count: int = 8) -> list[dict]:
    """Clear grant letters from the eval set under fresh case refs.

    The fake model also matches on the letter body, so new case refs still get
    the recorded 'grant' answer.
    """
    rows = [json.loads(line) for line in (ROOT / "evals" / "letters.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    grants = [r for r in rows if r["expected_decision"] == "grant"][:count]
    return [
        {"case_ref": f"KT-{run_id}-{i:02d}", "child": r["child"], "body": r["body"], "sku": r["expected_sku"]}
        for i, r in enumerate(grants, start=1)
    ]


def test_killing_the_worker_mid_run_never_doubles_or_drops_a_wish(tmp_path, monkeypatch):
    with Stack(tmp_path, monkeypatch, sim_port=8201) as stack:
        letters = _grant_letters(stack.run_id)
        worker = stack.start_worker()

        # Submit all letters from a background thread; aio_run waits for each result.
        from letter_room.reader.models import LetterInput
        from letter_room.worker.hatchet_app import create_hatchet
        from letter_room.worker.workflow import WORKFLOW_NAME

        workflow = create_hatchet().stubs.workflow(name=WORKFLOW_NAME, input_validator=LetterInput)
        outcome: dict = {}

        def submit_all() -> None:
            async def go():
                return await asyncio.gather(*(
                    workflow.aio_run(LetterInput(case_ref=l["case_ref"], child=l["child"], body=l["body"]))
                    for l in letters
                ))
            try:
                outcome["results"] = asyncio.run(go())
            except BaseException as exc:  # surfaced by the main thread below
                outcome["error"] = exc

        submitter = threading.Thread(target=submit_all, daemon=True)
        submitter.start()

        # Kill 1: as soon as the first reserve has committed, while the rest are in flight.
        wait_for(lambda: len(stack.effects("stockroom")) >= 1, 120, "the first reserve")
        stack.kill(worker)
        killed_at = {s: len(stack.effects(s)) for s in SERVICES}
        assert killed_at["sleigh"] < len(letters), "kill 1 must land mid-run"
        worker = stack.start_worker()

        # Kill 2: after the first build commits.
        wait_for(lambda: len(stack.effects("workshop")) >= 1, 180, "the first build")
        stack.kill(worker)
        killed_at_2 = {s: len(stack.effects(s)) for s in SERVICES}
        assert killed_at_2["sleigh"] < len(letters), "kill 2 must land mid-run"
        stack.start_worker()

        # Every run must still finish after the kills.
        submitter.join(timeout=300)
        assert not submitter.is_alive(), "runs did not finish within 300 s after the kills"
        assert "error" not in outcome, f"a run failed: {outcome.get('error')!r}"

        print(f"\neffects committed at kill 1: {killed_at}")
        print(f"effects committed at kill 2: {killed_at_2}")
        print(f"calls received per simulator: {stack.calls()} (effects per simulator: {len(letters)})")

        # ----- the proof: what the simulators actually committed -----
        refs = {l["case_ref"]: l["sku"] for l in letters}
        for service in SERVICES:
            rows = stack.effects(service)
            ops = [(r["case_ref"], r["op"]) for r in rows]
            # Exactly one forward effect per letter: nothing done twice, nothing dropped.
            assert sorted(ops) == sorted((ref, EFFECT_OP[service]) for ref in refs), f"{service} effects: {ops}"
            # The right SKU, and one unit each.
            assert all(r["sku"] == refs[r["case_ref"]] and r["qty"] == 1 for r in rows), f"{service}: {rows}"

        assert sorted((o["case_ref"], o["outcome"]) for o in stack.outcomes()) == sorted((ref, "booked") for ref in refs)
