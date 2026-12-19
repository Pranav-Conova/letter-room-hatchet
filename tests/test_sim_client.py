"""Tests for SimClient fault/idempotency handling and idempotent outcomes logging."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from letter_room.sims import SimConfig, prepare_logs, stockroom
from letter_room.worker.outcomes import clear_outcomes, record_outcome
from letter_room.worker.sim_client import (
    PermanentSimError,
    SimClient,
    SimEndpoints,
    TransientSimError,
)

PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"


def _write_schedule(tmp_path: Path, faults: list[dict]) -> Path:
    p = tmp_path / "schedule.json"
    p.write_text(json.dumps({"pack_id": "test", "faults": faults}), encoding="utf-8")
    return p


def test_sim_client_handles_lost_response_replay_and_conflicts(tmp_path):
    logs = tmp_path / "logs"
    prepare_logs(logs)
    schedule = _write_schedule(
        tmp_path,
        [
            {"id": "f1", "service": "stockroom", "call": 1, "fault": "lose_response_after_commit"},
            {"id": "f2", "service": "stockroom", "call": 2, "fault": "error"},
        ],
    )
    config = SimConfig(
        catalog=PACK / "catalog.json",
        logs=logs,
        schedule=schedule,
        timeout_hold=1.0,
        latency=0,  # the 0.3 s client timeout here is about the hold, not the default latency
    )
    server = uvicorn.Server(
        uvicorn.Config(stockroom.create_app(config), host="127.0.0.1", port=0, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    async def exercise() -> None:
        endpoints = SimEndpoints(stockroom=f"http://127.0.0.1:{port}")
        async with SimClient(endpoints, timeout_seconds=0.3) as client:
            # Call 1: commits, holds past 0.3s -> TransientSimError
            with pytest.raises(TransientSimError):
                await client.call("stockroom", "reserve", "NP-1", "BIKE-RED")

            # Call 2: scheduled 500 -> TransientSimError
            with pytest.raises(TransientSimError):
                await client.call("stockroom", "reserve", "NP-1", "BIKE-RED")

            # Call 3: succeeds via idempotency replay (no double commit)
            res = await client.call("stockroom", "reserve", "NP-1", "BIKE-RED")
            assert res["replayed"] is True

            # Active SKU is visible on /state for on_failure compensation
            assert await client.get_active_sku("stockroom", "NP-1") == "BIKE-RED"

            # Different idempotency key for same case_ref hits 409 -> PermanentSimError
            with pytest.raises(PermanentSimError):
                await client.call(
                    "stockroom", "reserve", "NP-1", "BIKE-RED", idempotency_key="NP-1:other"
                )

    try:
        asyncio.run(exercise())
        lines = [
            json.loads(line)
            for line in (logs / "stockroom.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(lines) == 1
    finally:
        server.should_exit = True
        thread.join(5)


def test_sim_client_exits_process_on_kill_flag(monkeypatch):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "kill": True, "result": {"sku": "BELL"}})

    exits: list[int] = []

    def fake_exit(code: int) -> None:
        exits.append(code)
        raise SystemExit(code)

    monkeypatch.setattr("os._exit", fake_exit)

    async def exercise() -> None:
        transport = httpx.MockTransport(handler)
        async with SimClient(transport=transport) as client:
            with pytest.raises(SystemExit):
                await client.call("workshop", "build", "NP-9", "BELL")

    asyncio.run(exercise())
    assert exits == [1]


def test_record_outcome_is_idempotent(tmp_path):
    logs = tmp_path / "logs"
    clear_outcomes(logs)
    record_outcome(logs, "NP-1", "booked")
    record_outcome(logs, "NP-1", "booked")
    record_outcome(logs, "NP-1", "refused")
    record_outcome(logs, "NP-2", "refused")

    rows = [
        json.loads(line)
        for line in (logs / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows == [
        {"case_ref": "NP-1", "outcome": "booked"},
        {"case_ref": "NP-2", "outcome": "refused"},
    ]
