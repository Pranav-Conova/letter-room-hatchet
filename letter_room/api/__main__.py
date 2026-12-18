"""Run The Elf's Desk FastAPI server.

    python -m letter_room.api --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import argparse
import os

import uvicorn

from letter_room.api.app import create_app


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="The Letter Room Elf's Desk API")
    ap.add_argument("--host", default=os.getenv("API_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.getenv("API_PORT", "8000")))
    args = ap.parse_args(argv)

    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
