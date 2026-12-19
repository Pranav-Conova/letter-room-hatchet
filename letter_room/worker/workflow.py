"""Hatchet letter-processing workflow: read -> elf_gate -> reserve -> build -> book -> finish."""
from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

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
from letter_room.reader.agent import read_letter_or_ask_elf
from letter_room.reader.models import LetterInput, Reading
from letter_room.worker.outcomes import record_outcome
from letter_room.worker.sim_client import (
    PermanentSimError,
    ServiceName,
    SimClient,
    TransientSimError,
)

if TYPE_CHECKING:
    from letter_room.db.store import LetterRoomStore

WORKFLOW_NAME = "letter-room"
_STEP_RETRIES = 10
_STEP_BACKOFF_MAX = timedelta(seconds=30)
_STEP_EXECUTION_TIMEOUT = timedelta(seconds=15)
# read: a few retries for non-model failures (e.g. a Postgres blip in the
# progress recorder), and a timeout above the worst case of the model task's
# own retries (5 attempts, backoff capped at 30 s).
_READ_RETRIES = 3
_READ_EXECUTION_TIMEOUT = timedelta(seconds=180)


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


class _ProgressRecorder:
    """Optional Postgres read-model recorder; every method is a no-op when store is None."""

    def __init__(self, store: LetterRoomStore | None) -> None:
        self.store = store

    def start_read(self, letter: LetterInput, workflow_run_id: str) -> None:
        if not self.store:
            return
        self.store.ensure_letter_seeded(
            case_ref=letter.case_ref,
            child=letter.child,
            body=letter.body,
            workflow_run_id=workflow_run_id,
        )
        self.store.upsert_step(letter.case_ref, "read", "running", started=True)

    def finish_read(self, case_ref: str, reading: Reading) -> None:
        if not self.store:
            return
        self.store.record_reading(case_ref, reading)
        self.store.upsert_step(
            case_ref,
            "read",
            "done",
            detail=reading.request_summary,
            finished=True,
        )

    def pass_elf_gate(self, case_ref: str, approved: bool) -> None:
        if not self.store:
            return
        detail = "Clear catalog wish" if approved else "Refused by letter reader"
        self.store.upsert_step(
            case_ref, "elf_gate", "done", detail=detail, started=True, finished=True
        )

    def wait_for_elf(self, case_ref: str, reading: dict[str, Any]) -> None:
        if not self.store:
            return
        self.store.open_approval(
            case_ref,
            request_summary=reading["request_summary"],
            reason=reading["reason"],
            candidates=list(reading.get("candidates") or []),
            proposed_sku=reading.get("sku"),
            proposed_reply=reading["letter_text"],
        )
        self.store.upsert_step(
            case_ref,
            "elf_gate",
            "waiting",
            detail="Waiting for an Elf decision",
            started=True,
        )
        self.store.update_letter_status(
            case_ref,
            "needs_elf",
            status_message="Waiting for your decision",
        )

    def expire_elf_gate(self, case_ref: str, letter_text: str) -> None:
        if not self.store:
            return
        self.store.expire_approval(case_ref, letter_text)
        self.store.upsert_step(
            case_ref,
            "elf_gate",
            "done",
            detail="Timed out after 24 hours",
            finished=True,
        )

    def resolve_elf_gate(self, case_ref: str, approved: bool, sku: str | None) -> None:
        if not self.store:
            return
        detail = f"Approved ({sku})" if approved else "Refused by Elf"
        self.store.upsert_step(case_ref, "elf_gate", "done", detail=detail, finished=True)
        self.store.update_letter_status(
            case_ref,
            "in_progress",
            status_message=detail,
            sku=sku if approved else None,
        )

    def skip_step(self, case_ref: str, step_name: str) -> None:
        if not self.store:
            return
        self.store.upsert_step(
            case_ref, step_name, "skipped", detail="Not required", started=True, finished=True
        )

    def start_tool_step(
        self, case_ref: str, service: ServiceName, op: str, sku: str, attempt: int
    ) -> None:
        if not self.store:
            return
        status = "retrying" if attempt > 1 else "running"
        self.store.upsert_step(
            case_ref, op, status, attempt=attempt, detail=f"{service} {op} ({sku})", started=True
        )
        self.store.upsert_tool_call(
            case_ref,
            service,
            op,
            sku=sku,
            idempotency_key=f"{case_ref}:{op}",
            status=status,
            attempt=attempt,
        )

    def finish_tool_step(
        self,
        case_ref: str,
        service: ServiceName,
        op: str,
        sku: str,
        attempt: int,
        duration_ms: int,
        result: dict[str, Any],
    ) -> None:
        if not self.store:
            return
        replayed = bool(result.get("replayed", False))
        detail = (
            "Picked up again after an interruption. Nothing was repeated."
            if replayed
            else f"{op.capitalize()} committed ({sku})"
        )
        self.store.upsert_step(
            case_ref, op, "done", attempt=attempt, detail=detail, finished=True
        )
        self.store.upsert_tool_call(
            case_ref,
            service,
            op,
            sku=sku,
            idempotency_key=f"{case_ref}:{op}",
            status="done",
            attempt=attempt,
            replayed=replayed,
            duration_ms=duration_ms,
        )
        if replayed:
            self.store.update_letter_status(case_ref, "in_progress", status_message=detail)

    def fail_tool_step(
        self,
        case_ref: str,
        service: ServiceName,
        op: str,
        sku: str,
        attempt: int,
        duration_ms: int,
        error: Exception,
        *,
        transient: bool,
    ) -> None:
        if not self.store:
            return
        status = "retrying" if transient else "failed"
        error_msg = str(error)
        if transient:
            if "429" in error_msg:
                friendly = "Sleigh office is busy. Booking queued."
            else:
                friendly = (
                    f"{service.capitalize()} isn't answering. "
                    f"Trying again (attempt {attempt} of {_STEP_RETRIES})."
                )
        else:
            friendly = error_msg

        self.store.upsert_step(
            case_ref,
            op,
            status,
            attempt=attempt,
            detail=friendly,
            finished=not transient,
        )
        self.store.upsert_tool_call(
            case_ref,
            service,
            op,
            sku=sku,
            idempotency_key=f"{case_ref}:{op}",
            status=status,
            attempt=attempt,
            duration_ms=duration_ms,
            last_error=error_msg,
        )
        self.store.update_letter_status(case_ref, "in_progress", status_message=friendly)

    def finish_workflow(
        self, case_ref: str, outcome: str, sku: str | None, letter_text: str, expired: bool
    ) -> None:
        if not self.store:
            return
        final_status = "expired" if expired else outcome
        self.store.upsert_step(
            case_ref,
            "finish",
            "done",
            detail=f"Finished as {final_status}",
            started=True,
            finished=True,
        )
        self.store.update_letter_status(
            case_ref,
            final_status,
            outcome=outcome,
            sku=sku,
            letter_text=letter_text,
            status_message=(
                "Expired after 24 hours without an Elf decision."
                if expired
                else ("Booked onto Santa's sleigh." if outcome == "booked" else "Kindly refused.")
            ),
        )

    def record_compensation(self, case_ref: str, undone: list[str]) -> None:
        if not self.store:
            return
        detail = f"Undid {', '.join(undone)}" if undone else "No committed effects to undo"
        self.store.upsert_step(
            case_ref, "compensate", "done", detail=detail, started=True, finished=True
        )
        self.store.update_letter_status(
            case_ref,
            "refused",
            outcome="refused",
            sku=None,
            status_message=f"Could not complete fulfillment ({detail}).",
        )


