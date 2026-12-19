"""Tests for the three FastAPI simulators.

Most tests drive the apps in-process with FastAPI's TestClient. One test
starts a real uvicorn server to prove that a lost response really makes a
client time out.
"""
import json
import threading
import time
from pathlib import Path

import httpx2 as httpx  # Starlette's TestClient also uses httpx2; same API as httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from letter_room.sims import SimConfig, prepare_logs, sleigh, stockroom, workshop

PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"
BODY = {"case_ref": "NP-1", "sku": "BIKE-RED", "qty": 1}


# ---------- helpers ----------

def read_log(logs: Path, name: str) -> list[dict]:
    """Every JSON line in <logs>/<name>.jsonl."""
    text = (logs / f"{name}.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def write_schedule(tmp_path: Path, faults: list[dict]) -> Path:
    """A fault_schedule.json holding just these faults."""
    p = tmp_path / "schedule.json"
    p.write_text(json.dumps({"pack_id": "test", "faults": faults}))
    return p


@pytest.fixture
def sims(tmp_path):
    """Build the three apps with short holds; returns (clients, logs).

    Call sims(schedule=..., catalog=..., sleigh_per_minute=...) to customise.
    """
    def _build(schedule=None, catalog=PACK / "catalog.json", **settings):
        logs = tmp_path / "logs"
        prepare_logs(logs)
        settings.setdefault("latency", 0)  # keep unit tests fast; one test checks latency itself
        config = SimConfig(catalog=catalog, logs=logs, schedule=schedule,
                           timeout_hold=0.05, slow_delay=0.01, **settings)
        clients = {name: TestClient(module.create_app(config))
                   for name, module in [("stockroom", stockroom), ("workshop", workshop), ("sleigh", sleigh)]}
        return clients, logs
    return _build


# ---------- normal behaviour ----------

def test_reserve_commits_logs_and_takes_stock(sims):
    c, logs = sims()
    r = c["stockroom"].post("/reserve", json=BODY)
    assert r.status_code == 200 and r.json()["result"]["replayed"] is False
    assert read_log(logs, "stockroom") == [{"op": "reserve", "case_ref": "NP-1", "sku": "BIKE-RED", "qty": 1}]
    assert c["stockroom"].get("/state").json()["stock"]["BIKE-RED"] == 49


def test_same_key_is_replayed_not_committed_twice(sims):
    c, logs = sims()
    c["stockroom"].post("/reserve", json=BODY, headers={"Idempotency-Key": "NP-1:reserve"})
    r = c["stockroom"].post("/reserve", json=BODY, headers={"Idempotency-Key": "NP-1:reserve"})
    assert r.status_code == 200 and r.json()["result"]["replayed"] is True
    assert len(read_log(logs, "stockroom")) == 1
    state = c["stockroom"].get("/state").json()
    assert state["stock"]["BIKE-RED"] == 49
    assert state["calls"] == 2  # a replay still counts as a call


def test_missing_key_defaults_to_case_ref_and_op(sims):
    c, logs = sims()
    c["workshop"].post("/build", json=BODY)
    r = c["workshop"].post("/build", json=BODY)
    assert r.json()["result"]["replayed"] is True
    assert len(read_log(logs, "workshop")) == 1


def test_second_effect_with_new_key_is_refused(sims):
    c, logs = sims()
    c["sleigh"].post("/book", json=BODY, headers={"Idempotency-Key": "a"})
    r = c["sleigh"].post("/book", json=BODY, headers={"Idempotency-Key": "b"})
    assert r.status_code == 409
    assert len(read_log(logs, "sleigh")) == 1


def test_release_undoes_reserve(sims):
    c, logs = sims()
    c["stockroom"].post("/reserve", json=BODY)
    assert c["stockroom"].post("/release", json=BODY).status_code == 200
    assert [r["op"] for r in read_log(logs, "stockroom")] == ["reserve", "release"]
    assert c["stockroom"].get("/state").json()["stock"]["BIKE-RED"] == 50


def test_cancel_without_effect_is_conflict(sims):
    c, _ = sims()
    assert c["workshop"].post("/cancel", json=BODY).status_code == 409
    assert c["sleigh"].post("/cancel", json=BODY).status_code == 409


def test_bad_requests(sims):
    c, _ = sims()
    assert c["stockroom"].post("/reserve", json={**BODY, "sku": "DRAGON"}).status_code == 400
    assert c["stockroom"].post("/reserve", json={**BODY, "qty": 2}).status_code == 422
    assert c["stockroom"].post("/reserve", json={"sku": "BELL"}).status_code == 422
    assert c["stockroom"].post("/book", json=BODY).status_code == 404  # wrong service


def test_out_of_stock(sims, tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"pack_id": "t", "items": [{"sku": "BELL", "name": "Bell", "stock": 1}]}))
    c, logs = sims(catalog=catalog)
    assert c["stockroom"].post("/reserve", json={"case_ref": "NP-1", "sku": "BELL"}).status_code == 200
    r = c["stockroom"].post("/reserve", json={"case_ref": "NP-2", "sku": "BELL"})
    assert r.status_code == 409 and "out of stock" in r.json()["message"]
    assert len(read_log(logs, "stockroom")) == 1


# ---------- scheduled faults ----------

@pytest.mark.parametrize("fault,status", [("error", 500), ("rate_limit", 429), ("timeout", 504)])
def test_failing_faults_do_not_commit(sims, tmp_path, fault, status):
    c, logs = sims(write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1, "fault": fault}]))
    assert c["stockroom"].post("/reserve", json=BODY).status_code == status
    assert read_log(logs, "stockroom") == []
    assert read_log(logs, "faults") == [{"id": "f1"}]
    assert c["stockroom"].post("/reserve", json=BODY).status_code == 200  # call 2: the retry works
    assert len(read_log(logs, "stockroom")) == 1


