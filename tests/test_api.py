from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from app.dispatch import DispatchFailure, accept_offer, process_one_job
from app.main import create_app
from app.db import connect


@pytest.fixture
def api(tmp_path, monkeypatch):
    database = tmp_path / "tomato.sqlite3"
    monkeypatch.setenv("TOMATO_DATABASE_PATH", str(database))
    monkeypatch.setenv("TOMATO_ENABLE_EVAL", "true")
    monkeypatch.setenv("TOMATO_JWT_SECRET", "test-only-jwt-secret")
    monkeypatch.setenv("TOMATO_WEBHOOK_SECRET", "test-webhook-secret-not-for-deployment")
    with TestClient(create_app(start_worker=False)) as client:
        actors = client.post(
            "/api/eval/actors",
            json={
                "riders": 2,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 19.076, "lng": 72.8777},
                "rider_capacity": 2,
            },
        ).json()
        yield client, actors, str(database)


def create_order(client, actors, idempotency_key="order-key"):
    return client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {actors['customers'][0]['token']}",
            "Idempotency-Key": idempotency_key,
        },
        json={
            "restaurant_id": actors["restaurants"][0]["id"],
            "items": [{"name": "Tomato special", "quantity": 2, "unit_price": "12.50"}],
        },
    )


def send_payment(
    client,
    order,
    event_id="payment-1",
    signature_secret="test-webhook-secret-not-for-deployment",
):
    payload = {
        "id": event_id,
        "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": order["total"]},
    }
    raw_body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    digest = hmac.new(
        signature_secret.encode(),
        timestamp.encode() + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()
    return client.post(
        "/api/payments/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Signature": f"t={timestamp},v1={digest}",
        },
    )


def ready_order(client, actors, key="ready-key"):
    order = create_order(client, actors, key).json()
    paid = send_payment(client, order)
    assert paid.status_code == 200
    response = client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {actors['restaurants'][0]['token']}"},
        json={"status": "READY"},
    )
    assert response.status_code == 200
    return order


def test_root_redirects_to_api_docs(api):
    client, _, _ = api
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/docs"
    assert client.get(response.headers["location"]).status_code == 200


def test_idempotency_payment_and_state_transitions(api):
    client, actors, database = api
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    assert {
        "/api/orders",
        "/api/orders/{order_id}/status",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/track",
        "/api/payments/webhook",
        "/api/eval/actors",
    }.issubset(paths)
    assert set(actors) == {"riders", "restaurants", "customers"}
    assert set(actors["riders"][0]) == {"id", "token", "capacity"}

    first = create_order(client, actors)
    assert first.status_code == 201
    order = first.json()
    assert order["status"] == "PLACED"
    assert order["total"] == 25.0
    assert create_order(client, actors).json()["id"] == order["id"]

    conflict = client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {actors['customers'][0]['token']}",
            "Idempotency-Key": "order-key",
        },
        json={
            "restaurant_id": actors["restaurants"][0]["id"],
            "items": [{"name": "Different", "quantity": 1, "unit_price": "2.00"}],
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    not_paid = client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {actors['restaurants'][0]['token']}"},
        json={"status": "READY"},
    )
    assert not_paid.status_code == 409

    assert send_payment(client, order).status_code == 200
    assert send_payment(client, order).json()["error"]["code"] == "webhook_replay"
    assert client.get(
        f"/api/orders/{order['id']}",
        headers={"Authorization": f"Bearer {actors['customers'][0]['token']}"},
    ).json()["status"] == "ACCEPTED"
    cannot_cancel_paid = client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {actors['customers'][0]['token']}"},
        json={"status": "CANCELLED"},
    )
    assert cannot_cancel_paid.status_code == 409

    illegal = client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {actors['restaurants'][0]['token']}"},
        json={"status": "DELIVERED"},
    )
    assert illegal.status_code == 403
    assert illegal.json()["error"]["code"] == "forbidden"

    response = client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {actors['restaurants'][0]['token']}"},
        json={"status": "READY"},
    )
    assert response.status_code == 200
    assert process_one_job(database, now=time.time() + 1)

    offer = None
    rider = None
    for candidate in actors["riders"]:
        available = client.get(
            f"/api/riders/{candidate['id']}/offers",
            headers={"Authorization": f"Bearer {candidate['token']}"},
        ).json()["offers"]
        if available:
            rider = candidate
            offer = available[0]
            break
    assert offer is not None and rider is not None
    accepted = client.post(
        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert accepted.status_code == 200
    assert client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "PICKED_UP"},
    ).status_code == 200
    assert client.post(
        f"/api/orders/{order['id']}/status",
        headers={"Authorization": f"Bearer {rider['token']}"},
        json={"status": "DELIVERED"},
    ).json()["status"] == "DELIVERED"


def test_forged_webhook_and_grounded_support_tools(api):
    client, actors, _ = api
    unauthorized = client.get("/api/orders/missing")
    assert unauthorized.status_code == 401
    assert set(unauthorized.json()) == {"error"}

    order = create_order(client, actors).json()
    assert send_payment(client, order, signature_secret="forged-secret").status_code == 401

    support = client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {actors['customers'][0]['token']}"},
        json={"question": "Where is my order?", "order_id": order["id"]},
    )
    assert support.status_code == 200
    body = support.json()
    assert body["status"] == "PLACED"
    assert "PLACED" in body["answer"]
    assert {tool["tool"] for tool in body["tool_calls"]} == {
        "lookup_order",
        "lookup_rider_location",
    }