async def _execute_service_step(
    ctx: Context,
    upstream_task: Task[LetterInput, dict[str, Any]],
    sim_client: SimClient,
    service: ServiceName,
    op: str,
    case_ref: str,
    recorder: _ProgressRecorder,
) -> dict[str, Any]:
    """Run one fulfillment service call if the upstream gate/step approved and committed."""
    upstream = ctx.task_output(upstream_task)
    sku: str | None = upstream.get("sku")
    should_run = bool(upstream.get("approved", upstream.get("committed", False))) and bool(sku)
    if not should_run:
        recorder.skip_step(case_ref, op)
        return {"committed": False, "sku": None}

    attempt = ctx.attempt_number
    recorder.start_tool_step(case_ref, service, op, sku, attempt)  # type: ignore[arg-type]
    started = time.monotonic()
    try:
        result = await sim_client.call(service, op, case_ref, sku)  # type: ignore[arg-type]
    except TransientSimError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        recorder.fail_tool_step(
            case_ref, service, op, sku, attempt, duration_ms, exc, transient=True  # type: ignore[arg-type]
        )
        raise
    except PermanentSimError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        recorder.fail_tool_step(
            case_ref, service, op, sku, attempt, duration_ms, exc, transient=False  # type: ignore[arg-type]
        )
        raise

    duration_ms = int((time.monotonic() - started) * 1000)
    recorder.finish_tool_step(
        case_ref, service, op, sku, attempt, duration_ms, result  # type: ignore[arg-type]
    )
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
    store: LetterRoomStore | None = None,
    elf_timeout: timedelta = timedelta(hours=24),
    sleigh_rpm: int = 0,
    read_rpm: int = 0,
    auto_approve: bool = False,
) -> Workflow[LetterInput]:
    """Build and register the straight-chain letter workflow on `hatchet`."""
    recorder = _ProgressRecorder(store)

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

    # Optional cap on model reads per minute across all workers (READ_RPM), so a burst
    # of letters stays under the model provider's free-tier limits. Waiting for a
    # slot happens in Hatchet's queue, not inside the task's execution timeout.
    read_rate_limits = (
        [RateLimit(dynamic_key="'model-read'", units=1, limit=read_rpm, duration="MINUTE")]
        if read_rpm > 0
        else None
    )

    @workflow.durable_task(
        name="read",
        rate_limits=read_rate_limits,
        retries=_READ_RETRIES,
        backoff_factor=2.0,
        backoff_max=timedelta(seconds=15),
        execution_timeout=_READ_EXECUTION_TIMEOUT,
    )
    async def read_task(input: LetterInput, ctx: DurableContext) -> dict[str, Any]:
        recorder.start_read(input, ctx.workflow_run_id)
        # Model failures become ask_elf inside; only non-model errors fail the task.
        reading = await read_letter_or_ask_elf(reader_agent, input, catalog)
        recorder.finish_read(input.case_ref, reading)
        return {
            **reading.model_dump(),
            "needs_elf": reading.decision == "ask_elf",
        }

    @workflow.durable_task(name="elf_gate", parents=[read_task])
    async def elf_gate_task(input: LetterInput, ctx: DurableContext) -> dict[str, Any]:
        reading = ctx.task_output(read_task)
        if not reading["needs_elf"]:
            approved = reading["decision"] == "grant"
            recorder.pass_elf_gate(input.case_ref, approved)
            return {
                "approved": approved,
                "sku": reading["sku"],
                "letter_text": reading["letter_text"],
                "decision_source": "agent",
            }

        if auto_approve:
            chosen_sku = reading.get("sku") or (
                reading["candidates"][0] if reading.get("candidates") else None
            )
            approved = catalog.has_sku(chosen_sku)
            recorder.resolve_elf_gate(input.case_ref, approved, chosen_sku if approved else None)
            return {
                "approved": approved,
                "sku": chosen_sku if approved else None,
                "letter_text": reading["letter_text"],
                "decision_source": "auto_approve",
            }

        recorder.wait_for_elf(input.case_ref, reading)
        wait_results = await ctx.aio_wait_for(
            or_(
                UserEventCondition(event_key=elf_decision_event_key(input.case_ref)),
                SleepCondition(duration=elf_timeout),
            ),
            label=f"elf_gate:{input.case_ref}",
        )
        resolved = _unwrap_wait_result(wait_results)
        if isinstance(resolved, SleepResult):
            reply = (
                f"Dear {input.child}, the elves needed a little more time to check "
                "on your wish. Please write to us again soon!"
            )
            recorder.expire_elf_gate(input.case_ref, reply)
            return {
                "approved": False,
                "sku": None,
                "letter_text": reply,
                "decision_source": "timeout",
            }

        payload = resolved.payload if isinstance(resolved.payload, dict) else {}
        chosen_sku = payload.get("sku") or reading.get("sku")
        approved = bool(payload.get("approved", False)) and catalog.has_sku(chosen_sku)
        reply = payload.get("letter_text") or reading["letter_text"]
        recorder.resolve_elf_gate(input.case_ref, approved, chosen_sku if approved else None)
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
            ctx, elf_gate_task, sim_client, "stockroom", "reserve", input.case_ref, recorder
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
            ctx, reserve_task, sim_client, "workshop", "build", input.case_ref, recorder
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
            ctx, build_task, sim_client, "sleigh", "book", input.case_ref, recorder
        )

    @workflow.task(name="finish", parents=[book_task], retries=3)
    async def finish_task(input: LetterInput, ctx: Context) -> dict[str, Any]:
        gate = ctx.task_output(elf_gate_task)
        book_out = ctx.task_output(book_task)
        outcome = "booked" if book_out["committed"] else "refused"
        record_outcome(logs_dir, input.case_ref, outcome)
        recorder.finish_workflow(
            input.case_ref,
            outcome,
            book_out["sku"],
            gate["letter_text"],
            expired=gate.get("decision_source") == "timeout",
        )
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
                res = await sim_client.call(service, undo_op, input.case_ref, sku)
                undone.append(f"{service}:{undo_op}")
                if store:
                    store.upsert_tool_call(
                        input.case_ref,
                        service,
                        undo_op,
                        sku=sku,
                        idempotency_key=f"{input.case_ref}:{undo_op}",
                        status="done",
                        replayed=bool(res.get("replayed", False)),
                    )
            except PermanentSimError:
                continue

        record_outcome(logs_dir, input.case_ref, "refused")
        recorder.record_compensation(input.case_ref, undone)
        return {"case_ref": input.case_ref, "outcome": "refused", "undone": undone}

    return workflow
