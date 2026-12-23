from __future__ import annotations

import time
from typing import Any


DELAY_LIMITS_SECONDS = {
    "PLACED": 5 * 60,
    "ACCEPTED": 20 * 60,
    "READY": 5 * 60,
    "PICKED_UP": 30 * 60,
}


def classify_delay_reason(order: Any, now: float | None = None) -> str:
    timestamp = now if now is not None else time.time()
    status = order["status"]
    if status not in DELAY_LIMITS_SECONDS:
        return "no_active_delivery"
    since = {
        "PLACED": order["created_at"],
        "ACCEPTED": order["accepted_at"],
        "READY": order["ready_at"],
        "PICKED_UP": order["picked_up_at"],
    }[status]
    if since is None:
        return "insufficient_timing_data"
    if timestamp - since < DELAY_LIMITS_SECONDS[status]:
        return "within_expected_window"
    return {
        "PLACED": "payment_or_acceptance",
        "ACCEPTED": "restaurant_preparation",
        "READY": "rider_assignment",
        "PICKED_UP": "delivery_route",
    }[status]


def delay_explanation(reason: str) -> str:
    return {
        "payment_or_acceptance": "Payment or order acceptance is taking longer than expected.",
        "restaurant_preparation": "The restaurant is taking longer than expected to prepare the order.",
        "rider_assignment": "A nearby available rider has not accepted the delivery yet.",
        "delivery_route": "The delivery is taking longer than expected while en route.",
        "within_expected_window": "The order is still within its expected service window.",
        "insufficient_timing_data": "There is not enough timing data to identify a delay cause.",
        "no_active_delivery": "The order is no longer in an active delivery state.",
    }[reason]
