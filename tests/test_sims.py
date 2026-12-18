import http.client
import json
import threading
from pathlib import Path

import pytest

from letter_room.sims import Settings, Simulators, make_server

PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"


def read_log(logs: Path, name: str) -> list[dict]:
    text = (logs / f"{name}.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.fixture
def start(tmp_path):
    """Start a simulator server on a free port; returns (sims, call, logs)."""
    servers = []

    def _start(schedule: Path | None = None, **settings):
        logs = tmp_path / "logs"
        sims = Simulators(PACK / "catalog.json", logs, schedule,
                          Settings(timeout_hold=0.3, slow_delay=0.05, **settings))
        server = make_server(sims, port=0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        port = server.server_address[1]

        def call(path: str, body: dict | None = None, key: str | None = None, timeout: float = 2.0):
            """POST and return (status, json body); (None, None) if the connection dropped."""
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Idempotency-Key"] = key
            try:
                conn.request("POST", path, json.dumps(body or {}), headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read() or b"{}")
            except (http.client.RemoteDisconnected, ConnectionError, TimeoutError):
                return None, None
            finally:
                conn.close()

        return sims, call, logs

    yield _start
    for s in servers:
        s.shutdown()
        s.server_close()


def reserve(call, case_ref="NP-1", sku="BIKE-RED", **kw):
    return call("/stockroom/reserve", {"case_ref": case_ref, "sku": sku, "qty": 1}, **kw)


def write_schedule(tmp_path: Path, faults: list[dict]) -> Path:
    p = tmp_path / "schedule.json"
    p.write_text(json.dumps({"pack_id": "test", "faults": faults}))
    return p


def test_commit_logs_effect_and_updates_stock(start):
    sims, call, logs = start()
    status, body = reserve(call)
    assert status == 200 and body["result"]["replayed"] is False
    assert read_log(logs, "stockroom") == [{"op": "reserve", "case_ref": "NP-1", "sku": "BIKE-RED", "qty": 1}]
    assert sims.snapshot()["stock"]["BIKE-RED"] == 49


def test_same_key_is_replayed_not_committed_twice(start):
    sims, call, logs = start()
    reserve(call, key="NP-1:reserve")
    status, body = reserve(call, key="NP-1:reserve")
    assert status == 200 and body["result"]["replayed"] is True
    assert len(read_log(logs, "stockroom")) == 1
    assert sims.snapshot()["stock"]["BIKE-RED"] == 49
    assert sims.snapshot()["services"]["stockroom"]["calls"] == 2  # replays still count


def test_second_reserve_with_new_key_is_refused(start):
    _, call, logs = start()
    reserve(call, key="a")
    status, body = reserve(call, key="b")
    assert status == 409
    assert len(read_log(logs, "stockroom")) == 1


def test_release_undoes_reserve(start):
    sims, call, logs = start()
    reserve(call)
    status, _ = call("/stockroom/release", {"case_ref": "NP-1", "sku": "BIKE-RED", "qty": 1})
    assert status == 200
    assert [r["op"] for r in read_log(logs, "stockroom")] == ["reserve", "release"]
    assert sims.snapshot()["stock"]["BIKE-RED"] == 50


def test_cancel_without_effect_is_conflict(start):
    _, call, _ = start()
    status, _ = call("/sleigh/cancel", {"case_ref": "NP-1", "sku": "BELL", "qty": 1})
    assert status == 409


def test_bad_requests(start):
    _, call, _ = start()
    assert call("/stockroom/book", {"case_ref": "NP-1", "sku": "BELL"})[0] == 400
    assert call("/garage/reserve", {"case_ref": "NP-1", "sku": "BELL"})[0] == 400
    assert reserve(call, sku="DRAGON")[0] == 400
    assert call("/stockroom/reserve", {"case_ref": "NP-1", "sku": "BELL", "qty": 2})[0] == 400


def test_out_of_stock(start, tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"pack_id": "t", "items": [{"sku": "BELL", "name": "Bell", "stock": 1}]}))
    sims = Simulators(catalog, tmp_path / "l2")
    sims.commit("stockroom", "reserve", "NP-1", "BELL", 1, "k1")
    with pytest.raises(Exception, match="out of stock"):
        sims.commit("stockroom", "reserve", "NP-2", "BELL", 1, "k2")


