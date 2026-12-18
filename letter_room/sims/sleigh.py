"""Sleigh simulator: books a toy onto the sleigh, or cancels the booking.

Endpoints
    POST /book     book one delivery for a letter
    POST /cancel   cancel that booking (the undo of /book)
plus the shared admin endpoints from utils.admin_router.

"The Sleigh office takes only a few bookings a minute": set
SimConfig.sleigh_per_minute to turn on an ambient rate limit (HTTP 429).
It is off by default so the flag pack only sees its scheduled faults.
"""
from fastapi import FastAPI, Header

from .utils import CallRequest, SimConfig, SimService, admin_router


def create_app(config: SimConfig) -> FastAPI:
    """Build the Sleigh app with fresh state."""
    service = SimService("sleigh", do_op="book", undo_op="cancel", config=config,
                         rate_limit_per_minute=config.sleigh_per_minute)

    app = FastAPI(title="Sleigh simulator")
    app.include_router(admin_router(service))

    @app.post("/book")
    async def book(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("book", req, idempotency_key)

    @app.post("/cancel")
    async def cancel(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("cancel", req, idempotency_key)

    return app
