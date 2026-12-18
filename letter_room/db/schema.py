"""Postgres schema bootstrap for The Letter Room read model (`letterroom` database)."""
from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

import psycopg
from psycopg import sql

DEFAULT_APP_DATABASE_URL = (
    "postgresql://hatchet:hatchet@127.0.0.1:5432/letterroom?sslmode=disable"
)

STEP_ORDER: dict[str, int] = {
    "read": 1,
    "elf_gate": 2,
    "reserve": 3,
    "build": 4,
    "book": 5,
    "finish": 6,
    "compensate": 7,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS letters (
    case_ref TEXT PRIMARY KEY,
    child TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    decision TEXT,
    sku TEXT,
    request_summary TEXT,
    reason TEXT,
    confidence DOUBLE PRECISION,
    candidates JSONB NOT NULL DEFAULT '[]'::jsonb,
    letter_text TEXT,
    outcome TEXT,
    workflow_run_id TEXT,
    status_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS steps (
    case_ref TEXT NOT NULL REFERENCES letters(case_ref) ON DELETE CASCADE,
    step_name TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    detail TEXT,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (case_ref, step_name)
);

CREATE TABLE IF NOT EXISTS tool_calls (
    case_ref TEXT NOT NULL REFERENCES letters(case_ref) ON DELETE CASCADE,
    service TEXT NOT NULL,
    op TEXT NOT NULL,
    sku TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    replayed BOOLEAN NOT NULL DEFAULT FALSE,
    duration_ms INTEGER,
    last_error TEXT,
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (case_ref, service, op)
);

CREATE TABLE IF NOT EXISTS approvals (
    case_ref TEXT PRIMARY KEY REFERENCES letters(case_ref) ON DELETE CASCADE,
    status TEXT NOT NULL,
    request_summary TEXT,
    reason TEXT,
    candidates JSONB NOT NULL DEFAULT '[]'::jsonb,
    proposed_sku TEXT,
    proposed_reply TEXT,
    decided_sku TEXT,
    decided_reply TEXT,
    decided_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    overdue_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_letters_status_updated ON letters (status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_approvals_status_created ON approvals (status, created_at ASC);
"""


def get_app_database_url(url: str | None = None) -> str:
    """Resolve the app database URL from argument, env var, or local default."""
    return url or os.getenv("APP_DATABASE_URL") or DEFAULT_APP_DATABASE_URL


def ensure_database_exists(dsn: str) -> None:
    """Create the target Postgres database (e.g. `letterroom`) if missing."""
    parsed = urlparse(dsn)
    db_name = parsed.path.lstrip("/")
    if not db_name:
        return
    admin_dsn = urlunparse(parsed._replace(path="/postgres"))
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (db_name,),
        ).fetchone()
        if not exists:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))


def ensure_schema(dsn: str | None = None) -> str:
    """Ensure the `letterroom` database and all four read-model tables exist."""
    resolved = get_app_database_url(dsn)
    ensure_database_exists(resolved)
    with psycopg.connect(resolved, autocommit=True) as conn:
        conn.execute(SCHEMA_SQL)
    return resolved
