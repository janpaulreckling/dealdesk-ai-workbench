"""SQLite persistence for deal state, approvals and the audit chain.

Transactions: every state change is written with BEGIN IMMEDIATE ... COMMIT, so the
state row, the approval row and the audit event(s) commit together or not at all.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    deal_id              TEXT PRIMARY KEY,
    status               TEXT NOT NULL,
    submitter_id         TEXT NOT NULL,
    terms_json           TEXT NOT NULL,
    amendments_json      TEXT NOT NULL,
    version_hash         TEXT,
    financial_tier       TEXT,
    legal_status         TEXT,
    reapproval_required  INTEGER NOT NULL DEFAULT 0,
    evaluation_json      TEXT,
    updated_at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id       TEXT NOT NULL REFERENCES deals(deal_id),
    track         TEXT NOT NULL CHECK (track IN ('FINANCIAL', 'LEGAL')),
    version_hash  TEXT NOT NULL,
    tier_or_role  TEXT NOT NULL,
    approver_id   TEXT NOT NULL,
    approved_at   TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS version_amenders (
    deal_id       TEXT NOT NULL REFERENCES deals(deal_id),
    version_hash  TEXT NOT NULL,
    actor_id      TEXT NOT NULL,
    PRIMARY KEY (deal_id, version_hash, actor_id)
);
CREATE TABLE IF NOT EXISTS audit_events (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            TEXT NOT NULL,
    event_type    TEXT NOT NULL,
    actor_id      TEXT NOT NULL,
    deal_id       TEXT,
    payload_json  TEXT NOT NULL,
    prev_hash     TEXT NOT NULL,
    event_hash    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS crm_sandbox_opportunities (
    external_id     TEXT PRIMARY KEY,
    deal_id         TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json    TEXT NOT NULL,
    payload_hash    TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
"""


def connect(path: str) -> sqlite3.Connection:
    """Open (and create if needed) the SQLite DB. Manual transaction control."""
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Atomic unit of work. Any exception rolls back state, approvals and audit rows."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
