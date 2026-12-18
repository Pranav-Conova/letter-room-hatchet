"""Stockroom, Workshop and Sleigh simulators in one stdlib HTTP server.

Each service counts every call it receives (retries and compensations
included), injects faults from a schedule or from on-demand rules, honours
idempotency keys, and logs every committed effect as one JSON line.

Endpoints
    POST /{service}/{op}   body {"case_ref", "sku", "qty"}; header Idempotency-Key
    POST /faults           add an on-demand fault rule
    POST /reset            clear all state and logs (re-seeds stock)
    GET  /state            counters, stock, committed keys, active rules
    GET  /health           liveness

Call outcome, in order:
    1. count the call; fire a scheduled or on-demand fault if one matches
    2. faults before commit: timeout (hold, then drop), error (500),
       rate_limit (429), slow (delay, then carry on)
    3. idempotency key seen before -> return the stored result, log nothing
    4. otherwise commit: update stock, append the effect log line
    5. faults after commit: lose_response_after_commit (drop the connection),
       kill_worker_after_commit (reply {"kill": true}; the client must exit)
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVICES: dict[str, tuple[str, str]] = {
    "stockroom": ("reserve", "release"),
    "workshop": ("build", "cancel"),
    "sleigh": ("book", "cancel"),
}
FAULTS_BEFORE_COMMIT = {"timeout", "error", "rate_limit", "slow"}
FAULTS_AFTER_COMMIT = {"lose_response_after_commit", "kill_worker_after_commit"}
ALL_FAULTS = FAULTS_BEFORE_COMMIT | FAULTS_AFTER_COMMIT


class BadRequest(Exception):
    """The request itself is wrong (unknown service, op or SKU, bad body)."""


class Conflict(Exception):
    """A permanent business failure (out of stock, nothing to cancel)."""


@dataclass
class Rule:
    """An on-demand fault: fires on the next `remaining` calls to a service."""
    service: str
    fault: str
    remaining: int


@dataclass
class Settings:
    timeout_hold: float = 6.0       # seconds a `timeout` call is held before being dropped
    slow_delay: float = 2.0         # seconds a `slow` call is delayed
    sleigh_per_minute: int = 0      # ambient Sleigh rate limit; 0 = off


@dataclass
class Service:
    name: str
    calls: int = 0
    done: dict[str, dict] = field(default_factory=dict)       # idempotency key -> result
    active: dict[str, str] = field(default_factory=dict)      # case_ref -> sku with a live effect
    recent: list[float] = field(default_factory=list)         # call times, for the ambient rate limit


@dataclass
class Decision:
    """What the handler must do with one call, decided under the lock."""
    fault: str | None = None
    fault_id: str | None = None
    status: int = 200
    body: dict | None = None


class Simulators:
    def __init__(self, catalog_path: Path, logs_dir: Path,
                 schedule_path: Path | None = None, settings: Settings | None = None):
        self.catalog_path = Path(catalog_path) # toys list with stock counts
        self.schedule_path = Path(schedule_path) if schedule_path else None
        self.logs = Path(logs_dir)
        self.settings = settings or Settings()
        self.lock = threading.Lock()
        self.reset()

    # ---------- state ----------

    def reset(self) -> None:
        with self.lock:
            catalog = json.loads(self.catalog_path.read_text())
            self.stock = {item["sku"]: int(item["stock"]) for item in catalog["items"]}
            self.services = {name: Service(name) for name in SERVICES}
            self.schedule: dict[tuple[str, int], dict] = {}
            if self.schedule_path:
                for f in json.loads(self.schedule_path.read_text())["faults"]:
                    self.schedule[(f["service"], int(f["call"]))] = f
            self.rules: list[Rule] = []
            self.manual_count = 0
            self.logs.mkdir(parents=True, exist_ok=True)
            for name in [*SERVICES, "faults", "manual_faults"]:
                (self.logs / f"{name}.jsonl").write_text("")

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "stock": dict(self.stock),
                "services": {
                    s.name: {"calls": s.calls, "committed": sorted(s.done), "active": dict(s.active)}
                    for s in self.services.values()
                },
                "rules": [vars(r) for r in self.rules],
            }

    def add_rule(self, service: str, fault: str, count: int = 1) -> None:
        if service not in SERVICES:
            raise BadRequest(f"unknown service {service!r}")
        if fault not in ALL_FAULTS:
            raise BadRequest(f"unknown fault {fault!r}")
        if count < 1:
            raise BadRequest("count must be at least 1")
        with self.lock:
            self.rules.append(Rule(service, fault, count))

    def _append(self, name: str, row: dict) -> None:
        with open(self.logs / f"{name}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    # ---------- one call ----------

    def begin(self, service: str, op: str) -> Decision:
        """Step 1: count the call and pick the fault it gets, if any."""
        if service not in SERVICES:
            raise BadRequest(f"unknown service {service!r}")
        if op not in SERVICES[service]:
            raise BadRequest(f"{service} has no op {op!r}")
        with self.lock:
            svc = self.services[service]
            svc.calls += 1
            scheduled = self.schedule.get((service, svc.calls))
            if scheduled:
                self._append("faults", {"id": scheduled["id"]})
                return Decision(fault=scheduled["fault"], fault_id=scheduled["id"])
            for rule in self.rules:
                if rule.service == service:
                    rule.remaining -= 1
                    if rule.remaining == 0:
                        self.rules.remove(rule)
                    self.manual_count += 1
                    fault_id = f"manual-{self.manual_count}"
                    self._append("manual_faults", {"id": fault_id, "service": service,
                                                   "call": svc.calls, "fault": rule.fault})
                    return Decision(fault=rule.fault, fault_id=fault_id)
            if service == "sleigh" and self.settings.sleigh_per_minute > 0:
                now = time.monotonic()
                svc.recent = [t for t in svc.recent if now - t < 60]
                if len(svc.recent) >= self.settings.sleigh_per_minute:
                    return Decision(fault="rate_limit")
                svc.recent.append(now)
            return Decision()

    def commit(self, service: str, op: str, case_ref: str, sku: str, qty: int, key: str) -> dict:
        """Steps 3-4: replay a seen key, or commit the effect and log it."""
        if not case_ref:
            raise BadRequest("case_ref is required")
        if sku not in self.stock:
            raise BadRequest(f"unknown sku {sku!r}")
        if qty != 1:
            raise BadRequest("qty must be 1")
        plus, _minus = SERVICES[service]
        with self.lock:
            svc = self.services[service]
            if key in svc.done:
                return {**svc.done[key], "replayed": True}
            if op == plus:
                if case_ref in svc.active:
                    raise Conflict(f"{case_ref} already has a {plus} for {svc.active[case_ref]}")
                if service == "stockroom":
                    if self.stock[sku] < qty:
                        raise Conflict(f"{sku} is out of stock")
                    self.stock[sku] -= qty
                svc.active[case_ref] = sku
            else:
                if svc.active.get(case_ref) != sku:
                    raise Conflict(f"{case_ref} has no {plus} of {sku} to undo")
                if service == "stockroom":
                    self.stock[sku] += qty
                del svc.active[case_ref]
            self._append(service, {"op": op, "case_ref": case_ref, "sku": sku, "qty": qty})
            result = {"service": service, "op": op, "case_ref": case_ref, "sku": sku, "qty": qty}
            svc.done[key] = result
            return {**result, "replayed": False}


# ---------- HTTP ----------

def make_handler(sims: Simulators):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep test output quiet
            pass

        def _send(self, status: int, body: dict, headers: dict | None = None) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _drop(self) -> None:
            """Close the connection without sending any response."""
            self.close_connection = True

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError as e:
                raise BadRequest(f"body is not valid JSON ({e})")
            if not isinstance(body, dict):
                raise BadRequest("body must be a JSON object")
            return body

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"ok": True})
            elif self.path == "/state":
                self._send(200, sims.snapshot())
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):
            try:
                body = self._body()
                if self.path == "/reset":
                    sims.reset()
                    return self._send(200, {"ok": True})
                if self.path == "/faults":
                    sims.add_rule(body.get("service", ""), body.get("fault", ""), int(body.get("count", 1)))
                    return self._send(200, {"ok": True})
                parts = self.path.strip("/").split("/")
                if len(parts) != 2:
                    return self._send(404, {"error": "not_found"})
                self._call(parts[0], parts[1], body)
            except BadRequest as e:
                self._send(400, {"error": "bad_request", "message": str(e)})

        def _call(self, service: str, op: str, body: dict) -> None:
            case_ref = str(body.get("case_ref", ""))
            sku = str(body.get("sku", ""))
            try:
                qty = int(body.get("qty", 1))
            except (TypeError, ValueError):
                raise BadRequest("qty must be an integer")
            key = self.headers.get("Idempotency-Key") or f"{case_ref}:{op}"

            d = sims.begin(service, op)
            meta = {"fault": d.fault, "fault_id": d.fault_id} if d.fault else {}
            if d.fault == "timeout":
                time.sleep(sims.settings.timeout_hold)
                return self._drop()
            if d.fault == "error":
                return self._send(500, {"error": "internal_error", **meta})
            if d.fault == "rate_limit":
                return self._send(429, {"error": "rate_limited", **meta}, {"Retry-After": "1"})
            if d.fault == "slow":
                time.sleep(sims.settings.slow_delay)

            try:
                result = sims.commit(service, op, case_ref, sku, qty, key)
            except Conflict as e:
                return self._send(409, {"error": "conflict", "message": str(e), **meta})

            if d.fault == "lose_response_after_commit":
                return self._drop()
            if d.fault == "kill_worker_after_commit":
                return self._send(200, {"ok": True, "kill": True, "result": result, **meta})
            self._send(200, {"ok": True, "result": result, **meta})

    return Handler


def make_server(sims: Simulators, host: str = "127.0.0.1", port: int = 8100) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(sims))
    server.daemon_threads = True
    return server
