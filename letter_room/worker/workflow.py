"""Hatchet letter-processing workflow: read -> elf_gate -> reserve -> build -> book -> finish."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from hatchet_sdk import (
    ConcurrencyStrategy,
    Context,
    DurableContext,
    EventWaitResult,
    Hatchet,
    OrGroupResult,
    RateLimit,
    SleepCondition,
    SleepResult,
    Task,
    UserEventCondition,
    Workflow,
    or_,
)
from pydantic_ai import Agent

from letter_room.catalog import Catalog
from letter_room.reader.agent import read_letter
from letter_room.reader.models import LetterInput, Reading
from letter_room.worker.outcomes import record_outcome
from letter_room.worker.sim_client import PermanentSimError, ServiceName, SimClient

WORKFLOW_NAME = "letter-room"
_STEP_RETRIES = 10
_STEP_BACKOFF_MAX = timedelta(seconds=30)
_STEP_EXECUTION_TIMEOUT = timedelta(seconds=15)


def elf_decision_event_key(case_ref: str) -> str:
    """Event key used by elf_gate and Elf approval senders."""
    return f"elf:decision:{case_ref}"


def _unwrap_wait_result(
    results: list[SleepResult | EventWaitResult[Any] | OrGroupResult],
) -> SleepResult | EventWaitResult[Any]:
    first = results[0]
    while isinstance(first, OrGroupResult):
        first = first.result
    return first


async def _execute_service_step(
    ctx: Context,
    upstream_task: Task[LetterInput, dict[str, Any]],
    sim_client: SimClient,
    service: ServiceName,
    op: str,
    case_ref: str,
) -> dict[str, Any]:
    """Run one fulfillment service call if the upstream gate/step approved and committed."""
    upstream = ctx.task_output(upstream_task)
    sku: str | None = upstream.get("sku")
    should_run = bool(upstream.get("approved", upstream.get("committed", False))) and bool(sku)
    if not should_run:
        return {"committed": False, "sku": None}

    result = await sim_client.call(service, op, case_ref, sku)  # type: ignore[arg-type]
    return {"committed": True, "sku": sku, "result": result}


def _committed_sku_from_context(
    ctx: Context,
    task: Task[LetterInput, dict[str, Any]],
) -> str | None:
    """Read a completed task's committed SKU if Hatchet populated it on failure context."""
    try:
        output = ctx.task_output(task)
    except ValueError:
        return None
    if output.get("committed") and output.get("sku"):
        return str(output["sku"])
    return None


