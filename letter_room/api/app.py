"""FastAPI backend for The Elf's Desk: REST API + SSE live streams."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from letter_room.catalog import Catalog, load_catalog
from letter_room.db.store import ApprovalConflictError, DuplicateLetterError, LetterRoomStore
from letter_room.reader.models import LetterInput
from letter_room.worker.hatchet_app import create_hatchet
from letter_room.worker.sim_client import SimEndpoints
from letter_room.worker.workflow import WORKFLOW_NAME, elf_decision_event_key

TERMINAL_STATUSES = {"booked", "refused", "expired"}


class CreateLetterRequest(BaseModel):
    """Body of POST /api/letters."""

    case_ref: str | None = Field(default=None, min_length=1, max_length=32)
    child: str = Field(min_length=1, max_length=100)
    body: str = Field(min_length=1, max_length=4000)


class DecisionRequest(BaseModel):
    """Body of POST /api/approvals/{case_ref}/decision."""

    approved: bool
    sku: str | None = None
    letter_text: str | None = None
    elf_name: str = Field(default="Elf on Duty", min_length=1, max_length=80)


def _sse_frame(event: str, payload: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


async def _fetch_live_catalog(catalog: Catalog, stockroom_url: str) -> list[dict[str, Any]]:
    """Return catalog items enriched with live Stockroom stock levels when reachable."""
    live_stock: dict[str, int] = {}
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            resp = await client.get(f"{stockroom_url.rstrip('/')}/state")
            if resp.status_code == 200:
                live_stock = {
                    k: int(v) for k, v in (resp.json().get("stock") or {}).items()
                }
    except httpx.HTTPError:
        pass

    return [
        {
            "sku": item.sku,
            "name": item.name,
            "stock": live_stock.get(item.sku, item.stock),
        }
        for item in catalog.items
    ]


def create_app(
    *,
    store: LetterRoomStore | None = None,
    hatchet: Any | None = None,
    catalog: Catalog | None = None,
    sim_endpoints: SimEndpoints | None = None,
) -> FastAPI:
    """Build the FastAPI app. Pass dependencies explicitly in tests."""
    resolved_store = store or LetterRoomStore()
    resolved_catalog = catalog or load_catalog()
    resolved_endpoints = sim_endpoints or SimEndpoints.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if store is None:
            resolved_store.init_schema()
        app.state.store = resolved_store
        app.state.catalog = resolved_catalog
        app.state.endpoints = resolved_endpoints
        app.state.hatchet = hatchet if hatchet is not None else create_hatchet()
        yield

    app = FastAPI(title="The Letter Room — Elf's Desk API", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/api/catalog")
    async def get_catalog(request: Request) -> dict[str, Any]:
        items = await _fetch_live_catalog(
            request.app.state.catalog,
            request.app.state.endpoints.stockroom,
        )
        return {"items": items}

    @app.get("/api/letters")
    async def list_letters(
        request: Request,
        view: str = Query(default="needs-you", pattern="^(needs-you|in-progress|done|all)$"),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        db: LetterRoomStore = request.app.state.store
        return {
            "letters": db.list_letters(view=view, query=q),
            "counts": db.letter_counts(),
        }

    @app.post("/api/letters", status_code=201)
    async def submit_letter(body: CreateLetterRequest, request: Request) -> dict[str, Any]:
        db: LetterRoomStore = request.app.state.store
        case_ref = (body.case_ref or f"LR-{secrets.token_hex(2).upper()}").strip()
        try:
            letter = db.create_letter(
                case_ref=case_ref,
                child=body.child.strip(),
                body=body.body.strip(),
            )
        except DuplicateLetterError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        run_payload = LetterInput(
            case_ref=case_ref,
            child=body.child.strip(),
            body=body.body.strip(),
        ).model_dump()
        try:
            run_details = await request.app.state.hatchet.runs.aio_create(WORKFLOW_NAME, run_payload)
        except Exception as exc:
            db.delete_letter(case_ref)
            raise HTTPException(
                status_code=502, detail=f"Failed to dispatch workflow to Hatchet: {exc}"
            ) from exc
        workflow_run_id = getattr(getattr(getattr(run_details, "run", None), "metadata", None), "id", None)
        if workflow_run_id:
            db.set_workflow_run_id(case_ref, workflow_run_id)
            letter["workflow_run_id"] = workflow_run_id

        return {"letter": letter, "workflow_run_id": workflow_run_id}

    @app.get("/api/letters/{case_ref}")
    async def get_letter(case_ref: str, request: Request) -> dict[str, Any]:
        detail = request.app.state.store.get_letter_detail(case_ref)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Letter {case_ref!r} not found")
        return detail

    @app.get("/api/letters/{case_ref}/events")
    async def stream_letter_events(case_ref: str, request: Request) -> StreamingResponse:
        db: LetterRoomStore = request.app.state.store
        initial = db.get_letter_detail(case_ref)
        if initial is None:
            raise HTTPException(status_code=404, detail=f"Letter {case_ref!r} not found")

        async def event_stream() -> AsyncIterator[str]:
            last_serialized = json.dumps(initial, sort_keys=True)
            last_ping = time.monotonic()
            yield _sse_frame("letter", initial)
            if initial["letter"]["status"] in TERMINAL_STATUSES:
                return

            while not await request.is_disconnected():
                await asyncio.sleep(0.5)
                current = db.get_letter_detail(case_ref)
                if current is None:
                    return
                serialized = json.dumps(current, sort_keys=True)
                if serialized != last_serialized:
                    last_serialized = serialized
                    last_ping = time.monotonic()
                    yield _sse_frame("letter", current)
                    if current["letter"]["status"] in TERMINAL_STATUSES:
                        return
                elif time.monotonic() - last_ping >= 15.0:
                    last_ping = time.monotonic()
                    yield _sse_frame("ping", {})

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/flow")
    async def get_flow(request: Request, limit: int = Query(30, ge=1, le=100)) -> dict[str, Any]:
        """Snapshot for the Flow view: recent letters plus their steps and tool calls."""
        return request.app.state.store.flow_snapshot(limit)

    @app.get("/api/flow/events")
    async def stream_flow(request: Request, limit: int = Query(30, ge=1, le=100)) -> StreamingResponse:
        """Live Flow view: send a new snapshot whenever anything changes (polls the DB every 0.5 s)."""
        db: LetterRoomStore = request.app.state.store

        async def event_stream() -> AsyncIterator[str]:
            last_serialized = ""
            last_ping = time.monotonic()
            while not await request.is_disconnected():
                current = db.flow_snapshot(limit)
                serialized = json.dumps(current, sort_keys=True)
                if serialized != last_serialized:
                    last_serialized = serialized
                    last_ping = time.monotonic()
                    yield _sse_frame("flow", current)
                elif time.monotonic() - last_ping >= 15.0:
                    # Keep proxies from closing an idle stream.
                    last_ping = time.monotonic()
                    yield _sse_frame("ping", {})
                await asyncio.sleep(0.5)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/approvals/events")
    async def stream_approval_badge(request: Request) -> StreamingResponse:
        db: LetterRoomStore = request.app.state.store

        async def event_stream() -> AsyncIterator[str]:
            last_counts = db.approval_badge_counts()
            last_ping = time.monotonic()
            yield _sse_frame("badge", last_counts)

            while not await request.is_disconnected():
                await asyncio.sleep(1.0)
                counts = db.approval_badge_counts()
                if counts != last_counts:
                    last_counts = counts
                    last_ping = time.monotonic()
                    yield _sse_frame("badge", counts)
                elif time.monotonic() - last_ping >= 15.0:
                    last_ping = time.monotonic()
                    yield _sse_frame("ping", {})

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/approvals")
    async def list_approvals(
        request: Request,
        status: str = Query(default="open", pattern="^(open|expired|decided|all)$"),
    ) -> dict[str, Any]:
        db: LetterRoomStore = request.app.state.store
        return {
            "approvals": db.list_approvals(status_filter=status),
            "counts": db.approval_badge_counts(),
        }

    @app.get("/api/approvals/{case_ref}")
    async def get_approval(case_ref: str, request: Request) -> dict[str, Any]:
        db: LetterRoomStore = request.app.state.store
        approval = db.get_approval_detail(case_ref)
        if approval is None:
            raise HTTPException(status_code=404, detail=f"Approval {case_ref!r} not found")
        catalog_items = await _fetch_live_catalog(
            request.app.state.catalog,
            request.app.state.endpoints.stockroom,
        )
        return {"approval": approval, "catalog": catalog_items}

    @app.post("/api/approvals/{case_ref}/decision")
    async def submit_decision(
        case_ref: str, body: DecisionRequest, request: Request
    ) -> dict[str, Any]:
        db: LetterRoomStore = request.app.state.store
        cat: Catalog = request.app.state.catalog

        if body.approved and not cat.has_sku(body.sku):
            raise HTTPException(
                status_code=422,
                detail=f"Approving requires a valid catalog SKU (got {body.sku!r}).",
            )

        try:
            approval = db.resolve_approval(
                case_ref,
                approved=body.approved,
                sku=body.sku,
                letter_text=body.letter_text,
                elf_name=body.elf_name.strip(),
            )
        except ApprovalConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        try:
            await request.app.state.hatchet.events.aio_push(
                elf_decision_event_key(case_ref),
                {
                    "approved": body.approved,
                    "sku": body.sku if body.approved else None,
                    "letter_text": approval["decided_reply"],
                    "elf_name": body.elf_name.strip(),
                },
            )
        except Exception as exc:
            db.reopen_approval(case_ref)
            raise HTTPException(
                status_code=502, detail=f"Failed to notify Hatchet of decision: {exc}"
            ) from exc
        return {"ok": True, "approval": approval}

    return app
