"""Run all three simulators in one process, each on its own port.

    python -m letter_room.sims --catalog CATALOG --logs DIR [--schedule SCHEDULE]

Stockroom, Workshop and Sleigh listen on --base-port, +1 and +2
(8101, 8102, 8103 by default). One process on purpose: the three apps share
faults.jsonl, and a single in-process lock keeps its lines whole. The
simulators also outlive any worker the fault schedule kills.
"""
import argparse
import asyncio
from pathlib import Path

import uvicorn

from . import sleigh, stockroom, workshop
from .utils import SimConfig, prepare_logs

# (name, module) in port order.
APPS = [("stockroom", stockroom), ("workshop", workshop), ("sleigh", sleigh)]


async def serve_all(config: SimConfig, host: str, base_port: int) -> None:
    """Start the three uvicorn servers on one event loop and run until stopped."""
    servers = []
    for offset, (name, module) in enumerate(APPS):
        port = base_port + offset
        server = uvicorn.Server(uvicorn.Config(module.create_app(config), host=host,
                                               port=port, log_level="warning"))
        servers.append(server)
        print(f"{name:<9} http://{host}:{port}", flush=True)
    await asyncio.gather(*(s.serve() for s in servers))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Stockroom, Workshop and Sleigh simulators")
    ap.add_argument("--catalog", required=True, type=Path, help="catalog.json: SKUs and starting stock")
    ap.add_argument("--logs", required=True, type=Path, help="folder for effect and fault logs (emptied at start)")
    ap.add_argument("--schedule", type=Path, help="fault_schedule.json to inject by call number")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--base-port", type=int, default=8101, help="Stockroom port; Workshop +1, Sleigh +2")
    ap.add_argument("--timeout-hold", type=float, default=6.0,
                    help="seconds a timeout or lost-response call holds its reply (must exceed the worker's timeout)")
    ap.add_argument("--slow-delay", type=float, default=2.0, help="seconds a slow call is delayed")
    ap.add_argument("--latency", type=float, default=0.5, help="seconds every call waits before it runs (0 = off)")
    ap.add_argument("--sleigh-per-minute", type=int, default=0, help="ambient Sleigh rate limit (0 = off)")
    a = ap.parse_args(argv)

    config = SimConfig(catalog=a.catalog, logs=a.logs, schedule=a.schedule,
                       timeout_hold=a.timeout_hold, slow_delay=a.slow_delay, latency=a.latency,
                       sleigh_per_minute=a.sleigh_per_minute)
    # Fresh run: empty every log before any app starts (state starts empty too).
    prepare_logs(config.logs)
    print(f"simulators starting (logs: {config.logs})", flush=True)
    try:
        asyncio.run(serve_all(config, a.host, a.base_port))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
