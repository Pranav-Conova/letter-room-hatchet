"""Run the Hatchet worker for The Letter Room.

    python -m letter_room.worker --logs run_logs
"""
from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

from pydantic_ai.durable_exec.hatchet import HatchetDurability

from letter_room.catalog import DEFAULT_CATALOG_PATH, load_catalog
from letter_room.db.store import LetterRoomStore
from letter_room.reader.agent import create_reader
from letter_room.worker.hatchet_app import create_hatchet
from letter_room.worker.sim_client import SimClient, SimEndpoints
from letter_room.worker.workflow import build_letter_workflow


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="The Letter Room Hatchet worker")
    ap.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH)
    ap.add_argument("--logs", type=Path, default=Path(os.getenv("LETTER_ROOM_LOGS", "run_logs")))
    ap.add_argument("--llm-mode", default=os.getenv("LLM_MODE", "fake"), choices=["fake", "groq"])
    ap.add_argument("--sim-timeout", type=float, default=float(os.getenv("SIM_CALL_TIMEOUT", "4.0")))
    ap.add_argument("--sleigh-rpm", type=int, default=int(os.getenv("SLEIGH_RPM", "0")))
    ap.add_argument("--read-rpm", type=int, default=int(os.getenv("READ_RPM", "0")),
                    help="max model reads per minute (0 = no limit); use with LLM_MODE=groq")
    ap.add_argument("--elf-timeout-hours", type=float, default=24.0)
    ap.add_argument("--auto-approve", action="store_true")
    ap.add_argument("--db-url", default=os.getenv("APP_DATABASE_URL"))
    ap.add_argument("--no-db", action="store_true", help="Disable Postgres read-model updates")
    ap.add_argument("--embedded", action="store_true", help="Use Hatchet.from_embedded()")
    args = ap.parse_args(argv)

    hatchet = create_hatchet(embedded=args.embedded)
    catalog = load_catalog(args.catalog)
    sim_client = SimClient(SimEndpoints.from_env(), timeout_seconds=args.sim_timeout)

    store: LetterRoomStore | None = None
    if not args.no_db and args.db_url:
        store = LetterRoomStore(args.db_url)
        store.init_schema()

    durability = (
        HatchetDurability(
            hatchet,
            model_task_config={
                "retries": 5,
                "backoff_factor": 2.0,
                "backoff_max": timedelta(seconds=30),
            },
        )
        if args.llm_mode == "groq"
        else None
    )
    reader_agent = create_reader(catalog, durability=durability, mode=args.llm_mode)
    extra_workflows = durability.workflows if durability is not None else []

    workflow = build_letter_workflow(
        hatchet,
        catalog=catalog,
        sim_client=sim_client,
        logs_dir=args.logs,
        reader_agent=reader_agent,
        store=store,
        elf_timeout=timedelta(hours=args.elf_timeout_hours),
        sleigh_rpm=args.sleigh_rpm,
        # The read cap protects Groq's token budget; the fake reader makes no
        # model call, so a READ_RPM left in .env must not slow fake runs.
        read_rpm=args.read_rpm if args.llm_mode == "groq" else 0,
        auto_approve=args.auto_approve,
    )

    async def lifespan() -> AsyncIterator[None]:
        try:
            yield
        finally:
            await sim_client.aclose()

    worker = hatchet.worker(
        "letter-room-worker",
        workflows=[workflow, *extra_workflows],
        lifespan=lifespan,
    )
    print(
        f"worker starting (llm_mode={args.llm_mode}, logs={args.logs}, sim_timeout={args.sim_timeout}s)",
        flush=True,
    )
    worker.start()


if __name__ == "__main__":
    main()
