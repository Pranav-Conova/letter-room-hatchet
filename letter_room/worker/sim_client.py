"""Async HTTP client for Stockroom, Workshop, and Sleigh simulators."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Literal

import httpx
from hatchet_sdk import NonRetryableError

ServiceName = Literal["stockroom", "workshop", "sleigh"]


class TransientSimError(Exception):
    """Retryable failure: timeout, transport error, HTTP 429, or 5xx."""


class PermanentSimError(NonRetryableError):
    """Non-retryable failure: HTTP 400, 409 Conflict, or 422 validation error."""


@dataclass(frozen=True)
class SimEndpoints:
    """Base URLs for the three simulator services."""

    stockroom: str = "http://127.0.0.1:8101"
    workshop: str = "http://127.0.0.1:8102"
    sleigh: str = "http://127.0.0.1:8103"

    @classmethod
    def from_env(cls) -> SimEndpoints:
        return cls(
            stockroom=os.getenv("STOCKROOM_URL", "http://127.0.0.1:8101").rstrip("/"),
            workshop=os.getenv("WORKSHOP_URL", "http://127.0.0.1:8102").rstrip("/"),
            sleigh=os.getenv("SLEIGH_URL", "http://127.0.0.1:8103").rstrip("/"),
        )

    def url_for(self, service: ServiceName) -> str:
        return getattr(self, service)


class SimClient:
    """Stateless async HTTP client living inside the Hatchet worker process.

    Every call sends an Idempotency-Key and enforces a request timeout shorter
    than SimConfig.timeout_hold (6 s default) so held responses fail cleanly.
    """

    def __init__(
        self,
        endpoints: SimEndpoints | None = None,
        *,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.endpoints = endpoints or SimEndpoints.from_env()
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else float(os.getenv("SIM_CALL_TIMEOUT", "4.0"))
        )
        self._client = httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> SimClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def call(
        self,
        service: ServiceName,
        op: str,
        case_ref: str,
        sku: str,
        *,
        idempotency_key: str | None = None,
    ) -> dict:
        """Call a simulator effect or undo endpoint and return its result dict."""
        url = f"{self.endpoints.url_for(service)}/{op}"
        key = idempotency_key or f"{case_ref}:{op}"
        try:
            response = await self._client.post(
                url,
                json={"case_ref": case_ref, "sku": sku, "qty": 1},
                headers={"Idempotency-Key": key},
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientSimError(f"{service}/{op} transport/timeout failure: {exc}") from exc

        if response.status_code == 200:
            data = response.json()
            if data.get("kill") is True:
                # Simulator contract: kill_worker_after_commit asks the worker process to exit.
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(1)
            return data["result"]

        if response.status_code == 429 or response.status_code >= 500:
            raise TransientSimError(
                f"{service}/{op} transient HTTP {response.status_code}: {response.text}"
            )

        raise PermanentSimError(
            f"{service}/{op} permanent HTTP {response.status_code}: {response.text}"
        )

    async def get_active_sku(self, service: ServiceName, case_ref: str) -> str | None:
        """Query GET /state on a simulator to see if case_ref holds an active effect."""
        url = f"{self.endpoints.url_for(service)}/state"
        try:
            response = await self._client.get(url)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise TransientSimError(f"{service}/state query failed: {exc}") from exc
        state = response.json()
        return state.get("active", {}).get(case_ref)
