"""Tests for scripts/run_flag_pack.py: the fresh-simulator check and the scripted Elf."""
import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from letter_room.worker.sim_client import SimEndpoints

_SPEC = importlib.util.spec_from_file_location(
    "run_flag_pack", Path(__file__).resolve().parents[1] / "scripts" / "run_flag_pack.py"
)
run_flag_pack = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(run_flag_pack)


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


# ---------- fresh-simulator check ----------

def test_fresh_sims_pass(monkeypatch):
    monkeypatch.setattr(httpx, "get", lambda url, timeout: httpx.Response(200, json={"calls": 0}))
    assert run_flag_pack.check_fresh_sims(SimEndpoints()) == []


def test_used_sims_are_reported(monkeypatch):
    calls = {"8101": 3, "8102": 0, "8103": 1}

    def fake_get(url, timeout):
        port = url.split(":")[2].split("/")[0]
        return httpx.Response(200, json={"calls": calls[port]})

    monkeypatch.setattr(httpx, "get", fake_get)
    problems = run_flag_pack.check_fresh_sims(SimEndpoints())
    assert problems == ["stockroom: has already taken 3 calls", "sleigh: has already taken 1 calls"]


def test_unreachable_sims_are_reported(monkeypatch):
    def fake_get(url, timeout):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "get", fake_get)
    problems = run_flag_pack.check_fresh_sims(SimEndpoints())
    assert len(problems) == 3 and all("not reachable" in p for p in problems)


# ---------- scripted Elf ----------

def test_choose_sku_prefers_proposed_then_first_candidate():
    assert run_flag_pack._choose_sku({"proposed_sku": "BELL", "candidates": ["KITE-BLUE"]}) == "BELL"
    assert run_flag_pack._choose_sku({"proposed_sku": None, "candidates": ["KITE-BLUE", "BELL"]}) == "KITE-BLUE"
    assert run_flag_pack._choose_sku({"proposed_sku": None, "candidates": []}) is None


def _run_elf(approvals: list[dict], decided: list) -> None:
    """Run the scripted Elf against a fake desk API for one poll, then stop it."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"approvals": approvals})
        decided.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(run_flag_pack.scripted_elf(
            "http://desk", stop, transport=httpx.MockTransport(handler)))
        await asyncio.sleep(0.1)  # one poll
        stop.set()
        await task

    asyncio.run(go())


def test_scripted_elf_approves_open_approvals():
    decided = []
    _run_elf([{"case_ref": "NP-1", "proposed_sku": None, "candidates": ["KITE-BLUE"], "created_at": _ago(10)}],
             decided)
    assert decided == [("/api/approvals/NP-1/decision",
                        {"approved": True, "sku": "KITE-BLUE", "elf_name": "Flag pack script"})]


def test_scripted_elf_refuses_when_no_sku_on_offer():
    decided = []
    _run_elf([{"case_ref": "NP-2", "proposed_sku": None, "candidates": [], "created_at": _ago(10)}], decided)
    assert decided[0][1]["approved"] is False


def test_scripted_elf_waits_for_new_approvals_to_settle():
    decided = []
    _run_elf([{"case_ref": "NP-3", "proposed_sku": "BELL", "candidates": [], "created_at": _ago(0)}], decided)
    assert decided == []  # too new: elf_gate may not be waiting yet


# ---------- emptying the desk database ----------

def test_clear_desk_db_empties_the_store():
    cleared = []

    class FakeStore:
        def clear_all(self):
            cleared.append(True)

    assert run_flag_pack.clear_desk_db(FakeStore) is None
    assert cleared == [True]


def test_clear_desk_db_reports_a_failure():
    class BrokenStore:
        def clear_all(self):
            raise ConnectionError("db down")

    assert run_flag_pack.clear_desk_db(BrokenStore) == "ConnectionError: db down"
