"""R3: kill the worker mid-run and prove nothing is done twice and nothing is dropped.

This is an integration test. It needs the Docker stack from `docker compose up`
(the Hatchet engine, the built images and the compose network). It is skipped by
default; run it with:

    .venv/Scripts/python -m pytest -m integration tests/test_worker_kill.py

What it does:
  1. Starts its own simulator container on host ports 8201-8203 (fresh logs in a
     temp folder, 0.4 s latency so calls are in flight when the worker dies).
     The stack's own simulators and worker are not touched.
  2. Starts a worker container (`python -m letter_room.worker`, fake LLM, no DB)
     in a private Hatchet namespace, so the stack's worker never sees these runs.
  3. Submits 8 grantable letters.
  4. Kills the worker container with `docker kill` (SIGKILL: no cleanup, like
     pulling the power cable) twice: once after the first Stockroom reserve
     commits, once after the first Workshop build commits. A new worker
     container starts after each kill.
  5. Waits for every run to finish, then checks the simulators' effect logs:
     every letter booked, exactly one reserve, one build and one book per letter,
     no undo effects, and one outcome line per letter.

Workers run in containers because the Hatchet SDK's worker does not start on
Windows (it registers SIGQUIT).
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "take_home_pack" / "flag_pack"
TOKEN_FILE = ROOT / ".hatchet" / "hatchet.token"
SIM_PORT = 8201
# Names from `docker compose` (project "tryagain"); override if the folder name differs.
NETWORK = os.getenv("KILLTEST_NETWORK", "tryagain_default")
WORKER_IMAGE = os.getenv("KILLTEST_WORKER_IMAGE", "tryagain-worker")
SIMS_IMAGE = os.getenv("KILLTEST_SIMS_IMAGE", "tryagain-sims")
SERVICES = ("stockroom", "workshop", "sleigh")
EFFECT_OP = {"stockroom": "reserve", "workshop": "build", "sleigh": "book"}

pytestmark = pytest.mark.integration


def _hatchet_reachable() -> bool:
    """True when the token file exists and the Hatchet gRPC port answers."""
    if not TOKEN_FILE.exists():
        return False
    try:
        with socket.create_connection(("127.0.0.1", 7077), timeout=1):
            return True
    except OSError:
        return False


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


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for(predicate, timeout: float, what: str, poll: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(poll)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _docker(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout + proc.stderr


def _logs(name: str) -> str:
    return _docker("logs", name, check=False)


@pytest.mark.skipif(not _hatchet_reachable(), reason="needs Hatchet from `docker compose up` (localhost:7077 + token)")
def test_killing_the_worker_mid_run_never_doubles_or_drops_a_wish(tmp_path, monkeypatch):
    run_id = uuid.uuid4().hex[:6]
    sim_logs = tmp_path / "sim_logs"
    worker_logs = tmp_path / "worker_logs"
    worker_logs.mkdir()
    letters = _grant_letters(run_id)

    # This test's own Hatchet client (on the host) uses the same private namespace.
    namespace = f"killtest_{run_id}"
    monkeypatch.setenv("HATCHET_CLIENT_TOKEN", TOKEN_FILE.read_text(encoding="utf-8").strip())
    monkeypatch.setenv("HATCHET_CLIENT_TLS_STRATEGY", "none")
    monkeypatch.setenv("HATCHET_CLIENT_NAMESPACE", namespace)

    sims_name = f"kt-sims-{run_id}"
    containers = [sims_name]
    _docker(
        "run", "-d", "--name", sims_name, "--network", NETWORK,
        "-p", f"{SIM_PORT}:8101", "-p", f"{SIM_PORT + 1}:8102", "-p", f"{SIM_PORT + 2}:8103",
        "-v", f"{sim_logs}:/logs",
        SIMS_IMAGE, "python", "-m", "letter_room.sims",
        "--catalog", "take_home_pack/flag_pack/catalog.json",
        "--logs", "/logs", "--host", "0.0.0.0", "--latency", "0.4",
    )

    def start_worker() -> str:
        name = f"kt-worker-{run_id}-{len(containers)}"
        containers.append(name)
        _docker(
            "run", "-d", "--name", name, "--network", NETWORK,
            "-v", f"{ROOT / '.hatchet'}:/shared:ro",
            "-v", f"{worker_logs}:/logs",
            "-e", "HATCHET_CLIENT_TOKEN_FILE=/shared/hatchet.token",
            "-e", "HATCHET_CLIENT_HOST_PORT=hatchet-lite:7077",
            "-e", "HATCHET_CLIENT_SERVER_URL=http://hatchet-lite:8888",
            "-e", "HATCHET_CLIENT_TLS_STRATEGY=none",
            "-e", f"HATCHET_CLIENT_NAMESPACE={namespace}",
            "-e", f"STOCKROOM_URL=http://{sims_name}:8101",
            "-e", f"WORKSHOP_URL=http://{sims_name}:8102",
            "-e", f"SLEIGH_URL=http://{sims_name}:8103",
            "-e", "LLM_MODE=fake",
            "-e", "PYTHONUNBUFFERED=1",
            WORKER_IMAGE, "python", "-m", "letter_room.worker", "--logs", "/logs", "--no-db",
        )
        _wait_for(lambda: "waiting for tasks" in _logs(name), 60, f"{name} to start", poll=0.5)
        return name

    def kill(name: str) -> None:
        # SIGKILL to the whole container: no graceful shutdown, no cleanup.
        _docker("kill", name)

    def effects(service: str) -> list[dict]:
        return _read_jsonl(sim_logs / f"{service}.jsonl")

    try:
        def sims_up() -> bool:
            try:
                return all(
                    httpx.get(f"http://127.0.0.1:{SIM_PORT + i}/health", timeout=1).status_code == 200
                    for i in range(3)
                )
            except httpx.HTTPError:
                return False

        _wait_for(sims_up, 30, "simulators to start", poll=0.3)
        worker = start_worker()

        # Submit all letters from a background thread; aio_run waits for each result.
        from letter_room.reader.models import LetterInput
        from letter_room.worker.hatchet_app import create_hatchet
        from letter_room.worker.workflow import WORKFLOW_NAME

        hatchet = create_hatchet()
        workflow = hatchet.stubs.workflow(name=WORKFLOW_NAME, input_validator=LetterInput)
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
        _wait_for(lambda: len(effects("stockroom")) >= 1, 120, "the first reserve")
        kill(worker)
        killed_at = {s: len(effects(s)) for s in SERVICES}
        assert killed_at["sleigh"] < len(letters), "kill 1 must land mid-run"
        worker = start_worker()

        # Kill 2: after the first build commits.
        _wait_for(lambda: len(effects("workshop")) >= 1, 180, "the first build")
        kill(worker)
        killed_at_2 = {s: len(effects(s)) for s in SERVICES}
        assert killed_at_2["sleigh"] < len(letters), "kill 2 must land mid-run"
        worker = start_worker()

        # Every run must still finish after the kills.
        submitter.join(timeout=300)
        assert not submitter.is_alive(), "runs did not finish within 300 s after the kills"
        assert "error" not in outcome, f"a run failed: {outcome.get('error')!r}"

        # Calls the simulators received (includes retries and replays after the kills).
        calls = {s: httpx.get(f"http://127.0.0.1:{SIM_PORT + i}/state", timeout=2).json()["calls"]
                 for i, s in enumerate(SERVICES)}
        print(f"\neffects committed at kill 1: {killed_at}")
        print(f"effects committed at kill 2: {killed_at_2}")
        print(f"calls received per simulator: {calls} (effects per simulator: {len(letters)})")
    finally:
        for name in containers:
            _docker("rm", "-f", name, check=False)

    # ----- the proof: what the simulators actually committed -----
    refs = {l["case_ref"]: l["sku"] for l in letters}
    for service in SERVICES:
        rows = effects(service)
        ops = [(r["case_ref"], r["op"]) for r in rows]
        # Exactly one forward effect per letter: nothing done twice, nothing dropped.
        assert sorted(ops) == sorted((ref, EFFECT_OP[service]) for ref in refs), f"{service} effects: {ops}"
        # The right SKU, and one unit each.
        assert all(r["sku"] == refs[r["case_ref"]] and r["qty"] == 1 for r in rows), f"{service}: {rows}"

    outcomes = _read_jsonl(worker_logs / "outcomes.jsonl")
    assert sorted((o["case_ref"], o["outcome"]) for o in outcomes) == sorted((ref, "booked") for ref in refs)
