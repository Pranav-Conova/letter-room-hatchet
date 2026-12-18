"""Run the simulators: python -m letter_room.sims --catalog ... --logs ... [--schedule ...]"""
import argparse
from pathlib import Path

from .server import Settings, Simulators, make_server


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Stockroom, Workshop and Sleigh simulators")
    ap.add_argument("--catalog", required=True, type=Path, help="catalog.json used to seed stock")
    ap.add_argument("--logs", required=True, type=Path, help="directory for effect and fault logs (cleared at start)")
    ap.add_argument("--schedule", type=Path, help="fault_schedule.json to inject by call number")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--timeout-hold", type=float, default=6.0, help="seconds a timeout fault holds the call")
    ap.add_argument("--slow-delay", type=float, default=2.0, help="seconds a slow fault delays the call")
    ap.add_argument("--sleigh-per-minute", type=int, default=0, help="ambient Sleigh rate limit (0 = off)")
    a = ap.parse_args(argv)

    sims = Simulators(a.catalog, a.logs, a.schedule,
                      Settings(a.timeout_hold, a.slow_delay, a.sleigh_per_minute))
    server = make_server(sims, a.host, a.port)
    print(f"simulators listening on http://{a.host}:{a.port} (logs: {a.logs})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