def test_dispatch_and_accept_are_serialized_and_late_accepts_fail(api):
    client, actors, database = api
    order = ready_order(client, actors)
    dispatch_time = time.time()
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: process_one_job(database, now=dispatch_time), range(8)))

    connection = connect(database)
    try:
        offers = connection.execute(
            "SELECT * FROM offers WHERE order_id = ? AND status = 'PENDING'",
            (order["id"],),
        ).fetchall()
        assert len(offers) == 1
        offer = offers[0]
    finally:
        connection.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _: _accept_result(offer["rider_id"], offer["id"], database),
                range(2),
            )
        )
    assert sum(result == "accepted" for result in results) == 1
    assert sum(result == "rejected" for result in results) == 1


def test_timed_out_offer_is_reassigned_and_old_accept_is_rejected(api):
    client, actors, database = api
    order = ready_order(client, actors, key="timeout-key")
    now = time.time()
    assert process_one_job(database, now=now)

    connection = connect(database)
    try:
        first_offer = connection.execute(
            "SELECT * FROM offers WHERE order_id = ?", (order["id"],)
        ).fetchone()
    finally:
        connection.close()
    assert first_offer is not None

    expires_at = first_offer["expires_at"]
    with pytest.raises(DispatchFailure, match="expired"):
        accept_offer(first_offer["rider_id"], first_offer["id"], path=database, now=expires_at + 1)

    assert process_one_job(database, now=expires_at + 1.1)
    connection = connect(database)
    try:
        next_offer = connection.execute(
            """SELECT * FROM offers WHERE order_id = ? AND status = 'PENDING'""",
            (order["id"],),
        ).fetchone()
    finally:
        connection.close()
    assert next_offer is not None
    assert next_offer["rider_id"] != first_offer["rider_id"]


def test_worker_reassigns_expired_offer_without_accept_request(api):
    client, actors, database = api
    order = ready_order(client, actors, key="worker-timeout-key")
    now = time.time()
    assert process_one_job(database, now=now)

    connection = connect(database)
    try:
        first_offer = connection.execute(
            "SELECT * FROM offers WHERE order_id = ?", (order["id"],)
        ).fetchone()
    finally:
        connection.close()
    assert first_offer is not None

    assert process_one_job(database, now=first_offer["expires_at"] + 1)
    connection = connect(database)
    try:
        offers = connection.execute(
            "SELECT * FROM offers WHERE order_id = ? ORDER BY created_at",
            (order["id"],),
        ).fetchall()
    finally:
        connection.close()
    assert offers[0]["status"] == "EXPIRED"
    assert offers[1]["status"] == "PENDING"
    assert offers[1]["rider_id"] != offers[0]["rider_id"]


def test_vercel_dispatch_publish_and_same_status_retry(api, monkeypatch):
    client, actors, database = api
    monkeypatch.setenv("TOMATO_DISPATCH_BACKEND", "vercel")
    publications = []

    def publish(order_id, idempotency_key, delay=0):
        connection = connect(database)
        try:
            order = connection.execute(
                "SELECT status FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            job = connection.execute(
                "SELECT order_id FROM dispatch_jobs WHERE order_id = ?", (order_id,)
            ).fetchone()
        finally:
            connection.close()
        assert order["status"] == "READY"
        assert job is not None
        publications.append((order_id, idempotency_key, delay))

    monkeypatch.setattr("app.main.publish_dispatch", publish)
    order = create_order(client, actors, "vercel-queue-order").json()
    assert send_payment(client, order).status_code == 200
    headers = {"Authorization": f"Bearer {actors['restaurants'][0]['token']}"}

    first = client.post(
        f"/api/orders/{order['id']}/status",
        headers=headers,
        json={"status": "READY"},
    )
    retry = client.post(
        f"/api/orders/{order['id']}/status",
        headers=headers,
        json={"status": "READY"},
    )

    assert first.status_code == retry.status_code == 200
    assert publications == [
        (order["id"], f"dispatch-ready:{order['id']}", 0),
        (order["id"], f"dispatch-ready:{order['id']}", 0),
    ]


def test_dispatch_outbox_retries_failed_queue_publish(api, monkeypatch):
    client, actors, database = api
    monkeypatch.setenv("TOMATO_DISPATCH_BACKEND", "vercel")
    monkeypatch.setenv("CRON_SECRET", "cron-test-secret")

    def fail_publish(*_args, **_kwargs):
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr("app.main.publish_dispatch", fail_publish)
    order = create_order(client, actors, "vercel-outbox-order").json()
    assert send_payment(client, order).status_code == 200
    restaurant_headers = {
        "Authorization": f"Bearer {actors['restaurants'][0]['token']}"
    }
    response = client.post(
        f"/api/orders/{order['id']}/status",
        headers=restaurant_headers,
        json={"status": "READY"},
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dispatch_queue_unavailable"

    assert client.post("/api/internal/dispatch/outbox").status_code == 401
    publications = []
    monkeypatch.setattr(
        "app.queueing.publish_dispatch",
        lambda order_id, key, delay=0: publications.append((order_id, key, delay)),
    )
    outbox = client.post(
        "/api/internal/dispatch/outbox",
        headers={"Authorization": "Bearer cron-test-secret"},
    )
    assert outbox.status_code == 200
    assert outbox.json() == {"published": 1}
    assert publications == [
        (order["id"], f"dispatch-outbox:{order['id']}:0", 0)
    ]
    connection = connect(database)
    try:
        job = connection.execute(
            "SELECT published_at FROM dispatch_jobs WHERE order_id = ?",
            (order["id"],),
        ).fetchone()
    finally:
        connection.close()
    assert job["published_at"] is not None


def _accept_result(rider_id, offer_id, database):
    try:
        accept_offer(rider_id, offer_id, path=database)
        return "accepted"
    except DispatchFailure:
        return "rejected"
