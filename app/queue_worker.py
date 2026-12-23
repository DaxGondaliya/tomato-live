from __future__ import annotations

import asyncio
from typing import TypedDict

from vercel.queue import Topic, send, subscribe

from app.dispatch import process_one_job
from app.queueing import dispatch_schedule


class DispatchMessage(TypedDict):
    order_id: str


dispatch_topic = Topic[DispatchMessage]("tomato-dispatch")


@subscribe(
    topic=dispatch_topic,
    consumer_group="dispatch-worker",
    max_concurrency=64,
    max_attempts=12,
)
async def dispatch_order(message: DispatchMessage) -> None:
    order_id = message.get("order_id")
    if not isinstance(order_id, str) or not order_id:
        raise ValueError("Queue message must contain an order_id.")

    await asyncio.to_thread(process_one_job, order_id=order_id)
    schedule = await asyncio.to_thread(dispatch_schedule, order_id)
    if schedule is not None:
        await send(
            dispatch_topic,
            {"order_id": order_id},
            delay=schedule["delay"],
            idempotency_key=schedule["idempotency_key"],
        )
