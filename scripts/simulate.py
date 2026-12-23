from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import random
import time
import urllib.error
import urllib.request
import uuid


WEBHOOK_SECRET = os.getenv("TOMATO_WEBHOOK_SECRET")
NEAR = {"lat": 19.076, "lng": 72.8777}


def request(base_url: str, method: str, path: str, body=None, token=None, headers=None):
    request_headers = dict(headers or {})
    if body is not None:
        request_headers["Content-Type"] = "application/json"
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
    request = urllib.request.Request(
        base_url.rstrip("/") + path, data=data, headers=request_headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = response.read()
            return json.loads(payload) if payload else None
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} returned HTTP {error.code}: {detail}") from error


def sign_payment(event: dict) -> tuple[bytes, str]:
    if not WEBHOOK_SECRET:
        raise RuntimeError("Set TOMATO_WEBHOOK_SECRET before running the simulator.")
    raw = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    digest = hmac.new(
        WEBHOOK_SECRET.encode(),
        timestamp.encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return raw, f"t={timestamp},v1={digest}"


def main():
    parser = argparse.ArgumentParser(description="Create and dispatch 200 test orders.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--poll-seconds", type=int, default=180)
    args = parser.parse_args()

    actors = request(
        args.base_url,
        "POST",
        "/api/eval/actors",
        {
            "riders": args.riders,
            "restaurants": 1,
            "customers": args.orders,
            "near": NEAR,
            "rider_capacity": 2,
        },
    )
    restaurant = actors["restaurants"][0]

    for index, customer in enumerate(actors["customers"]):
        order = request(
            args.base_url,
            "POST",
            "/api/orders",
            {
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Simulator meal", "quantity": 1, "unit_price": "18.00"}],
            },
            customer["token"],
            {"Idempotency-Key": f"sim-{uuid.uuid4()}"},
        )
        event = {
            "id": f"sim-payment-{uuid.uuid4()}",
            "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": order["total"]},
        }
        raw, signature = sign_payment(event)
        webhook = urllib.request.Request(
            args.base_url.rstrip("/") + "/api/payments/webhook",
            data=raw,
            headers={"Content-Type": "application/json", "X-Signature": signature},
            method="POST",
        )
        with urllib.request.urlopen(webhook, timeout=20):
            pass
        request(
            args.base_url,
            "POST",
            f"/api/orders/{order['id']}/status",
            {"status": "READY"},
            restaurant["token"],
        )
        if (index + 1) % 25 == 0:
            print(f"Created {index + 1}/{args.orders} ready orders")

    delivered: set[str] = set()
    deadline = time.monotonic() + args.poll_seconds
    while len(delivered) < args.orders and time.monotonic() < deadline:
        for rider in actors["riders"]:
            angle = random.random() * math.tau
            offset = random.random() * 0.001
            location = {
                "lat": NEAR["lat"] + math.cos(angle) * offset,
                "lng": NEAR["lng"] + math.sin(angle) * offset,
            }
            request(
                args.base_url,
                "POST",
                f"/api/riders/{rider['id']}/location",
                location,
                rider["token"],
            )
            offers = request(
                args.base_url,
                "GET",
                f"/api/riders/{rider['id']}/offers",
                token=rider["token"],
            )["offers"]
            for offer in offers:
                accepted = request(
                    args.base_url,
                    "POST",
                    f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                    token=rider["token"],
                )
                request(
                    args.base_url,
                    "POST",
                    f"/api/orders/{accepted['order_id']}/status",
                    {"status": "PICKED_UP"},
                    rider["token"],
                )
                request(
                    args.base_url,
                    "POST",
                    f"/api/orders/{accepted['order_id']}/status",
                    {"status": "DELIVERED"},
                    rider["token"],
                )
                delivered.add(accepted["order_id"])
        print(f"Delivered {len(delivered)}/{args.orders}")
        time.sleep(1)

    if len(delivered) != args.orders:
        raise SystemExit(
            f"Timed out after {len(delivered)}/{args.orders} deliveries; "
            "check worker health, rider availability, and dispatch radius."
        )
    print(f"Successfully delivered all {args.orders} simulated orders.")


if __name__ == "__main__":
    main()
