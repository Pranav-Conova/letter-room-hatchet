"""Shared helpers for the integration tests (worker kill, Elf gate restart/timeout).

Each test gets a private, throwaway slice of the Docker stack:
  - its own simulator container (fresh logs in a temp folder, its own host ports),
  - worker containers it can start and SIGKILL at will,
  - a private Hatchet namespace, so the stack's own worker never sees its runs.

The Hatchet engine itself is the one from `docker compose up`. Workers run in
containers because the Hatchet SDK's worker does not start natively on Windows
(it registers SIGQUIT).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
TOKEN_FILE = ROOT / ".hatchet" / "hatchet.token"
SERVICES = ("stockroom", "workshop", "sleigh")
EFFECT_OP = {"stockroom": "reserve", "workshop": "build", "sleigh": "book"}

# Names from `docker compose` (project "tryagain"); override if the folder name differs.
NETWORK = os.getenv("KILLTEST_NETWORK", "tryagain_default")
WORKER_IMAGE = os.getenv("KILLTEST_WORKER_IMAGE", "tryagain-worker")
SIMS_IMAGE = os.getenv("KILLTEST_SIMS_IMAGE", "tryagain-sims")


def hatchet_reachable() -> bool:
    """True when the token file exists and the Hatchet gRPC port answers."""
    if not TOKEN_FILE.exists():
        return False
    try:
        with socket.create_connection(("127.0.0.1", 7077), timeout=1):
            return True
    except OSError:
        return False


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def wait_for(predicate, timeout: float, what: str, poll: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(poll)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def docker(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if check and proc.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout + proc.stderr


class Stack:
    """One test's simulators + workers. Call close() when done (use as a context manager)."""

    def __init__(self, tmp_path: Path, monkeypatch, sim_port: int, sim_latency: float = 0.4):
        self.run_id = uuid.uuid4().hex[:6]
        self.namespace = f"itest_{self.run_id}"
        self.sim_port = sim_port
        self.sim_logs = tmp_path / "sim_logs"
        self.worker_logs = tmp_path / "worker_logs"
        self.worker_logs.mkdir()
        self.sims_name = f"it-sims-{self.run_id}"
        self.containers: list[str] = []

        # This test's own Hatchet client (on the host) uses the same private namespace.
        monkeypatch.setenv("HATCHET_CLIENT_TOKEN", TOKEN_FILE.read_text(encoding="utf-8").strip())
        monkeypatch.setenv("HATCHET_CLIENT_TLS_STRATEGY", "none")
        monkeypatch.setenv("HATCHET_CLIENT_NAMESPACE", self.namespace)

        self.containers.append(self.sims_name)
        docker(
            "run", "-d", "--name", self.sims_name, "--network", NETWORK,
            "-p", f"{sim_port}:8101", "-p", f"{sim_port + 1}:8102", "-p", f"{sim_port + 2}:8103",
            "-v", f"{self.sim_logs}:/logs",
            SIMS_IMAGE, "python", "-m", "letter_room.sims",
            "--catalog", "take_home_pack/flag_pack/catalog.json",
            "--logs", "/logs", "--host", "0.0.0.0", "--latency", str(sim_latency),
        )
        wait_for(self._sims_up, 30, "simulators to start", poll=0.3)

    def __enter__(self) -> Stack:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _sims_up(self) -> bool:
        try:
            return all(
                httpx.get(f"http://127.0.0.1:{self.sim_port + i}/health", timeout=1).status_code == 200
                for i in range(3)
            )
        except httpx.HTTPError:
            return False

    def start_worker(self, *extra_args: str) -> str:
        """Start a worker container (fake LLM, no DB) and wait until it takes tasks."""
        name = f"it-worker-{self.run_id}-{len(self.containers)}"
        self.containers.append(name)
        docker(
            "run", "-d", "--name", name, "--network", NETWORK,
            "-v", f"{ROOT / '.hatchet'}:/shared:ro",
            "-v", f"{self.worker_logs}:/logs",
            "-e", "HATCHET_CLIENT_TOKEN_FILE=/shared/hatchet.token",
            "-e", "HATCHET_CLIENT_HOST_PORT=hatchet-lite:7077",
            "-e", "HATCHET_CLIENT_SERVER_URL=http://hatchet-lite:8888",
            "-e", "HATCHET_CLIENT_TLS_STRATEGY=none",
            "-e", f"HATCHET_CLIENT_NAMESPACE={self.namespace}",
            "-e", f"STOCKROOM_URL=http://{self.sims_name}:8101",
            "-e", f"WORKSHOP_URL=http://{self.sims_name}:8102",
            "-e", f"SLEIGH_URL=http://{self.sims_name}:8103",
            "-e", "LLM_MODE=fake",
            "-e", "PYTHONUNBUFFERED=1",
            WORKER_IMAGE, "python", "-m", "letter_room.worker", "--logs", "/logs", "--no-db", *extra_args,
        )
        wait_for(lambda: "waiting for tasks" in docker("logs", name, check=False), 60,
                 f"{name} to start", poll=0.5)
        return name

    def kill(self, name: str) -> None:
        """SIGKILL the whole worker container: no graceful shutdown, no cleanup."""
        docker("kill", name)

    def effects(self, service: str) -> list[dict]:
        """Effects the simulator actually committed (its own log, not the worker's belief)."""
        return read_jsonl(self.sim_logs / f"{service}.jsonl")

    def outcomes(self) -> list[dict]:
        return read_jsonl(self.worker_logs / "outcomes.jsonl")

    def calls(self) -> dict[str, int]:
        """Calls each simulator received, retries and replays included."""
        return {
            s: httpx.get(f"http://127.0.0.1:{self.sim_port + i}/state", timeout=2).json()["calls"]
            for i, s in enumerate(SERVICES)
        }

    def close(self) -> None:
        for name in self.containers:
            docker("rm", "-f", name, check=False)
