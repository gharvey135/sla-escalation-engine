"""SQLite storage. One connection per thread, WAL mode, and every write inside
BEGIN IMMEDIATE so two workers serialise on the write lock instead of racing."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id            TEXT PRIMARY KEY,
    state         TEXT NOT NULL,              -- rules.TicketState as JSON
    status        TEXT NOT NULL,
    next_check_at TEXT,                       -- when a worker should next evaluate the ladder
    arrived_late  INTEGER NOT NULL DEFAULT 0, -- already past the warn threshold when ingested
    ingested_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_next_check ON tickets(next_check_at);

CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,             -- duplicate deliveries of an event are ignored
    ticket_id   TEXT NOT NULL,
    type        TEXT NOT NULL,
    at          TEXT NOT NULL,                -- timestamp as sent
    applied_at  TEXT,                         -- timestamp used after skew/out-of-order clamping
    received_at TEXT NOT NULL,
    outcome     TEXT NOT NULL,                -- applied | rejected
    fields      TEXT NOT NULL                 -- priority/tier/team/assignee as sent, for re-sequencing
);

-- One row per rung per clock per ticket. The UNIQUE constraint is what makes
-- re-runs, resumed workers and concurrent workers unable to escalate twice.
CREATE TABLE IF NOT EXISTS escalations (
    id              INTEGER PRIMARY KEY,
    ticket_id       TEXT NOT NULL,
    clock           TEXT NOT NULL,
    level           TEXT NOT NULL,
    status          TEXT NOT NULL,            -- notified | suppressed
    crossed_at      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    created_by      TEXT NOT NULL,
    acknowledged_at TEXT,
    acknowledged_by TEXT,
    UNIQUE (ticket_id, clock, level)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id               INTEGER PRIMARY KEY,
    escalation_id    INTEGER NOT NULL REFERENCES escalations(id),
    role             TEXT NOT NULL,
    recipient        TEXT NOT NULL,
    channel          TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL UNIQUE,
    payload          TEXT NOT NULL,
    status           TEXT NOT NULL,           -- pending | sending | sent | dead
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  TEXT NOT NULL,
    lease_expires_at TEXT,
    claimed_by       TEXT,
    last_error       TEXT,
    sent_at          TEXT
);
CREATE INDEX IF NOT EXISTS deliveries_ready ON deliveries(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS dead_letters (
    id          INTEGER PRIMARY KEY,
    delivery_id INTEGER NOT NULL UNIQUE REFERENCES deliveries(id),
    failed_at   TEXT NOT NULL,
    attempts    INTEGER NOT NULL,
    error       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exceptions (
    id        INTEGER PRIMARY KEY,
    ticket_id TEXT,
    event_id  TEXT,
    kind      TEXT NOT NULL,
    detail    TEXT NOT NULL,
    at        TEXT NOT NULL
);
"""


def ts(value: datetime | None) -> str | None:
    """Canonical UTC text form; lexical order equals time order."""
    if value is None:
        return None
    return value.astimezone(UTC).replace(microsecond=0).isoformat()


def parse_ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path == ":memory:":
            raise ValueError("use a file path; each thread opens its own connection")
        self._local = threading.local()
        self.conn().executescript(SCHEMA)

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
