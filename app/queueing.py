from __future__ import annotations

import math
import time
from typing import Any

from app.config import dispatch_backend
from app.db import connect, transaction


DISPATCH_TOPIC = "tomato-dispatch"


def publish_dispatch(order_id: str, idempotency_key: str, delay: int = 0) -> None:
    if dispatch_backend() != "vercel":
        return

    from vercel.queue.sync import send

    send(
        DISPATCH_TOPIC,
        {"order_id": order_id},
        delay=delay,
        idempotency_key=idempotency_key,
    )


def dispatch_schedule(order_id: str) -> dict[str, Any] | None:
    connection = connect()
    try:
        offer = connection.execute(
            """SELECT id, expires_at FROM offers
               WHERE order_id = ? AND status = 'PENDING' AND expires_at > ?
               ORDER BY expires_at LIMIT 1""",
            (order_id, time.time()),
        ).fetchone()
        if offer is not None:
            return {
                "delay": max(1, math.ceil(offer["expires_at"] - time.time())),
                "idempotency_key": f"offer-expiry:{offer['id']}",
            }

        job = connection.execute(
            """SELECT available_at, attempts FROM dispatch_jobs
               WHERE order_id = ?""",
            (order_id,),
        ).fetchone()
        if job is None:
            return None
        return {
            "delay": max(1, math.ceil(job["available_at"] - time.time())),
            "idempotency_key": (
                f"dispatch-retry:{order_id}:{job['attempts']}:{int(job['available_at'])}"
            ),
        }
    finally:
        connection.close()


def publish_due_dispatch_jobs(limit: int = 100) -> int:
    now = time.time()
    connection = connect()
    try:
        with transaction(connection):
            jobs = connection.execute(
                """SELECT order_id, published_at FROM dispatch_jobs
                   WHERE available_at <= ?
                     AND (published_at IS NULL OR published_at <= ?)
                   ORDER BY available_at LIMIT ?""",
                (now, now - 30, limit),
            ).fetchall()
    finally:
        connection.close()

    published = 0
    for job in jobs:
        key_time = int(job["published_at"] or 0)
        publish_dispatch(
            job["order_id"],
            f"dispatch-outbox:{job['order_id']}:{key_time}",
        )
        connection = connect()
        try:
            with transaction(connection):
                connection.execute(
                    "UPDATE dispatch_jobs SET published_at = ? WHERE order_id = ?",
                    (time.time(), job["order_id"]),
                )
        finally:
            connection.close()
        published += 1
    return published
