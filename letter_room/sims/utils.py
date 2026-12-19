"""Shared parts of the three simulators (Stockroom, Workshop, Sleigh).

Each simulator is a small FastAPI app with two endpoints: one that does an
effect (reserve / build / book) and one that undoes it (release / cancel).
Everything they have in common lives here:

    SimConfig      settings shared by all three apps
    CallRequest    the request body every endpoint takes
    Conflict       a permanent business failure (out of stock, nothing to undo)
    JsonlLogs      appends one JSON line per committed effect or fired fault
    SimService     the call flow: count, fault, replay, commit, fault
    admin_router   GET /health, GET /state, POST /faults for each app

The call flow inside SimService.handle runs these steps in order:

    1. Count the call. Every call counts, retries and undos included,
       because the fault schedule is keyed by call number.
    2. Pick a fault for this call: a scheduled one (by call number), else an
       on-demand one (POST /faults), else the optional ambient rate limit.
    3. Faults before commit: timeout, error and rate_limit fail with nothing
       committed; slow delays the call, then carries on.
    4. Idempotency: a key seen before returns the stored result and logs
       nothing, so a retry can never commit twice.
    5. Commit: check the effect is allowed, update state, append the log line.
    6. Faults after commit: lose_response_after_commit holds the reply until
       the client has given up; kill_worker_after_commit replies
       {"kill": true} and the worker's client must exit its process.

Why "hold" instead of dropping the connection: FastAPI/uvicorn always sends
a reply (a 500 if the app raises), so it cannot close a socket silently.
Holding the reply longer than the client's timeout looks the same to the
worker: no answer in time. The worker's call timeout must therefore be
shorter than SimConfig.timeout_hold. See DECISIONS.md.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

# Faults that fail or delay the call before anything is committed.
FAULTS_BEFORE_COMMIT = {"timeout", "error", "rate_limit", "slow"}
# Faults that let the effect commit, then break the reply or the worker.
FAULTS_AFTER_COMMIT = {"lose_response_after_commit", "kill_worker_after_commit"}
ALL_FAULTS = FAULTS_BEFORE_COMMIT | FAULTS_AFTER_COMMIT

# Log files written into SimConfig.logs. The first three and faults.jsonl are
# read by digest.py; manual_faults.jsonl is ours (on-demand demo faults).
LOG_FILES = ["stockroom", "workshop", "sleigh", "faults", "manual_faults"]


# ---------------------------------------------------------------------------
# Settings and request body
# ---------------------------------------------------------------------------

@dataclass
class SimConfig:
    """Settings shared by all three simulators."""
    catalog: Path                    # catalog.json: the SKUs that exist (and Stockroom's stock)
    logs: Path                       # folder for the effect and fault logs
    schedule: Path | None = None     # fault_schedule.json; None = no scheduled faults
    timeout_hold: float = 6.0        # seconds a timeout / lost-response call holds its reply
    slow_delay: float = 2.0          # seconds a slow call is delayed before it carries on
    latency: float = 0.5             # seconds every call waits first, like a real network service
    sleigh_per_minute: int = 0       # ambient Sleigh rate limit; 0 = off


class CallRequest(BaseModel):
    """Body of every effect endpoint. FastAPI rejects anything else with a 422."""
    case_ref: str = Field(min_length=1)   # the letter this effect belongs to
    sku: str = Field(min_length=1)        # catalog SKU; checked against the catalog in handle()
    qty: Literal[1] = 1                   # always one gift per letter


class Conflict(Exception):
    """A permanent business failure: out of stock, or nothing to undo. Becomes a 409."""


def load_catalog(path: Path) -> dict[str, int]:
    """Read catalog.json and return {sku: stock}."""
    catalog = json.loads(Path(path).read_text())
    return {item["sku"]: int(item["stock"]) for item in catalog["items"]}


def prepare_logs(logs: Path) -> None:
    """Create the logs folder and empty every log file. Called once at start-up."""
    logs.mkdir(parents=True, exist_ok=True)
    for name in LOG_FILES:
        (logs / f"{name}.jsonl").write_text("")


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------

# One lock for every log file. All three apps run in one process (see
# __main__.py), and faults.jsonl is shared by all of them, so a single
# in-process lock keeps lines from interleaving.
_LOG_LOCK = threading.Lock()


class JsonlLogs:
    """Appends one JSON object per line to <logs>/<name>.jsonl."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def append(self, name: str, row: dict) -> None:
        with _LOG_LOCK, open(self.folder / f"{name}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------------------
# The shared call flow
# ---------------------------------------------------------------------------

@dataclass
class ManualRule:
    """An on-demand fault from POST /faults: hits the next `remaining` calls."""
    fault: str
    remaining: int


# Service-specific commit rule, e.g. the Stockroom's stock check.
# Called with (op, request); raises Conflict to refuse the effect.
CommitHook = Callable[[str, CallRequest], None]


@dataclass
class SimService:
    """State and call flow for one simulator.

    do_op / undo_op are the service's two operations, e.g. reserve / release.
    """
    name: str
    do_op: str
    undo_op: str
    config: SimConfig
    rate_limit_per_minute: int = 0                            # 0 = no ambient rate limit
    calls: int = 0                                            # every call received, from 1
    done: dict[str, dict] = field(default_factory=dict)       # idempotency key -> stored result
    active: dict[str, str] = field(default_factory=dict)      # case_ref -> SKU with a live effect
    rules: list[ManualRule] = field(default_factory=list)     # on-demand faults, oldest first
    manual_count: int = 0                                     # numbers manual fault ids
    recent: list[float] = field(default_factory=list)         # call times, for the ambient limit

    def __post_init__(self) -> None:
        self.logs = JsonlLogs(self.config.logs)
        self.skus = set(load_catalog(self.config.catalog))
        # Keep only this service's rows of the schedule, keyed by call number.
        self.schedule: dict[int, dict] = {}
        if self.config.schedule:
            for row in json.loads(Path(self.config.schedule).read_text())["faults"]:
                if row["service"] == self.name:
                    self.schedule[int(row["call"])] = row

    # ----- step 1 and 2: count the call and pick its fault -----

    def _next_fault(self) -> tuple[str | None, str | None]:
        """Count this call and return (fault, fault_id), or (None, None)."""
        self.calls += 1

        # Scheduled faults come first: they must fire on exactly this call number.
        # They are the only faults written to faults.jsonl, which digest.py counts.
        row = self.schedule.get(self.calls)
        if row:
            self.logs.append("faults", {"id": row["id"]})
            return row["fault"], row["id"]

        # Then on-demand faults (for demos). They go to manual_faults.jsonl so
        # they can never change the flag's fault count.
        if self.rules:
            rule = self.rules[0]
            rule.remaining -= 1
            if rule.remaining == 0:
                self.rules.pop(0)
            self.manual_count += 1
            fault_id = f"manual-{self.name}-{self.manual_count}"
            self.logs.append("manual_faults", {"id": fault_id, "service": self.name,
                                               "call": self.calls, "fault": rule.fault})
            return rule.fault, fault_id

        # Finally the ambient rate limit ("the Sleigh takes a few bookings a minute").
        if self.rate_limit_per_minute > 0:
            now = time.monotonic()
            self.recent = [t for t in self.recent if now - t < 60]
            if len(self.recent) >= self.rate_limit_per_minute:
                return "rate_limit", None
            self.recent.append(now)

        return None, None

    # ----- step 4 and 5: replay or commit -----

    def _commit(self, op: str, req: CallRequest, key: str, hook: CommitHook | None) -> dict:
        """Return the stored result for a seen key, or commit the effect and log it.

        This method never awaits, so in the event loop it runs as one block:
        two concurrent calls with the same key cannot both commit.
        """
        # Step 4: a repeat of a call that already committed. Nothing new happens.
        if key in self.done:
            return {**self.done[key], "replayed": True}

        # Step 5: check the effect is allowed before changing anything.
        if op == self.do_op and req.case_ref in self.active:
            # Same letter, new key: refuse rather than give a second gift.
            raise Conflict(f"{req.case_ref} already has a {self.do_op} for {self.active[req.case_ref]}")
        if op == self.undo_op and self.active.get(req.case_ref) != req.sku:
            raise Conflict(f"{req.case_ref} has no {self.do_op} of {req.sku} to undo")
        if hook:
            hook(op, req)  # service rule, e.g. stock; raises Conflict to refuse

        # Allowed: record the effect, log it for digest.py, remember the key.
        if op == self.do_op:
            self.active[req.case_ref] = req.sku
        else:
            del self.active[req.case_ref]
        self.logs.append(self.name, {"op": op, "case_ref": req.case_ref, "sku": req.sku, "qty": req.qty})
        result = {"service": self.name, "op": op, "case_ref": req.case_ref, "sku": req.sku, "qty": req.qty}
        self.done[key] = result
        return {**result, "replayed": False}

    # ----- the whole flow -----

    async def handle(self, op: str, req: CallRequest, key: str | None,
                     hook: CommitHook | None = None) -> JSONResponse:
        """Run one effect call through steps 1-6 and build the HTTP reply."""
        if req.sku not in self.skus:
            raise HTTPException(400, f"unknown sku {req.sku!r}")
        # Without an Idempotency-Key header, the letter and op identify the call.
        key = key or f"{req.case_ref}:{op}"

        # Default latency: every call (faulty or not, replay or not) takes a little
        # time, as a real service would. It stays well below the worker's 4 s timeout.
        if self.config.latency > 0:
            await asyncio.sleep(self.config.latency)

        # Steps 1-2.
        fault, fault_id = self._next_fault()
        meta = {"fault": fault, "fault_id": fault_id} if fault else {}

        # Step 3: faults before commit.
        if fault == "timeout":
            # Hold past the client's timeout; the client sees no answer in time.
            await asyncio.sleep(self.config.timeout_hold)
            return JSONResponse({"error": "timeout", **meta}, status_code=504)
        if fault == "error":
            return JSONResponse({"error": "internal_error", **meta}, status_code=500)
        if fault == "rate_limit":
            return JSONResponse({"error": "rate_limited", **meta}, status_code=429,
                                headers={"Retry-After": "1"})
        if fault == "slow":
            await asyncio.sleep(self.config.slow_delay)  # then carry on normally

        # Steps 4-5.
        try:
            result = self._commit(op, req, key, hook)
        except Conflict as e:
            return JSONResponse({"error": "conflict", "message": str(e), **meta}, status_code=409)

        # Step 6: faults after commit.
        if fault == "lose_response_after_commit":
            # The effect is committed, but the reply arrives only after the
            # client gave up, so the worker never learns it succeeded.
            await asyncio.sleep(self.config.timeout_hold)
        if fault == "kill_worker_after_commit":
            # A server cannot kill another process; the worker's client exits
            # when it sees this flag.
            return JSONResponse({"ok": True, "kill": True, "result": result, **meta})
        return JSONResponse({"ok": True, "result": result, **meta})

    # ----- admin -----

    def add_rule(self, fault: str, count: int) -> None:
        """Queue an on-demand fault for the next `count` calls."""
        self.rules.append(ManualRule(fault, count))

    def state(self) -> dict:
        """What GET /state shows: counters, live effects, queued rules."""
        return {"service": self.name, "calls": self.calls, "committed": sorted(self.done),
                "active": dict(self.active), "rules": [vars(r) for r in self.rules]}


class FaultRequest(BaseModel):
    """Body of POST /faults."""
    fault: Literal["timeout", "error", "rate_limit", "slow",
                   "lose_response_after_commit", "kill_worker_after_commit"]
    count: int = Field(default=1, ge=1)


def admin_router(service: SimService, extra_state: Callable[[], dict] | None = None) -> APIRouter:
    """The admin endpoints every simulator has, apart from its two effect endpoints."""
    router = APIRouter(tags=["admin"])

    @router.get("/health")
    async def health() -> dict:
        return {"ok": True, "service": service.name}

    @router.get("/state")
    async def state() -> dict:
        # extra_state lets a service add its own fields (the Stockroom adds stock).
        return {**service.state(), **(extra_state() if extra_state else {})}

    @router.post("/faults")
    async def add_fault(body: FaultRequest) -> dict:
        service.add_rule(body.fault, body.count)
        return {"ok": True, "rules": [vars(r) for r in service.rules]}

    return router
