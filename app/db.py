import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import get_settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_sqlite_path(database_url: str | None = None) -> str:
    url = database_url or get_settings().database_url
    if not url.startswith("sqlite:///"):
        raise ValueError(f"Only sqlite:/// URLs are supported right now, got: {url}")

    raw_path = url[len("sqlite:///") :]
    if raw_path == ":memory:":
        return ":memory:"

    path = Path(raw_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


@contextmanager
def get_connection(database_url: str | None = None) -> Iterator[sqlite3.Connection]:
    db_path = resolve_sqlite_path(database_url)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        if db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ndr_cases (
    shipment_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    customer_phone_masked TEXT NOT NULL,
    customer_phone_hash TEXT NOT NULL,
    preferred_language TEXT NOT NULL DEFAULT 'en',
    status TEXT NOT NULL DEFAULT 'OPEN',
    failure_reason TEXT NOT NULL,
    delivery_attempt INTEGER NOT NULL DEFAULT 1,
    current_address TEXT NOT NULL,
    rescheduled_date TEXT,
    updated_address TEXT,
    human_takeover INTEGER NOT NULL DEFAULT 0,
    assigned_operator TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id TEXT NOT NULL,
    direction TEXT NOT NULL,
    sender TEXT NOT NULL,
    language TEXT,
    content_masked TEXT NOT NULL,
    detected_intent TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (shipment_id) REFERENCES ndr_cases(shipment_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tms_writebacks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    shipment_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    response_code INTEGER,
    response_body TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (shipment_id) REFERENCES ndr_cases(shipment_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id TEXT,
    event_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_shipment_id ON messages(shipment_id);
CREATE INDEX IF NOT EXISTS idx_writebacks_shipment_id ON tms_writebacks(shipment_id);
CREATE INDEX IF NOT EXISTS idx_audit_shipment_id ON audit_events(shipment_id);
"""


def init_db(database_url: str | None = None) -> None:
    with get_connection(database_url) as conn:
        conn.executescript(SCHEMA_SQL)
