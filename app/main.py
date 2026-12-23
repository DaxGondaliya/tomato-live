from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth import create_token, get_actor, require_role, verify_password
from app.config import (
    cron_secret,
    database_url,
    dispatch_backend,
    eval_enabled,
    jwt_secret,
    webhook_secret,
    worker_enabled,
)
from app.db import (
    DatabaseConnection,
    acquire_idempotency_lock,
    connect,
    initialize_database,
    record_tracking_event,
    transaction,
)
from app.dispatch import DispatchFailure, accept_offer, dispatch_worker, distance_meters
from app.queueing import publish_dispatch, publish_due_dispatch_jobs
from app.support import classify_delay_reason, delay_explanation

logger = logging.getLogger(__name__)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Coordinates(StrictModel):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class EvalActorsRequest(StrictModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=2_000)
    near: Coordinates
    rider_capacity: int = Field(default=2, ge=1, le=100)


class OrderItem(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: int = Field(ge=1, le=100)
    unit_price: Decimal = Field(gt=0, max_digits=9, decimal_places=2)


class CreateOrderRequest(StrictModel):
    restaurant_id: str = Field(min_length=1, max_length=64)
    items: list[OrderItem] = Field(min_length=1, max_length=50)
    delivery_lat: float | None = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    delivery_lng: float | None = Field(default=None, ge=-180, le=180, allow_inf_nan=False)

    @model_validator(mode="after")
    def delivery_coordinates_are_a_pair(self) -> "CreateOrderRequest":
        if (self.delivery_lat is None) != (self.delivery_lng is None):
            raise ValueError("delivery_lat and delivery_lng must be provided together")
        return self


class OrderStatusRequest(StrictModel):
    status: Literal["READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class LocationRequest(Coordinates):
    pass


class PaymentEventData(StrictModel):
    order_id: str
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class PaymentEvent(StrictModel):
    id: str = Field(min_length=1, max_length=200)
    type: str
    data: PaymentEventData


class LoginRequest(StrictModel):
    email: str = Field(
        min_length=3,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )
    password: str = Field(min_length=1, max_length=256)


class SupportRequest(StrictModel):
    question: str = Field(min_length=1, max_length=2_000)
    order_id: str | None = Field(default=None, max_length=64)


def _error(status_code: int, code: str, message: str, details: Any = None) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        detail["details"] = details
    return HTTPException(status_code=status_code, detail=detail)


def _cents(amount: Decimal) -> int:
    return int(amount * 100)


def _total(order: Any) -> float:
    return round(order["total_cents"] / 100, 2)


def _order_json(order: Any) -> dict[str, Any]:
    return {
        "id": order["id"],
        "status": order["status"],
        "total": _total(order),
        "payment_status": order["payment_status"],
        "restaurant_id": order["restaurant_id"],
        "items": json.loads(order["items_json"]),
        "assigned_rider_id": order["assigned_rider_id"],
        "created_at": order["created_at"],
    }


def _get_order(
    connection: DatabaseConnection, order_id: str, lock: bool = False
) -> Any:
    query = "SELECT * FROM orders WHERE id = ?"
    if lock and connection.is_postgres:
        query += " FOR UPDATE"
    order = connection.execute(query, (order_id,)).fetchone()
    if order is None:
        raise _error(404, "order_not_found", "The requested order does not exist.")
    return order


def _can_read_order(actor: dict[str, Any], order: Any) -> bool:
    return (
        actor["role"] == "admin"
        or (actor["role"] == "customer" and actor["id"] == order["customer_id"])
        or (actor["role"] == "restaurant" and actor["id"] == order["restaurant_id"])
        or (actor["role"] == "rider" and actor["id"] == order["assigned_rider_id"])
    )


def _require_order_access(actor: dict[str, Any], order: Any) -> None:
    if not _can_read_order(actor, order):
        raise _error(404, "order_not_found", "The requested order does not exist.")


def _eta_seconds(
    connection: DatabaseConnection, order: Any, rider: Any
) -> int | None:
    if (
        order["delivery_lat"] is None
        or order["delivery_lng"] is None
        or rider["lat"] is None
        or rider["lng"] is None
    ):
        return None
    restaurant = connection.execute(
        "SELECT lat, lng FROM users WHERE id = ?", (order["restaurant_id"],)
    ).fetchone()
    if restaurant is None or restaurant["lat"] is None or restaurant["lng"] is None:
        return None
    restaurant_to_customer = distance_meters(
        restaurant["lat"],
        restaurant["lng"],
        order["delivery_lat"],
        order["delivery_lng"],
    )
    if order["status"] == "PICKED_UP":
        travel_distance = distance_meters(
            rider["lat"],
            rider["lng"],
            order["delivery_lat"],
            order["delivery_lng"],
        )
        return max(0, round(travel_distance / 5.5))
    to_restaurant = distance_meters(
        rider["lat"],
        rider["lng"],
        restaurant["lat"],
        restaurant["lng"],
    )
    return max(0, round((to_restaurant + restaurant_to_customer) / 5.5 + 120))


def _tracking_snapshot(
    connection: DatabaseConnection, order: Any
) -> dict[str, Any]:
    rider_json = None
    eta = None
    if order["assigned_rider_id"]:
        rider = connection.execute(
            "SELECT id, lat, lng, last_seen_at FROM users WHERE id = ?",
            (order["assigned_rider_id"],),
        ).fetchone()
        if rider is not None:
            rider_json = {
                "id": rider["id"],
                "lat": rider["lat"],
                "lng": rider["lng"],
                "last_seen_at": rider["last_seen_at"],
            }
            if rider["last_seen_at"] is not None and rider["last_seen_at"] >= time.time() - 60:
                eta = _eta_seconds(connection, order, rider)
            if order["status"] == "DELIVERED":
                eta = 0
    return {
        "order": _order_json(order),
        "rider": rider_json,
        "eta_seconds": eta,
    }


def _create_actor(
    connection: DatabaseConnection,
    role: str,
    lat: float,
    lng: float,
    capacity: int = 1,
    email: str | None = None,
    password_hash_value: str | None = None,
) -> tuple[str, str]:
    actor_id = str(uuid.uuid4())
    connection.execute(
        """INSERT INTO users
           (id, role, capacity, lat, lng, last_seen_at, email, password_hash, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            actor_id,
            role,
            capacity,
            lat,
            lng,
            time.time() if role == "rider" else None,
            email,
            password_hash_value,
            time.time(),
        ),
    )
    return actor_id, create_token(actor_id, role)


def create_app(start_worker: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        configured_jwt_secret = jwt_secret()
        if (
            os.getenv("ENVIRONMENT") == "production" or os.getenv("VERCEL") == "1"
        ) and len(configured_jwt_secret.encode()) < 32:
            raise RuntimeError("TOMATO_JWT_SECRET must contain at least 32 bytes in production.")
        if dispatch_backend() not in {"local", "vercel"}:
            raise RuntimeError("TOMATO_DISPATCH_BACKEND must be 'local' or 'vercel'.")
        if os.getenv("VERCEL") == "1":
            if dispatch_backend() != "vercel":
                raise RuntimeError("Vercel deployments must use TOMATO_DISPATCH_BACKEND=vercel.")
            if not database_url():
                raise RuntimeError(
                    "Set TOMATO_DATABASE_URL, DATABASE_URL, or POSTGRES_URL for Vercel."
                )
        webhook_secret()
        initialize_database()
        task = None
        if start_worker and worker_enabled() and dispatch_backend() != "vercel":
            task = asyncio.create_task(dispatch_worker(), name="tomato-dispatch-worker")
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="Tomato Live API",
        description=(
            "Transactional order, payment, dispatch, and live tracking API. "
            "Dispatch is performed by a durable asynchronous queue."
        ),
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    @app.exception_handler(HTTPException)
    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail and "message" in detail:
            error = detail
        else:
            error = {"code": "http_error", "message": str(detail)}
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": error},
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "The request did not match the API contract.",
                    "details": details,
                }
            },
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled API error")
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "internal_error",
                    "message": "The request could not be completed.",
                }
            },
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/auth/token")
    def login(body: LoginRequest) -> dict[str, str]:
        connection = connect()
        try:
            actor = connection.execute(
                "SELECT id, role, password_hash FROM users WHERE email = ?",
                (body.email.lower(),),
            ).fetchone()
        finally:
            connection.close()
        if (
            actor is None
            or actor["password_hash"] is None
            or not verify_password(body.password, actor["password_hash"])
        ):
            raise _error(401, "invalid_credentials", "Email or password is incorrect.")
        return {
            "access_token": create_token(actor["id"], actor["role"]),
            "token_type": "bearer",
        }

    @app.post("/api/eval/actors")
    def create_eval_actors(body: EvalActorsRequest) -> dict[str, list[dict[str, Any]]]:
        if not eval_enabled():
            raise _error(404, "not_found", "The evaluation actor hook is disabled.")
        connection = connect()
        result: dict[str, list[dict[str, Any]]] = {
            "riders": [],
            "restaurants": [],
            "customers": [],
        }
        try:
            with transaction(connection):
                for role, count, capacity, key in (
                    ("rider", body.riders, body.rider_capacity, "riders"),
                    ("restaurant", body.restaurants, 1, "restaurants"),
                    ("customer", body.customers, 1, "customers"),
                ):
                    for _ in range(count):
                        actor_id, token = _create_actor(
                            connection, role, body.near.lat, body.near.lng, capacity
                        )
                        value: dict[str, Any] = {"id": actor_id, "token": token}
                        if role == "rider":
                            value["capacity"] = capacity
                        result[key].append(value)
        finally:
            connection.close()
        return result

    @app.post("/api/orders", status_code=201)
    def create_order(
        body: CreateOrderRequest,
        actor: dict[str, Any] = Depends(get_actor),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> dict[str, Any]:
        require_role(actor, "customer")
        if not idempotency_key or len(idempotency_key) > 255:
            raise _error(400, "idempotency_key_required", "A valid Idempotency-Key header is required.")

        item_data = [
            {
                "name": item.name,
                "quantity": item.quantity,
                "unit_price": f"{item.unit_price:.2f}",
            }
            for item in body.items
        ]
        total_cents = sum(_cents(item.unit_price) * item.quantity for item in body.items)
        normalized = {
            "restaurant_id": body.restaurant_id,
            "items": item_data,
            "delivery_lat": body.delivery_lat,
            "delivery_lng": body.delivery_lng,
        }
        request_hash = hashlib.sha256(
            json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        connection = connect()
        try:
            with transaction(connection):
                acquire_idempotency_lock(connection, actor["id"], idempotency_key)
                prior = connection.execute(
                    """SELECT request_hash, order_id FROM idempotency_records
                       WHERE customer_id = ? AND idempotency_key = ?""",
                    (actor["id"], idempotency_key),
                ).fetchone()
                if prior is not None:
                    if prior["request_hash"] != request_hash:
                        raise _error(
                            409,
                            "idempotency_conflict",
                            "This Idempotency-Key was already used with a different request.",
                        )
                    order = _get_order(connection, prior["order_id"])
                    response = _order_json(order)
                else:
                    restaurant = connection.execute(
                        "SELECT id FROM users WHERE id = ? AND role = 'restaurant'",
                        (body.restaurant_id,),
                    ).fetchone()
                    if restaurant is None:
                        raise _error(422, "invalid_restaurant", "The restaurant does not exist.")
                    customer = connection.execute(
                        "SELECT lat, lng FROM users WHERE id = ?", (actor["id"],)
                    ).fetchone()
                    delivery_lat = (
                        body.delivery_lat if body.delivery_lat is not None else customer["lat"]
                    )
                    delivery_lng = (
                        body.delivery_lng if body.delivery_lng is not None else customer["lng"]
                    )
                    order_id = str(uuid.uuid4())
                    created_at = time.time()
                    connection.execute(
                        """INSERT INTO orders
                           (id, customer_id, restaurant_id, status, payment_status, total_cents,
                            items_json, delivery_lat, delivery_lng, created_at)
                           VALUES (?, ?, ?, 'PLACED', 'PENDING', ?, ?, ?, ?, ?)""",
                        (
                            order_id,
                            actor["id"],
                            body.restaurant_id,
                            total_cents,
                            json.dumps(item_data, separators=(",", ":")),
                            delivery_lat,
                            delivery_lng,
                            created_at,
                        ),
                    )
                    connection.execute(
                        """INSERT INTO idempotency_records
                           (customer_id, idempotency_key, request_hash, order_id, created_at)
                           VALUES (?, ?, ?, ?, ?)""",
                        (actor["id"], idempotency_key, request_hash, order_id, created_at),
                    )
                    record_tracking_event(
                        connection,
                        order_id,
                        "order",
                        {"status": "PLACED", "payment_status": "PENDING"},
                        created_at,
                    )
                    response = _order_json(_get_order(connection, order_id))
        finally:
            connection.close()
        return response

    @app.post("/api/payments/webhook")
    async def payment_webhook(
        request: Request,
        signature: str | None = Header(default=None, alias="X-Signature"),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        match = re.fullmatch(r"t=(\d+),v1=([0-9a-fA-F]{64})", signature or "")
        if match is None:
            raise _error(401, "invalid_signature", "The payment signature is malformed.")
        signed_at = int(match.group(1))
        now = int(time.time())
        if abs(now - signed_at) > 300:
            raise _error(401, "stale_signature", "The payment signature is outside the 5-minute window.")
        expected = hmac.new(
            webhook_secret().encode(),
            str(signed_at).encode() + b"." + raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(match.group(2).lower(), expected):
            raise _error(401, "invalid_signature", "The payment signature is invalid.")
        try:
            body = PaymentEvent.model_validate_json(raw_body)
        except ValidationError:
            raise _error(422, "invalid_payment_event", "The payment event body is invalid.") from None
        if body.type != "payment.succeeded":
            raise _error(422, "unsupported_payment_event", "Only payment.succeeded is supported.")
        event_hash = hashlib.sha256(raw_body).hexdigest()
        connection = connect()
        try:
            with transaction(connection):
                if connection.execute(
                    "SELECT 1 FROM payment_events WHERE id = ?", (body.id,)
                ).fetchone():
                    raise _error(409, "webhook_replay", "This payment event has already been processed.")
                order = _get_order(connection, body.data.order_id, lock=True)
                if _cents(body.data.amount) != order["total_cents"]:
                    raise _error(422, "payment_amount_mismatch", "The payment amount does not match the order total.")
                if order["status"] == "CANCELLED":
                    raise _error(409, "order_cancelled", "A cancelled order cannot be paid.")
                inserted_event = connection.execute(
                    """INSERT INTO payment_events (id, body_hash, received_at)
                       VALUES (?, ?, ?) ON CONFLICT (id) DO NOTHING RETURNING id""",
                    (body.id, event_hash, time.time()),
                ).fetchone()
                if inserted_event is None:
                    raise _error(409, "webhook_replay", "This payment event has already been processed.")
                if order["payment_status"] != "PAID":
                    connection.execute(
                        """UPDATE orders SET payment_status = 'PAID',
                           status = CASE WHEN status = 'PLACED' THEN 'ACCEPTED' ELSE status END,
                           accepted_at = CASE WHEN status = 'PLACED' THEN ? ELSE accepted_at END
                           WHERE id = ?""",
                        (time.time(), order["id"]),
                    )
                    record_tracking_event(
                        connection,
                        order["id"],
                        "status",
                        {"status": "ACCEPTED", "payment_status": "PAID"},
                        time.time(),
                    )
                updated = _get_order(connection, order["id"])
                response = {
                    "received": True,
                    "event_id": body.id,
                    "order": _order_json(updated),
                }
        finally:
            connection.close()
        return response

    @app.post("/api/orders/{order_id}/status")
    def update_order_status(
        order_id: str,
        body: OrderStatusRequest,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, Any]:
        enqueue_dispatch = False
        connection = connect()
        try:
            with transaction(connection):
                if body.status == "READY" and connection.is_postgres:
                    connection.execute("SELECT pg_advisory_xact_lock(17009, 1)")
                order = _get_order(connection, order_id, lock=True)
                if not _can_read_order(actor, order):
                    raise _error(404, "order_not_found", "The requested order does not exist.")
                target = body.status
                if target == "CANCELLED":
                    if actor["role"] not in {"customer", "admin"} or (
                        actor["role"] == "customer" and actor["id"] != order["customer_id"]
                    ):
                        raise _error(403, "forbidden", "Only the order's customer may cancel it.")
                    if order["status"] != "PLACED" or order["payment_status"] != "PENDING":
                        raise _error(
                            409,
                            "invalid_transition",
                            "Only unpaid orders can be cancelled; paid orders require a refund workflow.",
                        )
                elif target == "READY":
                    if actor["role"] not in {"restaurant", "admin"} or (
                        actor["role"] == "restaurant" and actor["id"] != order["restaurant_id"]
                    ):
                        raise _error(403, "forbidden", "Only the order's restaurant may mark it ready.")
                    if order["status"] != "READY" and (
                        order["status"] != "ACCEPTED" or order["payment_status"] != "PAID"
                    ):
                        raise _error(409, "invalid_transition", "Only a paid, accepted order can become ready.")
                elif target in {"PICKED_UP", "DELIVERED"}:
                    if actor["role"] not in {"rider", "admin"} or (
                        actor["role"] == "rider" and actor["id"] != order["assigned_rider_id"]
                    ):
                        raise _error(403, "forbidden", "Only the assigned rider may update delivery status.")
                    required = "READY" if target == "PICKED_UP" else "PICKED_UP"
                    if order["status"] != required:
                        raise _error(
                            409,
                            "invalid_transition",
                            f"An order must be {required} before it can become {target}.",
                        )
                if order["status"] == target:
                    response = _order_json(order)
                    enqueue_dispatch = target == "READY"
                else:
                    now = time.time()
                    timestamp_column = {
                        "READY": "ready_at",
                        "PICKED_UP": "picked_up_at",
                        "DELIVERED": "delivered_at",
                        "CANCELLED": "cancelled_at",
                    }[target]
                    connection.execute(
                        f"UPDATE orders SET status = ?, {timestamp_column} = ? WHERE id = ?",
                        (target, now, order_id),
                    )
                    if target == "READY":
                        connection.execute(
                            """INSERT INTO dispatch_jobs (order_id, available_at)
                               VALUES (?, ?) ON CONFLICT (order_id) DO NOTHING""",
                            (order_id, now),
                        )
                        enqueue_dispatch = True
                    elif target == "CANCELLED":
                        connection.execute(
                            "UPDATE offers SET status = 'CANCELLED' WHERE order_id = ? AND status = 'PENDING'",
                            (order_id,),
                        )
                        connection.execute("DELETE FROM dispatch_jobs WHERE order_id = ?", (order_id,))
                    record_tracking_event(
                        connection,
                        order_id,
                        "status",
                        {"status": target},
                        now,
                    )
                    response = _order_json(_get_order(connection, order_id))
        finally:
            connection.close()
        if enqueue_dispatch and dispatch_backend() == "vercel":
            try:
                publish_dispatch(order_id, f"dispatch-ready:{order_id}")
            except Exception as exc:
                logger.exception("Failed to publish dispatch job for order %s", order_id)
                raise _error(
                    503,
                    "dispatch_queue_unavailable",
                    "The order is READY but dispatch could not be queued. Retry this status request.",
                ) from exc
            connection = connect()
            try:
                with transaction(connection):
                    connection.execute(
                        "UPDATE dispatch_jobs SET published_at = ? WHERE order_id = ?",
                        (time.time(), order_id),
                    )
            finally:
                connection.close()
        return response

    @app.post("/api/internal/dispatch/outbox")
    def dispatch_outbox(
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> dict[str, int]:
        secret = cron_secret()
        if dispatch_backend() != "vercel" or not secret:
            raise _error(404, "not_found", "The dispatch outbox is not enabled.")
        if not hmac.compare_digest(authorization or "", f"Bearer {secret}"):
            raise _error(401, "unauthorized", "A valid cron authorization header is required.")
        return {"published": publish_due_dispatch_jobs()}

    @app.post("/api/riders/{rider_id}/location")
    def update_location(
        rider_id: str,
        body: LocationRequest,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, Any]:
        require_role(actor, "rider")
        if actor["id"] != rider_id:
            raise _error(403, "forbidden", "Riders may only update their own location.")
        now = time.time()
        connection = connect()
        try:
            with transaction(connection):
                previous = connection.execute(
                    "SELECT last_seen_at FROM users WHERE id = ?", (rider_id,)
                ).fetchone()
                if previous is None:
                    raise _error(404, "rider_not_found", "The rider does not exist.")
                now = max(now, (previous["last_seen_at"] or 0) + 0.000001)
                connection.execute(
                    "UPDATE users SET lat = ?, lng = ?, last_seen_at = ? WHERE id = ?",
                    (body.lat, body.lng, now, rider_id),
                )
        finally:
            connection.close()
        return {"rider_id": rider_id, "lat": body.lat, "lng": body.lng, "received_at": now}

    @app.get("/api/riders/{rider_id}/offers")
    def rider_offers(
        rider_id: str,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, list[dict[str, str]]]:
        if actor["role"] not in {"rider", "admin"} or (
            actor["role"] == "rider" and actor["id"] != rider_id
        ):
            raise _error(403, "forbidden", "Riders may only view their own offers.")
        connection = connect()
        try:
            offers = connection.execute(
                """SELECT id, order_id FROM offers
                   WHERE rider_id = ? AND status = 'PENDING' AND expires_at > ?
                   ORDER BY created_at""",
                (rider_id, time.time()),
            ).fetchall()
        finally:
            connection.close()
        return {
            "offers": [
                {"offer_id": offer["id"], "order_id": offer["order_id"]}
                for offer in offers
            ]
        }

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
    def accept_rider_offer(
        rider_id: str,
        offer_id: str,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, str]:
        require_role(actor, "rider")
        if actor["id"] != rider_id:
            raise _error(403, "forbidden", "Riders may only accept their own offers.")
        try:
            return accept_offer(rider_id, offer_id)
        except DispatchFailure as exc:
            status_code = 404 if exc.code == "offer_not_found" else 409
            raise _error(status_code, exc.code, exc.message) from None

    @app.get("/api/orders/{order_id}")
    def get_order(
        order_id: str,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, Any]:
        connection = connect()
        try:
            order = _get_order(connection, order_id)
            _require_order_access(actor, order)
            return _order_json(order)
        finally:
            connection.close()

    @app.get("/api/orders/{order_id}/track")
    def track_order(
        order_id: str,
        request: Request,
        actor: dict[str, Any] = Depends(get_actor),
        last_event_id: int = Header(default=0, alias="Last-Event-ID", ge=0),
    ) -> StreamingResponse:
        connection = connect()
        try:
            if last_event_id == 0:
                latest_event = connection.execute(
                    "SELECT COALESCE(MAX(id), 0) AS id FROM tracking_events WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                initial_cursor = latest_event["id"]
            else:
                initial_cursor = last_event_id
            order = _get_order(connection, order_id)
            _require_order_access(actor, order)
            snapshot = _tracking_snapshot(connection, order)
        finally:
            connection.close()

        async def events():
            cursor = initial_cursor
            last_location_seen = (
                snapshot["rider"]["last_seen_at"] if snapshot["rider"] is not None else None
            )
            if last_event_id == 0:
                yield f"event: snapshot\ndata: {json.dumps(snapshot, separators=(',', ':'))}\n\n"
            while not await request.is_disconnected():
                connection = connect()
                try:
                    rows = connection.execute(
                        """SELECT id, event_type, payload_json, created_at FROM tracking_events
                           WHERE order_id = ? AND id > ? ORDER BY id LIMIT 100""",
                        (order_id, cursor),
                    ).fetchall()
                    if rows:
                        for event in rows:
                            cursor = event["id"]
                            payload = json.loads(event["payload_json"])
                            payload["created_at"] = event["created_at"]
                            yield (
                                f"id: {event['id']}\nevent: {event['event_type']}\n"
                                f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
                            )
                    location = connection.execute(
                        """SELECT o.*, u.id AS rider_id, u.lat AS rider_lat,
                                  u.lng AS rider_lng, u.last_seen_at AS rider_seen_at
                           FROM orders o JOIN users u ON u.id = o.assigned_rider_id
                           WHERE o.id = ? AND o.status IN ('READY', 'PICKED_UP')""",
                        (order_id,),
                    ).fetchone()
                    if (
                        location is not None
                        and location["rider_seen_at"] is not None
                        and location["rider_seen_at"] != last_location_seen
                    ):
                        rider_state = {
                            "id": location["rider_id"],
                            "lat": location["rider_lat"],
                            "lng": location["rider_lng"],
                            "last_seen_at": location["rider_seen_at"],
                        }
                        eta = (
                            _eta_seconds(connection, location, rider_state)
                            if location["rider_seen_at"] >= time.time() - 60
                            else None
                        )
                        payload = {
                            "rider_id": location["rider_id"],
                            "lat": location["rider_lat"],
                            "lng": location["rider_lng"],
                            "last_seen_at": location["rider_seen_at"],
                            "eta_seconds": eta,
                        }
                        last_location_seen = location["rider_seen_at"]
                        yield (
                            f"event: location\n"
                            f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
                        )
                    elif not rows:
                        yield ": keep-alive\n\n"
                finally:
                    connection.close()
                await asyncio.sleep(1)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/support/ask")
    def ask_support(
        body: SupportRequest,
        actor: dict[str, Any] = Depends(get_actor),
    ) -> dict[str, Any]:
        require_role(actor, "customer")
        connection = connect()
        try:
            order = None
            if body.order_id:
                order = connection.execute(
                    "SELECT * FROM orders WHERE id = ? AND customer_id = ?",
                    (body.order_id, actor["id"]),
                ).fetchone()
            else:
                order = connection.execute(
                    """SELECT * FROM orders WHERE customer_id = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (actor["id"],),
                ).fetchone()
            tool_calls = [
                {
                    "tool": "lookup_order",
                    "arguments": {"order_id": body.order_id},
                    "result": None,
                }
            ]
            if order is None:
                return {
                    "answer": "I could not find an order for that request, so I cannot confirm its status.",
                    "order_id": None,
                    "status": None,
                    "delay_reason": "unknown_order",
                    "tool_calls": tool_calls,
                }

            tool_calls[0]["result"] = {
                "id": order["id"],
                "status": order["status"],
                "payment_status": order["payment_status"],
                "created_at": order["created_at"],
            }
            tool_calls[0]["arguments"]["order_id"] = order["id"]
            question = body.question.lower()
            is_delay_question = any(word in question for word in ("late", "delay", "why"))
            reason = classify_delay_reason(order) if is_delay_question else None
            answer = f"Your order is currently {order['status']}."

            tracking = _tracking_snapshot(connection, order)
            if any(word in question for word in ("where", "track", "location")):
                if tracking["rider"] is None:
                    answer += " A rider has not been assigned yet."
                elif tracking["rider"]["lat"] is None or tracking["rider"]["lng"] is None:
                    answer += " The assigned rider has not sent a location yet."
                elif tracking["eta_seconds"] is None:
                    answer += (
                        " The rider's latest location is "
                        f"{tracking['rider']['lat']}, {tracking['rider']['lng']}; "
                        "an ETA is unavailable because the delivery address has no coordinates."
                    )
                else:
                    answer += (
                        f" The rider's latest location is {tracking['rider']['lat']}, "
                        f"{tracking['rider']['lng']}; the current estimated arrival is "
                        f"about {max(1, round(tracking['eta_seconds'] / 60))} minutes."
                    )
                tool_calls.append(
                    {
                        "tool": "lookup_rider_location",
                        "arguments": {"order_id": order["id"]},
                        "result": tracking,
                    }
                )
            if is_delay_question:
                answer += " " + delay_explanation(reason)
                tool_calls.append(
                    {
                        "tool": "classify_delay_reason",
                        "arguments": {"order_id": order["id"]},
                        "result": {"reason": reason},
                    }
                )
            return {
                "answer": answer,
                "order_id": order["id"],
                "status": order["status"],
                "delay_reason": reason,
                "tool_calls": tool_calls,
            }
        finally:
            connection.close()

    @app.get("/api/ops/delays")
    def ops_delays(actor: dict[str, Any] = Depends(get_actor)) -> dict[str, Any]:
        require_role(actor, "admin")
        connection = connect()
        try:
            orders = connection.execute(
                """SELECT * FROM orders
                   WHERE status IN ('PLACED', 'ACCEPTED', 'READY', 'PICKED_UP')
                   ORDER BY created_at"""
            ).fetchall()
            results = [
                {
                    "order_id": order["id"],
                    "status": order["status"],
                    "delay_reason": classify_delay_reason(order),
                }
                for order in orders
            ]
            return {"orders": results}
        finally:
            connection.close()

    return app


app = create_app()
