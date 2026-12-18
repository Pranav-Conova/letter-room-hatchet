"""Workshop simulator: builds a toy for a letter, or cancels the build.

Endpoints
    POST /build    build one toy for a letter
    POST /cancel   cancel that build (the undo of /build)
plus the shared admin endpoints from utils.admin_router.

The Workshop has no stock of its own; everything it needs is the shared call
flow in utils.SimService.
"""
from fastapi import FastAPI, Header

from .utils import CallRequest, SimConfig, SimService, admin_router


def create_app(config: SimConfig) -> FastAPI:
    """Build the Workshop app with fresh state."""
    service = SimService("workshop", do_op="build", undo_op="cancel", config=config)

    app = FastAPI(title="Workshop simulator")
    app.include_router(admin_router(service))

    @app.post("/build")
    async def build(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("build", req, idempotency_key)

    @app.post("/cancel")
    async def cancel(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("cancel", req, idempotency_key)

    return app