@pytest.mark.parametrize("fault,status", [("error", 500), ("rate_limit", 429)])
def test_failing_faults_do_not_commit(start, tmp_path, fault, status):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1, "fault": fault}]))
    assert reserve(call)[0] == status
    assert read_log(logs, "stockroom") == []
    assert read_log(logs, "faults") == [{"id": "f1"}]
    assert reserve(call)[0] == 200  # call 2: the retry succeeds
    assert len(read_log(logs, "stockroom")) == 1


def test_timeout_drops_without_commit(start, tmp_path):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1, "fault": "timeout"}]))
    assert reserve(call) == (None, None)
    assert read_log(logs, "stockroom") == []


def test_slow_still_commits(start, tmp_path):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f1", "service": "workshop", "call": 1, "fault": "slow"}]))
    status, body = call("/workshop/build", {"case_ref": "NP-1", "sku": "BELL"})
    assert status == 200 and body["fault"] == "slow"
    assert len(read_log(logs, "workshop")) == 1


def test_lost_response_commits_then_retry_replays(start, tmp_path):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f1", "service": "stockroom", "call": 1,
                                                     "fault": "lose_response_after_commit"}]))
    assert reserve(call, key="NP-1:reserve") == (None, None)
    assert len(read_log(logs, "stockroom")) == 1  # committed despite no reply
    status, body = reserve(call, key="NP-1:reserve")
    assert status == 200 and body["result"]["replayed"] is True
    assert len(read_log(logs, "stockroom")) == 1


def test_kill_worker_commits_and_says_kill(start, tmp_path):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f6", "service": "sleigh", "call": 1,
                                                     "fault": "kill_worker_after_commit"}]))
    status, body = call("/sleigh/book", {"case_ref": "NP-1", "sku": "BELL"})
    assert status == 200 and body["kill"] is True
    assert len(read_log(logs, "sleigh")) == 1
    assert read_log(logs, "faults") == [{"id": "f6"}]


def test_calls_are_counted_per_service(start, tmp_path):
    _, call, logs = start(write_schedule(tmp_path, [{"id": "f3", "service": "workshop", "call": 2, "fault": "error"}]))
    reserve(call, "NP-1")
    reserve(call, "NP-2")  # stockroom calls do not move the workshop counter
    assert call("/workshop/build", {"case_ref": "NP-1", "sku": "BELL"})[0] == 200
    assert call("/workshop/build", {"case_ref": "NP-2", "sku": "BELL"})[0] == 500


def test_on_demand_faults_go_to_manual_log(start):
    _, call, logs = start()
    assert call("/faults", {"service": "stockroom", "fault": "error", "count": 2})[0] == 200
    assert reserve(call)[0] == 500
    assert reserve(call)[0] == 500
    assert reserve(call)[0] == 200
    assert read_log(logs, "faults") == []  # never pollutes the flag's fault count
    assert [r["id"] for r in read_log(logs, "manual_faults")] == ["manual-1", "manual-2"]


def test_ambient_sleigh_rate_limit(start):
    _, call, _ = start(sleigh_per_minute=2)
    for n in range(1, 4):
        status, _ = call("/sleigh/book", {"case_ref": f"NP-{n}", "sku": "BELL"})
        assert status == (200 if n <= 2 else 429)


def test_reset_clears_state_and_logs(start):
    sims, call, logs = start()
    reserve(call)
    assert call("/reset")[0] == 200
    assert read_log(logs, "stockroom") == []
    assert sims.snapshot()["services"]["stockroom"]["calls"] == 0
    assert sims.snapshot()["stock"]["BIKE-RED"] == 50


def test_pack_schedule_fires_every_fault_once(start):
    """Drive 8 letters through all three services with naive retries; all 8 pack faults fire."""
    _, call, logs = start(PACK / "fault_schedule.json")
    skus = ["BIKE-RED", "TELESCOPE", "TRAIN-SET", "PAINT-BOX", "KITE-BLUE", "BOOK-STARS", "SKATES", "PUZZLE-500"]
    steps = [("stockroom", "reserve"), ("workshop", "build"), ("sleigh", "book")]
    for n, sku in enumerate(skus):
        ref = f"NP-{n}"
        for service, op in steps:
            for _ in range(10):
                status, _ = call(f"/{service}/{op}", {"case_ref": ref, "sku": sku}, key=f"{ref}:{op}")
                if status == 200:
                    break
            else:
                pytest.fail(f"{ref} {op} never succeeded")
    assert sorted(r["id"] for r in read_log(logs, "faults")) == [f"f{i}" for i in range(1, 9)]
    for service in ("stockroom", "workshop", "sleigh"):
        assert len(read_log(logs, service)) == 8  # exactly one effect per letter