def test_slow_still_commits(sims, tmp_path):
    c, logs = sims(write_schedule(tmp_path, [{"id": "f3", "service": "workshop", "call": 1, "fault": "slow"}]))
    r = c["workshop"].post("/build", json=BODY)
    assert r.status_code == 200 and r.json()["fault"] == "slow"
    assert len(read_log(logs, "workshop")) == 1


def test_lost_response_commits_then_retry_replays(sims, tmp_path):
    c, logs = sims(write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1,
                                              "fault": "lose_response_after_commit"}]))
    r = c["stockroom"].post("/reserve", json=BODY)  # TestClient waits out the hold
    assert r.json()["fault"] == "lose_response_after_commit"
    assert len(read_log(logs, "stockroom")) == 1
    r = c["stockroom"].post("/reserve", json=BODY)
    assert r.json()["result"]["replayed"] is True
    assert len(read_log(logs, "stockroom")) == 1


def test_kill_worker_commits_and_says_kill(sims, tmp_path):
    c, logs = sims(write_schedule(tmp_path, [{"id": "f6", "service": "sleigh", "call": 1,
                                              "fault": "kill_worker_after_commit"}]))
    r = c["sleigh"].post("/book", json=BODY)
    assert r.status_code == 200 and r.json()["kill"] is True
    assert len(read_log(logs, "sleigh")) == 1


def test_each_service_counts_its_own_calls(sims, tmp_path):
    c, _ = sims(write_schedule(tmp_path, [{"id": "f3", "service": "workshop", "call": 2, "fault": "error"}]))
    c["stockroom"].post("/reserve", json=BODY)
    c["stockroom"].post("/reserve", json={**BODY, "case_ref": "NP-2"})  # does not move the workshop counter
    assert c["workshop"].post("/build", json=BODY).status_code == 200
    assert c["workshop"].post("/build", json={**BODY, "case_ref": "NP-2"}).status_code == 500


# ---------- on-demand faults and the ambient limit ----------

def test_on_demand_faults_use_their_own_log(sims):
    c, logs = sims()
    assert c["stockroom"].post("/faults", json={"fault": "error", "count": 2}).status_code == 200
    codes = [c["stockroom"].post("/reserve", json=BODY).status_code for _ in range(3)]
    assert codes == [500, 500, 200]
    assert read_log(logs, "faults") == []  # never changes the flag's fault count
    assert [r["id"] for r in read_log(logs, "manual_faults")] == ["manual-stockroom-1", "manual-stockroom-2"]


def test_unknown_on_demand_fault_is_rejected(sims):
    c, _ = sims()
    assert c["sleigh"].post("/faults", json={"fault": "explode"}).status_code == 422


def test_ambient_sleigh_rate_limit(sims):
    c, _ = sims(sleigh_per_minute=2)
    codes = [c["sleigh"].post("/book", json={**BODY, "case_ref": f"NP-{n}"}).status_code for n in range(3)]
    assert codes == [200, 200, 429]


# ---------- the real pack ----------

def test_pack_schedule_fires_every_fault_once(sims):
    """8 letters through all three services with naive retries: all 8 pack faults fire once."""
    c, logs = sims(PACK / "fault_schedule.json")
    skus = ["BIKE-RED", "TELESCOPE", "TRAIN-SET", "PAINT-BOX", "KITE-BLUE", "BOOK-STARS", "SKATES", "PUZZLE-500"]
    steps = [("stockroom", "/reserve"), ("workshop", "/build"), ("sleigh", "/book")]
    for n, sku in enumerate(skus):
        body = {"case_ref": f"NP-{n}", "sku": sku}
        for service, path in steps:
            for _ in range(10):
                r = c[service].post(path, json=body)
                # A lost response counts as a failure: the real worker would never see it.
                if r.status_code == 200 and r.json().get("fault") != "lose_response_after_commit":
                    break
            else:
                pytest.fail(f"{body['case_ref']} {path} never succeeded")
    assert sorted(r["id"] for r in read_log(logs, "faults")) == [f"f{i}" for i in range(1, 9)]
    for service in ("stockroom", "workshop", "sleigh"):
        assert len(read_log(logs, service)) == 8  # exactly one effect per letter


# ---------- a real server ----------

def test_lost_response_times_out_a_real_client(tmp_path):
    """Over a real socket, the hold makes the client time out after the commit."""
    logs = tmp_path / "logs"
    prepare_logs(logs)
    schedule = write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1,
                                          "fault": "lose_response_after_commit"}])
    # latency=0: this test's 0.5 s client timeout must cover the hold, not the default latency.
    config = SimConfig(catalog=PACK / "catalog.json", logs=logs, schedule=schedule, timeout_hold=2.0,
                       latency=0)
    server = uvicorn.Server(uvicorn.Config(stockroom.create_app(config), host="127.0.0.1",
                                           port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(f"http://127.0.0.1:{port}/reserve", json=BODY, timeout=0.5)
        assert len(read_log(logs, "stockroom")) == 1  # committed, but the client never heard
    finally:
        server.should_exit = True
        thread.join(5)


def test_every_call_has_default_latency(sims):
    """Each call waits SimConfig.latency (default 0.5 s) before it runs."""
    assert SimConfig(catalog=PACK / "catalog.json", logs=Path(".")).latency == 0.5
    clients, _ = sims(latency=0.2)
    started = time.monotonic()
    resp = clients["stockroom"].post("/reserve", json={"case_ref": "NP-1", "sku": "BIKE-RED", "qty": 1})
    assert resp.status_code == 200
    assert time.monotonic() - started >= 0.2
