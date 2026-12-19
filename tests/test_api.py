"""Tests for The Elf's Desk FastAPI routes using an in-memory store fake."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from letter_room.api.app import create_app
from letter_room.catalog import load_catalog
from letter_room.db.store import ApprovalConflictError, DuplicateLetterError

PACK = Path(__file__).resolve().parents[1] / "take_home_pack" / "flag_pack"


class FakeStore:
    def __init__(self) -> None:
        self.letters: dict[str, dict[str, Any]] = {}
        self.steps: dict[str, list[dict[str, Any]]] = {}
        self.tool_calls: dict[str, list[dict[str, Any]]] = {}
        self.approvals: dict[str, dict[str, Any]] = {}

    def create_letter(self, *, case_ref: str, child: str, body: str, workflow_run_id=None):
        if case_ref in self.letters:
            raise DuplicateLetterError(f"Letter {case_ref!r} already exists")
        row = {
            "case_ref": case_ref,
            "child": child,
            "body": body,
            "status": "queued",
            "decision": None,
            "sku": None,
            "request_summary": None,
            "reason": None,
            "confidence": None,
            "candidates": [],
            "letter_text": None,
            "outcome": None,
            "workflow_run_id": workflow_run_id,
            "status_message": "Queued",
            "created_at": "2026-12-18T10:00:00+00:00",
            "updated_at": "2026-12-18T10:00:00+00:00",
        }
        self.letters[case_ref] = row
        self.steps[case_ref] = []
        self.tool_calls[case_ref] = []
        return dict(row)

    def set_workflow_run_id(self, case_ref: str, workflow_run_id: str) -> None:
        self.letters[case_ref]["workflow_run_id"] = workflow_run_id

    def delete_letter(self, case_ref: str) -> None:
        self.letters.pop(case_ref, None)
        self.steps.pop(case_ref, None)
        self.tool_calls.pop(case_ref, None)

    def list_letters(self, view: str = "needs-you", query: str | None = None):
        rows = list(self.letters.values())
        if view == "needs-you":
            rows = [r for r in rows if r["status"] == "needs_elf"]
        elif view == "in-progress":
            rows = [r for r in rows if r["status"] in {"queued", "reading", "in_progress"}]
        elif view == "done":
            rows = [r for r in rows if r["status"] in {"booked", "refused", "expired"}]
        if query:
            q = query.lower()
            rows = [r for r in rows if q in r["case_ref"].lower() or q in r["child"].lower()]
        return rows

    def letter_counts(self) -> dict[str, int]:
        rows = list(self.letters.values())
        return {
            "needs-you": sum(r["status"] == "needs_elf" for r in rows),
            "in-progress": sum(r["status"] in {"queued", "reading", "in_progress"} for r in rows),
            "done": sum(r["status"] in {"booked", "refused", "expired"} for r in rows),
            "all": len(rows),
        }

    def get_letter_detail(self, case_ref: str):
        if case_ref not in self.letters:
            return None
        return {
            "letter": self.letters[case_ref],
            "steps": self.steps.get(case_ref, []),
            "tool_calls": self.tool_calls.get(case_ref, []),
            "approval": self.approvals.get(case_ref),
        }

    def flow_snapshot(self, limit: int = 30):
        refs = list(self.letters)[-limit:]
        return {
            "letters": [self.letters[r] for r in refs],
            "steps": [s for r in refs for s in self.steps.get(r, [])],
            "tool_calls": [t for r in refs for t in self.tool_calls.get(r, [])],
        }

    def list_approvals(self, status_filter: str = "open"):
        rows = list(self.approvals.values())
        if status_filter == "open":
            rows = [r for r in rows if r["status"] in {"pending", "overdue"}]
        return rows

    def get_approval_detail(self, case_ref: str):
        return self.approvals.get(case_ref)

    def approval_badge_counts(self) -> dict[str, int]:
        open_rows = [r for r in self.approvals.values() if r["status"] in {"pending", "overdue"}]
        return {
            "pending_count": len(open_rows),
            "overdue_count": sum(bool(r.get("is_overdue")) for r in open_rows),
        }

    def resolve_approval(self, case_ref: str, *, approved: bool, sku, letter_text, elf_name: str):
        ap = self.approvals.get(case_ref)
        if not ap or ap["status"] not in {"pending", "overdue"}:
            raise ApprovalConflictError("already decided")
        ap["status"] = "approved" if approved else "refused"
        ap["decided_sku"] = sku if approved else None
        ap["decided_reply"] = letter_text or ap["proposed_reply"]
        ap["decided_by"] = elf_name
        self.letters[case_ref]["status"] = "in_progress"
        return dict(ap)

    def reopen_approval(self, case_ref: str) -> None:
        ap = self.approvals.get(case_ref)
        if ap and ap["status"] in {"approved", "refused"}:
            ap["status"] = "pending"
            ap["decided_sku"] = None
            ap["decided_reply"] = None
            ap["decided_by"] = None
        if case_ref in self.letters:
            self.letters[case_ref]["status"] = "needs_elf"


@dataclass
class _FakeRunMeta:
    id: str = "wf-run-123"


@dataclass
class _FakeRun:
    metadata: _FakeRunMeta = field(default_factory=_FakeRunMeta)


@dataclass
class _FakeRunDetails:
    run: _FakeRun = field(default_factory=_FakeRun)


class _FakeRuns:
    def __init__(self) -> None:
        self.created: list[tuple[str, dict[str, Any]]] = []

    async def aio_create(self, workflow_name: str, payload: dict[str, Any]):
        self.created.append((workflow_name, payload))
        return _FakeRunDetails()


class _FakeEvents:
    def __init__(self) -> None:
        self.pushed: list[tuple[str, dict[str, Any]]] = []

    async def aio_push(self, event_key: str, payload: dict[str, Any]):
        self.pushed.append((event_key, payload))


class FakeHatchet:
    def __init__(self) -> None:
        self.runs = _FakeRuns()
        self.events = _FakeEvents()


def test_submit_letter_list_and_detail_endpoints():
    store = FakeStore()
    hatchet = FakeHatchet()
    app = create_app(store=store, hatchet=hatchet, catalog=load_catalog(PACK / "catalog.json"))

    with TestClient(app) as client:
        r = client.post(
            "/api/letters",
            json={"case_ref": "LR-TEST", "child": "Maya", "body": "A blue kite please!"},
        )
        assert r.status_code == 201
        assert r.json()["workflow_run_id"] == "wf-run-123"
        assert hatchet.runs.created[0][0] == "letter-room"

        # Duplicate case_ref -> 409
        dup = client.post(
            "/api/letters",
            json={"case_ref": "LR-TEST", "child": "Maya", "body": "Again"},
        )
        assert dup.status_code == 409

        # View filtering
        assert len(client.get("/api/letters?view=in-progress").json()["letters"]) == 1
        assert len(client.get("/api/letters?view=needs-you").json()["letters"]) == 0

        # Detail
        detail = client.get("/api/letters/LR-TEST")
        assert detail.status_code == 200
        assert detail.json()["letter"]["child"] == "Maya"


def test_approval_decision_validates_sku_pushes_event_and_prevents_double_decide():
    store = FakeStore()
    hatchet = FakeHatchet()
    store.create_letter(case_ref="LR-ELF", child="Sam", body="Kite or skates")
    store.letters["LR-ELF"]["status"] = "needs_elf"
    store.approvals["LR-ELF"] = {
        "case_ref": "LR-ELF",
        "child": "Sam",
        "body": "Kite or skates",
        "status": "pending",
        "is_overdue": False,
        "request_summary": "Two items",
        "reason": "Choose one",
        "candidates": ["KITE-BLUE", "SKATES"],
        "proposed_sku": None,
        "proposed_reply": "Dear Sam, happy holidays!",
        "created_at": "2026-12-18T10:00:00+00:00",
        "overdue_at": "2026-12-18T14:00:00+00:00",
    }

    app = create_app(store=store, hatchet=hatchet, catalog=load_catalog(PACK / "catalog.json"))
    with TestClient(app) as client:
        # Approving with invalid SKU -> 422
        bad = client.post(
            "/api/approvals/LR-ELF/decision",
            json={"approved": True, "sku": "UNICORN"},
        )
        assert bad.status_code == 422

        # Valid approval -> 200 and pushes Hatchet event
        ok = client.post(
            "/api/approvals/LR-ELF/decision",
            json={"approved": True, "sku": "KITE-BLUE", "elf_name": "Bernard"},
        )
        assert ok.status_code == 200
        assert hatchet.events.pushed == [
            (
                "elf:decision:LR-ELF",
                {
                    "approved": True,
                    "sku": "KITE-BLUE",
                    "letter_text": "Dear Sam, happy holidays!",
                    "elf_name": "Bernard",
                },
            )
        ]

        # Second decision -> 409 Conflict
        again = client.post(
            "/api/approvals/LR-ELF/decision",
            json={"approved": False},
        )
        assert again.status_code == 409


def test_hatchet_push_failure_reopens_approval_for_retry():
    store = FakeStore()
    hatchet = FakeHatchet()
    store.create_letter(case_ref="LR-RETRY", child="Sam", body="Kite or skates")
    store.letters["LR-RETRY"]["status"] = "needs_elf"
    store.approvals["LR-RETRY"] = {
        "case_ref": "LR-RETRY",
        "child": "Sam",
        "body": "Kite or skates",
        "status": "pending",
        "is_overdue": False,
        "request_summary": "Two items",
        "reason": "Choose one",
        "candidates": ["KITE-BLUE"],
        "proposed_sku": "KITE-BLUE",
        "proposed_reply": "Dear Sam, happy holidays!",
        "created_at": "2026-12-18T10:00:00+00:00",
        "overdue_at": "2026-12-18T14:00:00+00:00",
    }

    async def boom(*args, **kwargs):
        raise RuntimeError("hatchet down")

    original_push = hatchet.events.aio_push
    hatchet.events.aio_push = boom  # type: ignore[method-assign]

    app = create_app(store=store, hatchet=hatchet, catalog=load_catalog(PACK / "catalog.json"))
    with TestClient(app) as client:
        failed = client.post(
            "/api/approvals/LR-RETRY/decision",
            json={"approved": True, "sku": "KITE-BLUE"},
        )
        assert failed.status_code == 502
        assert store.approvals["LR-RETRY"]["status"] == "pending"
        assert store.letters["LR-RETRY"]["status"] == "needs_elf"

        # Retrying once Hatchet recovers succeeds cleanly
        hatchet.events.aio_push = original_push  # type: ignore[method-assign]
        recovered = client.post(
            "/api/approvals/LR-RETRY/decision",
            json={"approved": True, "sku": "KITE-BLUE"},
        )
        assert recovered.status_code == 200
        assert store.approvals["LR-RETRY"]["status"] == "approved"


def test_flow_snapshot_returns_letters_steps_and_tool_calls():
    store = FakeStore()
    store.create_letter(case_ref="NP-1", child="Ada", body="A red bicycle please")
    store.steps["NP-1"].append({"case_ref": "NP-1", "step_name": "reserve", "step_order": 3, "status": "running"})
    store.tool_calls["NP-1"].append({"case_ref": "NP-1", "service": "stockroom", "op": "reserve", "status": "done"})
    app = create_app(store=store, hatchet=object(), catalog=load_catalog(PACK / "catalog.json"))
    with TestClient(app) as client:
        resp = client.get("/api/flow")
    assert resp.status_code == 200
    data = resp.json()
    assert [l["case_ref"] for l in data["letters"]] == ["NP-1"]
    assert data["steps"][0]["step_name"] == "reserve"
    assert data["tool_calls"][0]["service"] == "stockroom"
