"""R4: a run waiting for an Elf survives worker restarts, and times out sensibly.

Integration tests: need `docker compose up` (Hatchet engine, built images,
compose network). Skipped by default; run them with:

    .venv/Scripts/python -m pytest -m integration tests/test_elf_gate_restart.py -s

Both tests send a letter the fake reader has no answer for, so `read` returns
`ask_elf` and `elf_gate` waits durably for the event `elf:decision:<case_ref>`
or a timer, whichever comes first. While it waits, the worker container is
SIGKILLed and a new one started (helpers in tests/integration_stack.py).

  1. Approval after a restart: the Elf's decision arrives after the kill, the
     run resumes on the new worker and books the gift exactly once.
  2. Timeout after a restart: nobody answers. The deadline set before the kill
     still holds (the restart does not start the timer again), the letter is
     refused with a kind "write again" reply, and no simulator is ever called.
"""
from __future__ import annotations

import time

import pytest

from integration_stack import EFFECT_OP, SERVICES, Stack, hatchet_reachable, wait_for

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not hatchet_reachable(), reason="needs `docker compose up` (Hatchet on localhost:7077 + token)"),
]

# No entry in fake_decisions.json, so the fake reader routes it to the Elf.
UNSURE_BODY = "Dear Santa, please surprise me with something wonderful. Love, Juno"


def _hatchet():
    # Imported late: the Stack sets the private namespace in the environment first.
    from letter_room.worker.hatchet_app import create_hatchet
    return create_hatchet()


def _start_run(hatchet, case_ref: str) -> str:
    """Create one letter run (no waiting) and return its run id."""
    from letter_room.worker.workflow import WORKFLOW_NAME
    details = hatchet.runs.create(WORKFLOW_NAME, {"case_ref": case_ref, "child": "Juno", "body": UNSURE_BODY})
    return details.run.metadata.id


def _task(hatchet, run_id: str, name: str):
    """The run's task called `name`, or None if it has not been created yet."""
    for task in hatchet.runs.get(run_id).tasks:
        if task.display_name == name or task.display_name.startswith(f"{name}"):
            return task
    return None


def _status(task) -> str:
    return "" if task is None else str(getattr(task.status, "value", task.status))


def _wait_until_elf_gate_waits(hatchet, run_id: str) -> None:
    """Block until `read` is done and `elf_gate` is running (i.e. waiting for the Elf)."""
    wait_for(
        lambda: _status(_task(hatchet, run_id, "read")) == "COMPLETED"
        and _status(_task(hatchet, run_id, "elf_gate")) == "RUNNING",
        90, "elf_gate to start waiting", poll=0.5,
    )
    # Give the durable wait a moment to register with the engine.
    time.sleep(3)


def _wait_until_finished(hatchet, run_id: str, timeout: float) -> str:
    final = {}

    def done() -> bool:
        status = str(getattr(hatchet.runs.get_status(run_id), "value", hatchet.runs.get_status(run_id)))
        final["status"] = status
        return status in {"COMPLETED", "FAILED", "CANCELLED"}

    wait_for(done, timeout, "the run to finish", poll=1.0)
    if final["status"] != "COMPLETED":
        # Show why: each task's status and error, straight from Hatchet.
        for task in hatchet.runs.get(run_id).tasks:
            print(f"  task {task.display_name}: {_status(task)} {task.error_message or ''}")
    return final["status"]


def test_elf_wait_survives_a_worker_restart_then_books_once(tmp_path, monkeypatch):
    with Stack(tmp_path, monkeypatch, sim_port=8211) as stack:
        hatchet = _hatchet()
        case_ref = f"EG-{stack.run_id}-1"
        worker = stack.start_worker()

        run_id = _start_run(hatchet, case_ref)
        _wait_until_elf_gate_waits(hatchet, run_id)

        # Pull the cable while the run waits for the Elf.
        stack.kill(worker)
        time.sleep(2)
        assert all(not stack.effects(s) for s in SERVICES), "nothing may happen before approval"
        stack.start_worker()

        # The Elf answers after the restart (same event the desk's approve button pushes).
        from letter_room.worker.workflow import elf_decision_event_key
        hatchet.events.push(
            elf_decision_event_key(case_ref),
            {"approved": True, "sku": "TELESCOPE", "letter_text": "Dear Juno, a telescope is on its way!",
             "elf_name": "Test Elf"},
        )

        assert _wait_until_finished(hatchet, run_id, timeout=180) == "COMPLETED"

        elf_gate = _task(hatchet, run_id, "elf_gate").output or {}
        print(f"\nelf_gate output after restart: {elf_gate}")
        assert elf_gate.get("decision_source") == "elf"

        # Exactly one reserve, build and book of the SKU the Elf chose.
        for service in SERVICES:
            rows = stack.effects(service)
            assert [(r["case_ref"], r["op"], r["sku"]) for r in rows] == [
                (case_ref, EFFECT_OP[service], "TELESCOPE")
            ], f"{service}: {rows}"
        assert stack.outcomes() == [{"case_ref": case_ref, "outcome": "booked"}]


def test_elf_wait_times_out_after_a_restart_and_refuses_kindly(tmp_path, monkeypatch):
    timeout_hours = 1 / 60  # 60 s instead of 24 h
    with Stack(tmp_path, monkeypatch, sim_port=8221) as stack:
        hatchet = _hatchet()
        case_ref = f"EG-{stack.run_id}-2"
        worker = stack.start_worker("--elf-timeout-hours", str(timeout_hours))

        run_id = _start_run(hatchet, case_ref)
        _wait_until_elf_gate_waits(hatchet, run_id)
        waiting_since = time.monotonic()

        # Kill 15 s into the 60 s wait, stay down 3 s, then start a new worker.
        time.sleep(15)
        stack.kill(worker)
        time.sleep(3)
        stack.start_worker("--elf-timeout-hours", str(timeout_hours))
        restarted_at = time.monotonic()

        assert _wait_until_finished(hatchet, run_id, timeout=120) == "COMPLETED"
        finished_at = time.monotonic()
        waited = finished_at - waiting_since

        elf_gate = _task(hatchet, run_id, "elf_gate").output or {}
        print(f"\nwaited {waited:.1f}s in total, {finished_at - restarted_at:.1f}s after the restart; "
              f"elf_gate output: {elf_gate}")
        assert elf_gate.get("decision_source") == "timeout"
        assert elf_gate.get("approved") is False
        assert "write to us again" in elf_gate.get("letter_text", "")
        timeout_s = timeout_hours * 3600
        assert waited >= timeout_s - 5  # the timer really ran (minus the ~3 s settle above)
        # The deadline did not restart with the new worker: Hatchet replays the durable
        # sleep, so the run ends about one timeout after the wait began (plus slack for
        # Hatchet to notice the dead worker), not a full timeout after the restart.
        # Measured: 58.4 s in total for a 60 s timeout with a kill 15 s in.
        assert waited <= timeout_s + 12, f"deadline was extended by the restart ({waited:.1f}s)"

        # Something sensible: a kind refusal, and no simulator was ever called.
        assert stack.calls() == {s: 0 for s in SERVICES}
        assert stack.outcomes() == [{"case_ref": case_ref, "outcome": "refused"}]
