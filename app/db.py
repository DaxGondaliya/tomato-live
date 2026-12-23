from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.config import database_path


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
    last_error TEXT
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


def connect(path: str | None = None) -> sqlite3.Connection:
    target = path or database_path()
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(
        target,
        timeout=15,
        isolation_level=None,
        check_same_thread=False,
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def initialize_database(path: str | None = None) -> None:
    connection = connect(path)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(SCHEMA)
    finally:
        connection.close()


@contextmanager
def transaction(
    connection: sqlite3.Connection, mode: str = "IMMEDIATE"
) -> Iterator[sqlite3.Connection]:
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
    connection: sqlite3.Connection,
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
