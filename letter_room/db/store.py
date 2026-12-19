"""Postgres read-model store for the worker (upserts) and Elf's desk API (queries)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from letter_room.db.schema import STEP_ORDER, ensure_schema, get_app_database_url
from letter_room.reader.models import Reading

IN_FLIGHT_STATUSES = ("queued", "reading", "in_progress")
DONE_STATUSES = ("booked", "refused", "expired")
BASE_STEPS = ("read", "elf_gate", "reserve", "build", "book", "finish")


class DuplicateLetterError(Exception):
    """Raised when inserting a case_ref that already exists."""


class ApprovalConflictError(Exception):
    """Raised when an approval has already been decided or expired."""


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    """Convert datetime fields to ISO strings for clean JSON/SSE output."""
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


class LetterRoomStore:
    """Thin, synchronous Postgres store using idempotent upserts keyed on case_ref."""

    def __init__(self, dsn: str | None = None) -> None:
        self.dsn = get_app_database_url(dsn)

    def init_schema(self) -> None:
        ensure_schema(self.dsn)

    def _connect(self) -> psycopg.Connection[dict[str, Any]]:
        return psycopg.connect(self.dsn, row_factory=dict_row, autocommit=True)

    # ----- letter creation & lifecycle -----

    def create_letter(
        self,
        *,
        case_ref: str,
        child: str,
        body: str,
        workflow_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Insert a new letter from the API; raise DuplicateLetterError on conflict."""
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                """
                INSERT INTO letters (case_ref, child, body, status, workflow_run_id, status_message)
                VALUES (%s, %s, %s, 'queued', %s, 'Queued for the Letter Room.')
                ON CONFLICT (case_ref) DO NOTHING
                RETURNING *
                """,
                (case_ref, child, body, workflow_run_id),
            ).fetchone()
            if row is None:
                raise DuplicateLetterError(f"Letter {case_ref!r} already exists")
            self._seed_steps(conn, case_ref)
            return _serialize_row(row)

    def delete_letter(self, case_ref: str) -> None:
        """Remove a queued letter if dispatching the workflow failed."""
        with self._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM letters WHERE case_ref = %s", (case_ref,))

    def clear_all(self) -> None:
        """Delete every letter, step, tool call and approval (the desk starts empty).

        Only the desk's read model: Hatchet's own database is not touched.
        """
        with self._connect() as conn:
            conn.execute("TRUNCATE letters, steps, tool_calls, approvals")

    def ensure_letter_seeded(
        self,
        *,
        case_ref: str,
        child: str,
        body: str,
        workflow_run_id: str | None = None,
    ) -> None:
        """Idempotently ensure a letter and its base step rows exist (for CLI triggers)."""
        with self._connect() as conn, conn.transaction():
            conn.execute(
                """
                INSERT INTO letters (case_ref, child, body, status, workflow_run_id, status_message)
                VALUES (%s, %s, %s, 'reading', %s, 'Reading your letter...')
                ON CONFLICT (case_ref) DO UPDATE
                SET workflow_run_id = COALESCE(letters.workflow_run_id, EXCLUDED.workflow_run_id),
                    updated_at = NOW()
                """,
                (case_ref, child, body, workflow_run_id),
            )
            self._seed_steps(conn, case_ref)

    def _seed_steps(self, conn: psycopg.Connection[dict[str, Any]], case_ref: str) -> None:
        for step_name in BASE_STEPS:
            conn.execute(
                """
                INSERT INTO steps (case_ref, step_name, step_order, status)
                VALUES (%s, %s, %s, 'pending')
                ON CONFLICT (case_ref, step_name) DO NOTHING
                """,
                (case_ref, step_name, STEP_ORDER[step_name]),
            )

    def set_workflow_run_id(self, case_ref: str, workflow_run_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE letters SET workflow_run_id = %s, updated_at = NOW() WHERE case_ref = %s",
                (workflow_run_id, case_ref),
            )

    def record_reading(self, case_ref: str, reading: Reading) -> None:
        next_status = "needs_elf" if reading.decision == "ask_elf" else "in_progress"
        status_msg = (
            "Waiting for your decision"
            if reading.decision == "ask_elf"
            else (
                f"Preparing {reading.sku}"
                if reading.decision == "grant"
                else "Preparing a kind refusal reply"
            )
        )
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE letters
                SET decision = %s,
                    sku = %s,
                    request_summary = %s,
                    reason = %s,
                    confidence = %s,
                    candidates = %s,
                    letter_text = %s,
                    status = %s,
                    status_message = %s,
                    updated_at = NOW()
                WHERE case_ref = %s
                """,
                (
                    reading.decision,
                    reading.sku,
                    reading.request_summary,
                    reading.reason,
                    reading.confidence,
                    Jsonb(reading.candidates),
                    reading.letter_text,
                    next_status,
                    status_msg,
                    case_ref,
                ),
            )

    def update_letter_status(
        self,
        case_ref: str,
        status: str,
        *,
        status_message: str | None = None,
        outcome: str | None = None,
        sku: str | None = None,
        letter_text: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE letters
                SET status = %s,
                    status_message = COALESCE(%s, status_message),
                    outcome = COALESCE(%s, outcome),
                    sku = COALESCE(%s, sku),
                    letter_text = COALESCE(%s, letter_text),
                    updated_at = NOW()
                WHERE case_ref = %s
                """,
                (status, status_message, outcome, sku, letter_text, case_ref),
            )

    # ----- steps & tool_calls -----

    def upsert_step(
        self,
        case_ref: str,
        step_name: str,
        status: str,
        *,
        attempt: int = 1,
        detail: str | None = None,
        started: bool = False,
        finished: bool = False,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO steps (
                    case_ref, step_name, step_order, status, attempt, detail, started_at, finished_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s THEN NOW() ELSE NULL END,
                    CASE WHEN %s THEN NOW() ELSE NULL END
                )
                ON CONFLICT (case_ref, step_name) DO UPDATE
                SET status = EXCLUDED.status,
                    attempt = GREATEST(steps.attempt, EXCLUDED.attempt),
                    detail = COALESCE(EXCLUDED.detail, steps.detail),
                    started_at = COALESCE(steps.started_at, EXCLUDED.started_at),
                    finished_at = CASE WHEN %s THEN NOW() ELSE steps.finished_at END,
                    updated_at = NOW()
                """,
                (
                    case_ref,
                    step_name,
                    STEP_ORDER.get(step_name, 99),
                    status,
                    attempt,
                    detail,
                    started,
                    finished,
                    finished,
                ),
            )

    def upsert_tool_call(
        self,
        case_ref: str,
        service: str,
        op: str,
        *,
        sku: str,
        idempotency_key: str,
        status: str,
        attempt: int = 1,
        replayed: bool = False,
        duration_ms: int | None = None,
        last_error: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tool_calls (
                    case_ref, service, op, sku, idempotency_key, status,
                    attempt, replayed, duration_ms, last_error
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (case_ref, service, op) DO UPDATE
                SET status = EXCLUDED.status,
                    attempt = GREATEST(tool_calls.attempt, EXCLUDED.attempt),
                    replayed = tool_calls.replayed OR EXCLUDED.replayed,
                    duration_ms = COALESCE(EXCLUDED.duration_ms, tool_calls.duration_ms),
                    last_error = CASE
                        WHEN EXCLUDED.status = 'done' THEN tool_calls.last_error
                        ELSE COALESCE(EXCLUDED.last_error, tool_calls.last_error)
                    END,
                    updated_at = NOW()
                """,
                (
                    case_ref,
                    service,
                    op,
                    sku,
                    idempotency_key,
                    status,
                    attempt,
                    replayed,
                    duration_ms,
                    last_error,
                ),
            )

    # ----- approvals -----

    def open_approval(
        self,
        case_ref: str,
        *,
        request_summary: str,
        reason: str,
        candidates: list[str],
        proposed_sku: str | None,
        proposed_reply: str,
        overdue_after: timedelta = timedelta(hours=4),
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    case_ref, status, request_summary, reason, candidates,
                    proposed_sku, proposed_reply, overdue_at
                )
                VALUES (%s, 'pending', %s, %s, %s, %s, %s, NOW() + %s)
                ON CONFLICT (case_ref) DO NOTHING
                """,
                (
                    case_ref,
                    request_summary,
                    reason,
                    Jsonb(candidates),
                    proposed_sku,
                    proposed_reply,
                    overdue_after,
                ),
            )

    def resolve_approval(
        self,
        case_ref: str,
        *,
        approved: bool,
        sku: str | None,
        letter_text: str | None,
        elf_name: str = "Elf on Duty",
    ) -> dict[str, Any]:
        new_approval_status = "approved" if approved else "refused"
        chosen_sku = sku if approved else None
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                """
                UPDATE approvals
                SET status = %s,
                    decided_sku = %s,
                    decided_reply = COALESCE(%s, proposed_reply),
                    decided_by = %s,
                    decided_at = NOW()
                WHERE case_ref = %s AND status IN ('pending', 'overdue')
                RETURNING *
                """,
                (new_approval_status, chosen_sku, letter_text, elf_name, case_ref),
            ).fetchone()
            if row is None:
                raise ApprovalConflictError(
                    f"Approval for {case_ref!r} is missing or already decided"
                )
            conn.execute(
                """
                UPDATE letters
                SET status = 'in_progress',
                    sku = %s,
                    letter_text = COALESCE(%s, letter_text),
                    status_message = %s,
                    updated_at = NOW()
                WHERE case_ref = %s
                """,
                (
                    chosen_sku,
                    letter_text,
                    f"Approved ({chosen_sku}) by {elf_name}" if approved else f"Refused by {elf_name}",
                    case_ref,
                ),
            )
            return _serialize_row(row)

    def reopen_approval(self, case_ref: str) -> None:
        """Restore an approval to pending if pushing the Hatchet resume event failed."""
        with self._connect() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE approvals
                SET status = 'pending',
                    decided_sku = NULL,
                    decided_reply = NULL,
                    decided_by = NULL,
                    decided_at = NULL
                WHERE case_ref = %s AND status IN ('approved', 'refused')
                """,
                (case_ref,),
            )
            conn.execute(
                """
                UPDATE letters
                SET status = 'needs_elf',
                    sku = NULL,
                    status_message = 'Waiting for your decision',
                    updated_at = NOW()
                WHERE case_ref = %s
                """,
                (case_ref,),
            )

    def expire_approval(self, case_ref: str, letter_text: str) -> None:
        with self._connect() as conn, conn.transaction():
            conn.execute(
                """
                UPDATE approvals
                SET status = 'expired',
                    decided_reply = %s,
                    decided_by = 'timeout',
                    decided_at = NOW()
                WHERE case_ref = %s AND status IN ('pending', 'overdue')
                """,
                (letter_text, case_ref),
            )
            conn.execute(
                """
                UPDATE letters
                SET status = 'expired',
                    outcome = 'refused',
                    sku = NULL,
                    letter_text = %s,
                    status_message = 'Expired after 24 hours without an Elf decision.',
                    updated_at = NOW()
                WHERE case_ref = %s
                """,
                (letter_text, case_ref),
            )

    # ----- read queries for API & SSE -----

    def list_letters(self, view: str = "needs-you", query: str | None = None) -> list[dict[str, Any]]:
        where_parts: list[str] = []
        params: list[Any] = []

        if view == "needs-you":
            where_parts.append("status = 'needs_elf'")
        elif view == "in-progress":
            where_parts.append("status = ANY(%s)")
            params.append(list(IN_FLIGHT_STATUSES))
        elif view == "done":
            where_parts.append("status = ANY(%s)")
            params.append(list(DONE_STATUSES))

        if query and query.strip():
            like = f"%{query.strip()}%"
            where_parts.append("(case_ref ILIKE %s OR child ILIKE %s OR body ILIKE %s)")
            params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        sql_query = f"""
            SELECT * FROM letters
            {where_sql}
            ORDER BY
                CASE WHEN status = 'needs_elf' THEN 0
                     WHEN status IN ('queued', 'reading', 'in_progress') THEN 1
                     ELSE 2 END,
                updated_at DESC
        """
        with self._connect() as conn:
            rows = conn.execute(sql_query, params).fetchall()
            return [_serialize_row(r) for r in rows]

    def letter_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'needs_elf') AS needs_you,
                    COUNT(*) FILTER (WHERE status IN ('queued', 'reading', 'in_progress')) AS in_progress,
                    COUNT(*) FILTER (WHERE status IN ('booked', 'refused', 'expired')) AS done,
                    COUNT(*) AS all_count
                FROM letters
                """
            ).fetchone()
            assert row is not None
            return {
                "needs-you": int(row["needs_you"]),
                "in-progress": int(row["in_progress"]),
                "done": int(row["done"]),
                "all": int(row["all_count"]),
            }

    def flow_snapshot(self, limit: int = 30) -> dict[str, Any]:
        """Recent letters with all their steps and tool calls, for the desk's Flow view.

        One consistent read (REPEATABLE READ) so a letter's steps and tool calls
        always match its status in the same snapshot.
        """
        with self._connect() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            # Newest `limit` letters, returned oldest first so colours stay stable.
            letters = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM letters ORDER BY created_at DESC LIMIT %s
                ) recent ORDER BY created_at ASC, case_ref ASC
                """,
                (limit,),
            ).fetchall()
            refs = [row["case_ref"] for row in letters]
            steps = conn.execute(
                "SELECT * FROM steps WHERE case_ref = ANY(%s) ORDER BY case_ref, step_order",
                (refs,),
            ).fetchall()
            tool_calls = conn.execute(
                "SELECT * FROM tool_calls WHERE case_ref = ANY(%s) ORDER BY started_at",
                (refs,),
            ).fetchall()
        return {
            "letters": [_serialize_row(r) for r in letters],
            "steps": [_serialize_row(r) for r in steps],
            "tool_calls": [_serialize_row(r) for r in tool_calls],
        }

    def get_letter_detail(self, case_ref: str) -> dict[str, Any] | None:
        with self._connect() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            letter = conn.execute(
                "SELECT * FROM letters WHERE case_ref = %s",
                (case_ref,),
            ).fetchone()
            if letter is None:
                return None
            steps = conn.execute(
                "SELECT * FROM steps WHERE case_ref = %s ORDER BY step_order ASC",
                (case_ref,),
            ).fetchall()
            tool_calls = conn.execute(
                "SELECT * FROM tool_calls WHERE case_ref = %s ORDER BY started_at ASC",
                (case_ref,),
            ).fetchall()
            approval = conn.execute(
                """
                SELECT *, (status = 'pending' AND overdue_at <= NOW()) AS is_overdue
                FROM approvals
                WHERE case_ref = %s
                """,
                (case_ref,),
            ).fetchone()
            return {
                "letter": _serialize_row(letter),
                "steps": [_serialize_row(s) for s in steps],
                "tool_calls": [_serialize_row(tc) for tc in tool_calls],
                "approval": _serialize_row(approval) if approval else None,
            }

    def list_approvals(self, status_filter: str = "open") -> list[dict[str, Any]]:
        where_sql = {
            "open": "WHERE a.status IN ('pending', 'overdue')",
            "expired": "WHERE a.status = 'expired'",
            "decided": "WHERE a.status IN ('approved', 'refused')",
            "all": "",
        }.get(status_filter, "WHERE a.status IN ('pending', 'overdue')")

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT a.*, l.child, l.body, l.confidence,
                       (a.status IN ('pending', 'overdue') AND a.overdue_at <= NOW()) AS is_overdue
                FROM approvals a
                JOIN letters l ON l.case_ref = a.case_ref
                {where_sql}
                ORDER BY a.created_at ASC
                """
            ).fetchall()
            return [_serialize_row(r) for r in rows]

    def get_approval_detail(self, case_ref: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT a.*, l.child, l.body, l.confidence, l.status AS letter_status,
                       (a.status IN ('pending', 'overdue') AND a.overdue_at <= NOW()) AS is_overdue
                FROM approvals a
                JOIN letters l ON l.case_ref = a.case_ref
                WHERE a.case_ref = %s
                """,
                (case_ref,),
            ).fetchone()
            return _serialize_row(row) if row else None

    def approval_badge_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status IN ('pending', 'overdue')) AS pending_count,
                    COUNT(*) FILTER (WHERE status IN ('pending', 'overdue') AND overdue_at <= NOW()) AS overdue_count
                FROM approvals
                """
            ).fetchone()
            assert row is not None
            return {
                "pending_count": int(row["pending_count"]),
                "overdue_count": int(row["overdue_count"]),
            }
