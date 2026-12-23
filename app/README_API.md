# API contract

All timestamps are Unix seconds. JSON amounts use the currency's major unit; payment webhook amounts must exactly equal the order total. Except for `/health`, `/docs`, `/openapi.json`, `/api/auth/token`, the payment webhook, and the opt-in evaluation hook, API routes require a JWT bearer token. Responses on errors use:

```json
{"error":{"code":"invalid_transition","message":"An order must be ACCEPTED before it can become READY."}}
```

Validation errors also include `details`, an array of field and message objects. Swagger UI is served at `/docs`.

## Actors and authentication

`POST /api/eval/actors` is available only when `TOMATO_ENABLE_EVAL=true` (or `ENABLE_EVAL_HOOKS=true`). It accepts:

```json
{"riders":2,"restaurants":1,"customers":1,"near":{"lat":19.076,"lng":72.8777},"rider_capacity":2}
```

It returns exactly the `riders`, `restaurants`, and `customers` arrays described in the evaluation contract. Evaluation riders start online at `near`; production riders must send their own location pings.

Provision production accounts with `python -m app.cli create-admin <email>` or `python -m app.cli create-user <customer|restaurant|rider> <email> [--capacity N] [--lat LAT --lng LNG]`. The commands prompt for a password and store a PBKDF2-SHA256 password hash. Provision rider coordinates or require the rider to send a location ping before dispatch can consider them online. Use `POST /api/auth/token` with `{"email":"...","password":"..."}` to obtain a one-hour JWT.

## Create and pay for an order

`POST /api/orders` requires a customer token and an `Idempotency-Key` header. Example body:

```json
{
  "restaurant_id":"<restaurant-id>",
  "items":[{"name":"Tomato special","quantity":2,"unit_price":"12.50"}],
  "delivery_lat":19.08,
  "delivery_lng":72.88
}
```

Delivery coordinates are optional as a pair; when omitted, the customer's provisioned coordinates are used. The server calculates `total`; any client-supplied total is rejected. Repeating a key with the same body returns the original order; using it for a different body returns HTTP 409.

Orders start in `PLACED` / `PENDING`. The signed mock payment webhook moves a paid order to `ACCEPTED`:

```http
POST /api/payments/webhook
X-Signature: t=<unix-seconds>,v1=<hex-HMAC-SHA256>
Content-Type: application/json
```

The HMAC is SHA-256 over the exact raw request bytes prefixed with `<t>.`, using `TOMATO_WEBHOOK_SECRET`. Timestamps more than five minutes from server time and previously processed event IDs are rejected. The event body is `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"...","amount":25.00}}`.

## State machine and dispatch

`POST /api/orders/{id}/status` accepts `{"status":"READY"|"PICKED_UP"|"DELIVERED"|"CANCELLED"}`:

| Transition | Authorized role | Condition |
| --- | --- | --- |
| `PLACED -> ACCEPTED` | payment webhook only | A valid, matching payment succeeds |
| `ACCEPTED -> READY` | The order's restaurant | Payment is `PAID` |
| `READY -> PICKED_UP` | Assigned rider | The order has been offered and accepted |
| `PICKED_UP -> DELIVERED` | Assigned rider | The order is picked up |
| `PLACED -> CANCELLED` | The order's customer | Payment is still pending |

Each `READY` transition creates a durable dispatch-queue job; the HTTP request never selects or waits for a rider. Local workers serialize offer selection and acceptance with SQLite `BEGIN IMMEDIATE`; Vercel workers use PostgreSQL transaction-scoped advisory locks. Vercel Queues delivers dispatch work asynchronously, and the persisted outbox lets the protected Cron endpoint recover a failed publish. An offer reserves one unit of rider capacity until accepted, cancelled, or expired. It expires after 30 seconds; an expired rider cannot accept it, and the worker tries the next nearest untried rider within 5 km. Riders may carry multiple active orders only up to their configured capacity.

`GET /api/riders/{id}/offers` returns `{"offers":[{"offer_id":"...","order_id":"..."}]}` for unexpired offers belonging to that rider.

## Location and live tracking

Riders send `POST /api/riders/{id}/location` every five seconds with `{"lat":19.076,"lng":72.8777}`. A ping updates one indexed latest-location row; historical pings are not accumulated. SSE clients poll that current value and receive a location event when it changes, rather than writing every ping into the event log. A rider is eligible only if the latest ping is less than 60 seconds old. Dispatch narrows candidates with indexed latitude/longitude bounds and then ranks them by Haversine distance.

`GET /api/orders/{id}` returns order state, including `id`, `status`, and `total`. Customers can read their own orders; the restaurant, assigned rider, and admins can read their authorized orders.

`GET /api/orders/{id}/track` is a Server-Sent Events stream. Connect with `Accept: text/event-stream` and a bearer token. It emits an initial `snapshot`, then `status`, `assignment`, and `location` events; location events include a refreshed `eta_seconds`. On reconnect, send the last received event ID in `Last-Event-ID`; that resumes persisted status events and starts location updates from the latest snapshot. For native browser `EventSource`, which cannot set authorization headers, use the `?token=<JWT>` query parameter only over HTTPS and avoid logging the URL.

ETA is an estimate using the latest rider location, straight-line distance through the restaurant/customer coordinates, and a nominal 5.5 m/s speed. It is `null` when required coordinates are unavailable; it is not a road-routing guarantee.

## Support and operations

`POST /api/support/ask` requires a customer JWT and accepts `{"question":"Where is my order?","order_id":"..."}`. If `order_id` is omitted, it looks up that customer's latest order. The deterministic support tools query the live order, rider location, and timestamps; response `tool_calls` show the actual tool results. Unknown orders produce no status. Delay reasons are based only on observed state and elapsed-time thresholds, not fabricated explanations.

`GET /api/ops/delays` returns active orders with the same deterministic delay-reason classifier and requires an admin JWT.

## Running tests and simulator

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest
```

Run the API and worker locally with `uvicorn app.main:app --reload` (the API runs the queue worker by default). To run a separate worker, set `TOMATO_WORKER_ENABLED=false` for the API and start `python -m app.worker` against the same database file. `python scripts/simulate.py --base-url http://127.0.0.1:8000` creates 200 orders and 100 moving riders.

## Vercel deployment and operational limits

For a Vercel deployment, set `TOMATO_DISPATCH_BACKEND=vercel`, configure `TOMATO_DATABASE_URL` (or `DATABASE_URL`/`POSTGRES_URL`) to a pooled PostgreSQL URL, and set `CRON_SECRET`. Vercel Queues is currently in beta on all plans. Vercel initializes the schema on startup. The Vercel subscriber is declared in `pyproject.toml`; do not start the continuously polling local worker in a serverless function. Normal queue delivery is immediate; the daily Cron only republishes stranded jobs as a fallback.

## Docker deployment

Copy `.env.example` to `.env`, replace both secret placeholders with values supplied by your secret manager, then run `docker compose up --build`. Production startup requires a JWT secret of at least 32 bytes and a webhook signing secret. Configure the challenge-provided webhook key directly in the isolated evaluation deployment's secret settings; it is deliberately not stored in this repository. Set `TOMATO_ENABLE_EVAL=true` only on that evaluation deployment. The API and worker share a persistent SQLite WAL database volume; the database transaction is the cross-process coordination boundary. Back up that volume and monitor worker/API logs. The Vercel deployment uses PostgreSQL for multi-instance transactional state, but its current nearest-rider query still uses indexed coordinate bounds and Haversine distance rather than PostGIS or Redis GEO.
