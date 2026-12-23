from __future__ import annotations

import asyncio
import math
import time
import uuid
from dataclasses import dataclass
from typing import Any

from app.db import (
    DatabaseConnection,
    acquire_dispatch_lock,
    connect,
    record_tracking_event,
    transaction,
)


DISPATCH_RADIUS_METERS = 5_000
RIDER_OFFLINE_SECONDS = 60
OFFER_TTL_SECONDS = 30
NO_RIDER_RETRY_SECONDS = 5


@dataclass
class DispatchFailure(Exception):
    code: str
    message: str


def distance_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    earth_radius = 6_371_000
    lat_delta = math.radians(lat2 - lat1)
    lng_delta = math.radians(lng2 - lng1)
    haversine = (
        math.sin(lat_delta / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(lng_delta / 2) ** 2
    )
    haversine = min(1, max(0, haversine))
    return earth_radius * 2 * math.atan2(math.sqrt(haversine), math.sqrt(1 - haversine))


def _next_rider(
    connection: DatabaseConnection,
    order: Any,
    now: float,
) -> Any | None:
    restaurant = connection.execute(
        "SELECT lat, lng FROM users WHERE id = ?", (order["restaurant_id"],)
    ).fetchone()
    if restaurant is None or restaurant["lat"] is None or restaurant["lng"] is None:
        return None

    lat = restaurant["lat"]
    lng = restaurant["lng"]
    latitude_delta = DISPATCH_RADIUS_METERS / 111_320
    longitude_delta = min(
        180,
        DISPATCH_RADIUS_METERS / max(1, 111_320 * math.cos(math.radians(lat))),
    )
    candidates = connection.execute(
        """SELECT u.id, u.lat, u.lng, u.capacity, u.last_seen_at
           FROM users u
           WHERE u.role = 'rider'
             AND u.last_seen_at >= ?
             AND u.lat BETWEEN ? AND ?
             AND u.lng BETWEEN ? AND ?
             AND (
                 SELECT COUNT(*) FROM orders o
                 WHERE o.assigned_rider_id = u.id AND o.status IN ('READY', 'PICKED_UP')
             ) + (
                 SELECT COUNT(*) FROM offers f
                 WHERE f.rider_id = u.id AND f.status = 'PENDING' AND f.expires_at > ?
             ) < u.capacity
             AND NOT EXISTS (
                 SELECT 1 FROM offers f
                 WHERE f.rider_id = u.id AND f.order_id = ?
                   AND f.status = 'PENDING' AND f.expires_at > ?
             )""",
        (
            now - RIDER_OFFLINE_SECONDS,
            max(-90, lat - latitude_delta),
            min(90, lat + latitude_delta),
            max(-180, lng - longitude_delta),
            min(180, lng + longitude_delta),
            now,
            order["id"],
            now,
        ),
    ).fetchall()
    in_radius = [
        (distance_meters(lat, lng, row["lat"], row["lng"]), row)
        for row in candidates
        if distance_meters(lat, lng, row["lat"], row["lng"]) <= DISPATCH_RADIUS_METERS
    ]
    if not in_radius:
        return None

    offered_ids = {
        row["rider_id"]
        for row in connection.execute(
            "SELECT DISTINCT rider_id FROM offers WHERE order_id = ?",
            (order["id"],),
        ).fetchall()
    }
    never_offered = [candidate for candidate in in_radius if candidate[1]["id"] not in offered_ids]
    pool = never_offered or in_radius
    return min(pool, key=lambda candidate: candidate[0])[1]


def process_one_job(
    path: str | None = None,
    now: float | None = None,
    order_id: str | None = None,
) -> bool:
    timestamp = now if now is not None else time.time()
    connection = connect(path)
    try:
        with transaction(connection):
            acquire_dispatch_lock(connection)
            expired = connection.execute(
                """SELECT DISTINCT order_id FROM offers
                   WHERE status = 'PENDING' AND expires_at <= ?""",
                (timestamp,),
            ).fetchall()
            connection.execute(
                """UPDATE offers SET status = 'EXPIRED'
                   WHERE status = 'PENDING' AND expires_at <= ?""",
                (timestamp,),
            )
            for offer in expired:
                connection.execute(
                    """INSERT INTO dispatch_jobs (order_id, available_at)
                       SELECT id, ? FROM orders WHERE id = ? AND status = 'READY'
                       ON CONFLICT (order_id) DO NOTHING""",
                    (timestamp, offer["order_id"]),
                )

            query = """SELECT j.order_id, j.attempts, o.restaurant_id, o.status
                   FROM dispatch_jobs j JOIN orders o ON o.id = j.order_id
                   WHERE j.available_at <= ?"""
            parameters: tuple[object, ...] = (timestamp,)
            if order_id is not None:
                query += " AND j.order_id = ?"
                parameters += (order_id,)
            query += " ORDER BY j.available_at LIMIT 1"
            if connection.is_postgres:
                query += " FOR UPDATE OF j SKIP LOCKED"
            job = connection.execute(
                query,
                parameters,
            ).fetchone()
            if job is None:
                return False
            if job["status"] != "READY":
                connection.execute(
                    "DELETE FROM dispatch_jobs WHERE order_id = ?", (job["order_id"],)
                )
                return True

            order = connection.execute(
                "SELECT * FROM orders WHERE id = ?", (job["order_id"],)
            ).fetchone()
            if order is None or order["assigned_rider_id"] is not None:
                connection.execute(
                    "DELETE FROM dispatch_jobs WHERE order_id = ?", (job["order_id"],)
                )
                return True
            rider = _next_rider(connection, order, timestamp)
            if rider is None:
                connection.execute(
                    """UPDATE dispatch_jobs
                       SET available_at = ?, attempts = attempts + 1,
                           last_error = 'no_available_rider'
                       WHERE order_id = ?""",
                    (timestamp + NO_RIDER_RETRY_SECONDS, order["id"]),
                )
                return True

            connection.execute(
                """INSERT INTO offers
                   (id, order_id, rider_id, status, created_at, expires_at)
                   VALUES (?, ?, ?, 'PENDING', ?, ?)""",
                (
                    str(uuid.uuid4()),
                    order["id"],
                    rider["id"],
                    timestamp,
                    timestamp + OFFER_TTL_SECONDS,
                ),
            )
            connection.execute("DELETE FROM dispatch_jobs WHERE order_id = ?", (order["id"],))
            return True
    finally:
        connection.close()


def accept_offer(
    rider_id: str,
    offer_id: str,
    path: str | None = None,
    now: float | None = None,
) -> dict[str, str]:
    timestamp = now if now is not None else time.time()
    connection = connect(path)
    failure: DispatchFailure | None = None
    result: dict[str, str] | None = None
    try:
        with transaction(connection):
            acquire_dispatch_lock(connection)
            offer = connection.execute(
                "SELECT * FROM offers WHERE id = ?", (offer_id,)
            ).fetchone()
            if offer is None or offer["rider_id"] != rider_id:
                failure = DispatchFailure("offer_not_found", "The offer does not belong to this rider.")
            elif offer["status"] != "PENDING":
                failure = DispatchFailure("offer_unavailable", "The offer is no longer pending.")
            elif offer["expires_at"] <= timestamp:
                connection.execute(
                    "UPDATE offers SET status = 'EXPIRED' WHERE id = ?", (offer_id,)
                )
                connection.execute(
                    """INSERT INTO dispatch_jobs (order_id, available_at)
                       SELECT id, ? FROM orders WHERE id = ? AND status = 'READY'
                       ON CONFLICT (order_id) DO NOTHING""",
                    (timestamp, offer["order_id"]),
                )
                failure = DispatchFailure("offer_expired", "The 30-second offer has expired.")
            else:
                order = connection.execute(
                    "SELECT * FROM orders WHERE id = ?", (offer["order_id"],)
                ).fetchone()
                rider = connection.execute(
                    "SELECT capacity, last_seen_at FROM users WHERE id = ? AND role = 'rider'",
                    (rider_id,),
                ).fetchone()
                if order is None or order["status"] != "READY" or order["assigned_rider_id"]:
                    connection.execute(
                        "UPDATE offers SET status = 'CANCELLED' WHERE id = ?", (offer_id,)
                    )
                    failure = DispatchFailure(
                        "order_unavailable", "The order is no longer available for assignment."
                    )
                elif rider is None or rider["last_seen_at"] is None or rider["last_seen_at"] < timestamp - RIDER_OFFLINE_SECONDS:
                    connection.execute(
                        "UPDATE offers SET status = 'EXPIRED' WHERE id = ?", (offer_id,)
                    )
                    connection.execute(
                        """INSERT INTO dispatch_jobs (order_id, available_at)
                           VALUES (?, ?) ON CONFLICT (order_id) DO NOTHING""",
                        (order["id"], timestamp),
                    )
                    failure = DispatchFailure(
                        "rider_offline", "A rider must have pinged within the last 60 seconds."
                    )
                else:
                    active = connection.execute(
                        """SELECT COUNT(*) AS count FROM orders
                           WHERE assigned_rider_id = ? AND status IN ('READY', 'PICKED_UP')""",
                        (rider_id,),
                    ).fetchone()["count"]
                    if active >= rider["capacity"]:
                        connection.execute(
                            "UPDATE offers SET status = 'EXPIRED' WHERE id = ?", (offer_id,)
                        )
                        connection.execute(
                            """INSERT INTO dispatch_jobs (order_id, available_at)
                               VALUES (?, ?) ON CONFLICT (order_id) DO NOTHING""",
                            (order["id"], timestamp),
                        )
                        failure = DispatchFailure(
                            "rider_at_capacity", "The rider has no remaining carrying capacity."
                        )
                    else:
                        connection.execute(
                            """UPDATE offers SET status = 'ACCEPTED', accepted_at = ?
                               WHERE id = ? AND status = 'PENDING'""",
                            (timestamp, offer_id),
                        )
                        connection.execute(
                            "UPDATE orders SET assigned_rider_id = ? WHERE id = ?",
                            (rider_id, order["id"]),
                        )
                        connection.execute(
                            "DELETE FROM dispatch_jobs WHERE order_id = ?", (order["id"],)
                        )
                        record_tracking_event(
                            connection,
                            order["id"],
                            "assignment",
                            {"rider_id": rider_id, "status": "assigned"},
                            timestamp,
                        )
                        result = {"offer_id": offer_id, "order_id": order["id"]}
    finally:
        connection.close()
    if failure:
        raise failure
    if result is None:
        raise DispatchFailure("offer_unavailable", "The offer could not be accepted.")
    return result


async def dispatch_worker() -> None:
    while True:
        processed = await asyncio.to_thread(process_one_job)
        if not processed:
            await asyncio.sleep(0.5)
