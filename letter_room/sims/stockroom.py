"""Stockroom simulator: reserves a toy from stock, or releases it back.

Endpoints
    POST /reserve   take one unit of a SKU out of stock for a letter
    POST /release   put it back (the undo of /reserve)
plus the shared admin endpoints from utils.admin_router.

The Stockroom is the only simulator that owns stock: it starts from
catalog.json (50 of each toy in the pack) and refuses a reserve when a SKU
runs out.
"""
from fastapi import FastAPI, Header

from .utils import CallRequest, Conflict, SimConfig, SimService, admin_router, load_catalog


def create_app(config: SimConfig) -> FastAPI:
    """Build the Stockroom app with fresh state."""
    service = SimService("stockroom", do_op="reserve", undo_op="release", config=config)
    stock = load_catalog(config.catalog)  # {sku: units left}

    def apply_stock(op: str, req: CallRequest) -> None:
        """Stockroom's own commit rule: move stock, or refuse when there is none."""
        if op == "reserve":
            if stock[req.sku] < req.qty:
                raise Conflict(f"{req.sku} is out of stock")
            stock[req.sku] -= req.qty
        else:
            stock[req.sku] += req.qty

    app = FastAPI(title="Stockroom simulator")
    app.include_router(admin_router(service, extra_state=lambda: {"stock": dict(stock)}))

    @app.post("/reserve")
    async def reserve(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("reserve", req, idempotency_key, hook=apply_stock)

    @app.post("/release")
    async def release(req: CallRequest, idempotency_key: str | None = Header(default=None)):
        return await service.handle("release", req, idempotency_key, hook=apply_stock)

    return app