def build_letter_workflow(
    hatchet: Hatchet,
    *,
    catalog: Catalog,
    sim_client: SimClient,
    logs_dir: Path,
    reader_agent: Agent[None, Reading],
    elf_timeout: timedelta = timedelta(hours=24),
    sleigh_rpm: int = 0,
    auto_approve: bool = False,
) -> Workflow[LetterInput]:
    """Build and register the straight-chain letter workflow on `hatchet`."""
    workflow = hatchet.workflow(
        name=WORKFLOW_NAME,
        description="Read a child's letter, pause for an Elf if needed, and fulfill via sims.",
        input_validator=LetterInput,
        concurrency=ConcurrencyStrategy(
            expression="input.case_ref",
            max_runs=1,
            strategy="GROUP_ROUND_ROBIN",
        ),
    )

    @workflow.durable_task(name="read", execution_timeout=timedelta(seconds=60))
    async def read_task(input: LetterInput, ctx: DurableContext) -> dict[str, Any]:
        reading = await read_letter(reader_agent, input, catalog)
        return {
            **reading.model_dump(),
            "needs_elf": reading.decision == "ask_elf",
        }

    @workflow.durable_task(name="elf_gate", parents=[read_task])
    async def elf_gate_task(input: LetterInput, ctx: DurableContext) -> dict[str, Any]:
        reading = ctx.task_output(read_task)
        if not reading["needs_elf"]:
            return {
                "approved": reading["decision"] == "grant",
                "sku": reading["sku"],
                "letter_text": reading["letter_text"],
                "decision_source": "agent",
            }

        if auto_approve:
            chosen_sku = reading.get("sku") or (
                reading["candidates"][0] if reading.get("candidates") else None
            )
            approved = catalog.has_sku(chosen_sku)
            return {
                "approved": approved,
                "sku": chosen_sku if approved else None,
                "letter_text": reading["letter_text"],
                "decision_source": "auto_approve",
            }

        wait_results = await ctx.aio_wait_for(
            or_(
                UserEventCondition(event_key=elf_decision_event_key(input.case_ref)),
                SleepCondition(duration=elf_timeout),
            ),
            label=f"elf_gate:{input.case_ref}",
        )
        resolved = _unwrap_wait_result(wait_results)
        if isinstance(resolved, SleepResult):
            return {
                "approved": False,
                "sku": None,
                "letter_text": (
                    f"Dear {input.child}, the elves needed a little more time to check "
                    "on your wish. Please write to us again soon!"
                ),
                "decision_source": "timeout",
            }

        payload = resolved.payload if isinstance(resolved.payload, dict) else {}
        chosen_sku = payload.get("sku") or reading.get("sku")
        approved = bool(payload.get("approved", False)) and catalog.has_sku(chosen_sku)
        reply = payload.get("letter_text") or reading["letter_text"]
        return {
            "approved": approved,
            "sku": chosen_sku if approved else None,
            "letter_text": reply,
            "decision_source": "elf",
        }

    @workflow.task(
        name="reserve",
        parents=[elf_gate_task],
        retries=_STEP_RETRIES,
        backoff_factor=2.0,
        backoff_max=_STEP_BACKOFF_MAX,
        execution_timeout=_STEP_EXECUTION_TIMEOUT,
    )
    async def reserve_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        return await _execute_service_step(
            ctx, elf_gate_task, sim_client, "stockroom", "reserve", input.case_ref
        )

    @workflow.task(
        name="build",
        parents=[reserve_task],
        retries=_STEP_RETRIES,
        backoff_factor=2.0,
        backoff_max=_STEP_BACKOFF_MAX,
        execution_timeout=_STEP_EXECUTION_TIMEOUT,
    )
    async def build_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        return await _execute_service_step(
            ctx, reserve_task, sim_client, "workshop", "build", input.case_ref
        )

    book_rate_limits = (
        [RateLimit(dynamic_key="'sleigh'", units=1, limit=sleigh_rpm, duration="MINUTE")]
        if sleigh_rpm > 0
        else None
    )

    @workflow.task(
        name="book",
        parents=[build_task],
        retries=_STEP_RETRIES,
        backoff_factor=2.0,
        backoff_max=_STEP_BACKOFF_MAX,
        execution_timeout=_STEP_EXECUTION_TIMEOUT,
        rate_limits=book_rate_limits,
    )
    async def book_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        return await _execute_service_step(
            ctx, build_task, sim_client, "sleigh", "book", input.case_ref
        )

    @workflow.task(name="finish", parents=[book_task], retries=3)
    async def finish_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        gate = ctx.task_output(elf_gate_task)
        book_out = ctx.task_output(book_task)
        outcome = "booked" if book_out["committed"] else "refused"
        record_outcome(logs_dir, input.case_ref, outcome)
        return {
            "case_ref": input.case_ref,
            "outcome": outcome,
            "sku": book_out["sku"],
            "letter_text": gate["letter_text"],
        }

    @workflow.on_failure_task(
        name="compensate",
        retries=5,
        backoff_factor=2.0,
        backoff_max=timedelta(seconds=15),
    )
    async def on_failure_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        compensations: tuple[tuple[ServiceName, str, Task[LetterInput, dict[str, Any]]], ...] = (
            ("sleigh", "cancel", book_task),
            ("workshop", "cancel", build_task),
            ("stockroom", "release", reserve_task),
        )
        undone: list[str] = []
        for service, undo_op, step_task in compensations:
            sku = _committed_sku_from_context(ctx, step_task)
            if sku is None:
                sku = await sim_client.get_active_sku(service, input.case_ref)
            if sku is None:
                continue
            try:
                await sim_client.call(service, undo_op, input.case_ref, sku)
                undone.append(f"{service}:{undo_op}")
            except PermanentSimError:
                # Already undone or never committed on the simulator.
                continue

        record_outcome(logs_dir, input.case_ref, "refused")
        return {"case_ref": input.case_ref, "outcome": "refused", "undone": undone}

    return workflow
