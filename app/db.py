from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from app.config import database_path, database_url


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('customer', 'restaurant', 'rider', 'admin')),
    capacity INTEGER NOT NULL DEFAULT 1 CHECK (capacity > 0),
    lat REAL,
    lng REAL,
    last_seen_at REAL,
    email TEXT UNIQUE,
    password_hash TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_rider_location
    ON users(role, lat, last_seen_at);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES users(id),
    restaurant_id TEXT NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK (
        status IN ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED', 'CANCELLED')
    ),
    payment_status TEXT NOT NULL CHECK (payment_status IN ('PENDING', 'PAID')),
    total_cents INTEGER NOT NULL CHECK (total_cents >= 0),
    items_json TEXT NOT NULL,
    delivery_lat REAL,
    delivery_lng REAL,
    assigned_rider_id TEXT REFERENCES users(id),
    created_at REAL NOT NULL,
    accepted_at REAL,
    ready_at REAL,
    picked_up_at REAL,
    delivered_at REAL,
    cancelled_at REAL
);
CREATE INDEX IF NOT EXISTS idx_orders_customer_created
    ON orders(customer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_rider_status
    ON orders(assigned_rider_id, status);
CREATE TABLE IF NOT EXISTS idempotency_records (
    customer_id TEXT NOT NULL REFERENCES users(id),
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    order_id TEXT NOT NULL REFERENCES orders(id),
    created_at REAL NOT NULL,
    PRIMARY KEY (customer_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
    order_id TEXT PRIMARY KEY REFERENCES orders(id),
    available_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    published_at REAL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_jobs_due ON dispatch_jobs(available_at);
CREATE TABLE IF NOT EXISTS offers (
    id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL REFERENCES orders(id),
    rider_id TEXT NOT NULL REFERENCES users(id),
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'ACCEPTED', 'EXPIRED', 'CANCELLED')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    accepted_at REAL
);
CREATE INDEX IF NOT EXISTS idx_offers_order_status ON offers(order_id, status, expires_at);
CREATE INDEX IF NOT EXISTS idx_offers_rider_status ON offers(rider_id, status, expires_at);
CREATE TABLE IF NOT EXISTS payment_events (
    id TEXT PRIMARY KEY,
    body_hash TEXT NOT NULL,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tracking_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(id),
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracking_order_id ON tracking_events(order_id, id);
"""

POSTGRES_SCHEMA = re.sub(r"\bREAL\b", "DOUBLE PRECISION", SCHEMA).replace(
    "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY"
)


class DatabaseConnection:
    def __init__(self, raw: Any, dialect: str):
        self.raw = raw
        self.dialect = dialect

    @property
    def is_postgres(self) -> bool:
        return self.dialect == "postgres"

    def execute(self, statement: str, parameters: Sequence[Any] = ()):
        if self.is_postgres:
            statement = statement.replace("?", "%s")
        return self.raw.execute(statement, parameters)

    def close(self) -> None:
        self.raw.close()

    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()


def acquire_dispatch_lock(connection: DatabaseConnection) -> None:
    if connection.is_postgres:
        connection.execute("SELECT pg_advisory_xact_lock(17009, 1)")


def acquire_idempotency_lock(
    connection: DatabaseConnection, customer_id: str, key: str
) -> None:
    if connection.is_postgres:
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(?, 0))",
            (f"{customer_id}:{key}",),
        )


def connect(path: str | None = None) -> DatabaseConnection:
    target_url = database_url()
    if path is None and target_url:
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(target_url, autocommit=True, row_factory=dict_row)
        return DatabaseConnection(raw, "postgres")
    if path is None and os.getenv("VERCEL") == "1":
        raise RuntimeError(
            "Set TOMATO_DATABASE_URL, DATABASE_URL, or POSTGRES_URL for Vercel."
        )

    target = path or database_path()
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(
        target,
        timeout=15,
        isolation_level=None,
        check_same_thread=False,
    )
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    raw.execute("PRAGMA busy_timeout = 15000")
    return DatabaseConnection(raw, "sqlite")


def initialize_database(path: str | None = None) -> None:
    connection = connect(path)
    try:
        if connection.is_postgres:
            with connection.raw.transaction():
                for statement in POSTGRES_SCHEMA.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(
                    "ALTER TABLE dispatch_jobs ADD COLUMN IF NOT EXISTS published_at DOUBLE PRECISION"
                )
        else:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.raw.executescript(SCHEMA)
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(dispatch_jobs)").fetchall()
            }
            if "published_at" not in columns:
                connection.execute(
                    "ALTER TABLE dispatch_jobs ADD COLUMN published_at REAL"
                )
    finally:
        connection.close()


@contextmanager
def transaction(
    connection: DatabaseConnection, mode: str = "IMMEDIATE"
) -> Iterator[DatabaseConnection]:
    if connection.is_postgres:
        with connection.raw.transaction():
            yield connection
        return

    connection.execute(f"BEGIN {mode}")
    try:
        yield connection
    except BaseException:
        connection.rollback()
        raise
    else:
        connection.commit()


def json_object(value: str) -> dict[str, Any]:
    decoded = json.loads(value)
    if not isinstance(decoded, dict):
        raise ValueError("Expected a JSON object")
    return decoded


def record_tracking_event(
    connection: DatabaseConnection,
    order_id: str,
    event_type: str,
    payload: dict[str, Any],
    created_at: float,
) -> None:
    connection.execute(
        """INSERT INTO tracking_events (order_id, event_type, payload_json, created_at)
           VALUES (?, ?, ?, ?)""",
        (order_id, event_type, json.dumps(payload, separators=(",", ":")), created_at),
    )
