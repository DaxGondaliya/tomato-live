# Architecture

Tomato Live is a modular FastAPI application with a separately runnable dispatch worker. HTTP handlers write orders and queue jobs; rider selection happens asynchronously, not in the request that marks an order ready.

## Component diagram

```mermaid
flowchart LR
    Customer[Customer app] -->|JWT / order and support API| API[FastAPI API]
    Restaurant[Restaurant app] -->|JWT / status API| API
    Rider[Rider app] -->|JWT / location and offer API| API
    API -->|enqueue READY order in same transaction| DB[(SQLite WAL database)]
    Worker[Dispatch worker] -->|poll durable jobs| DB
    Worker -->|nearest rider offer / capacity reservation| DB
    Payment[Mock payment provider] -->|timestamped HMAC webhook| API
    API -->|SSE snapshot, status, location, ETA| Customer
    API -->|latest location and ordered tracking events| DB
```

The API and worker are separate Compose services but one deployable application. They share the same persistent SQLite database. In local development, the API process can run the worker loop itself. SSE streams are served by the API and poll the latest rider row; status and assignment events are replayed from the event table.

## Request and dispatch flows

1. A customer creates an order with an `Idempotency-Key`. The API calculates the total, stores the order as `PLACED` / `PENDING`, and persists a customer-scoped idempotency record in one transaction.
2. The payment endpoint verifies the signature against the exact raw request bytes and checks its timestamp before parsing the event. In one transaction, it rejects reused event IDs and mismatched amounts, records the event, and changes a paid order to `ACCEPTED`.
3. The restaurant changes a paid order to `READY`. The API writes a durable dispatch job in the same transaction as the status transition, then returns without selecting or waiting for a rider.
4. A worker claims due work inside `BEGIN IMMEDIATE`. It filters riders whose latest ping is under 60 seconds old, applies a 5 km bounding box and Haversine distance ordering, and considers current active deliveries plus live offer reservations against rider capacity.
5. The nearest untried eligible rider gets a 30-second `PENDING` offer. The offer reserves one carrying slot. If it expires, the next worker iteration expires it and queues the order for the next untried rider. Acceptance is serialized in another write transaction and checks ownership, expiry, rider freshness, capacity, and that the order is still ready and unassigned. An expired offer cannot assign its rider.
6. The assigned rider's status and latest coordinates are exposed to authorized order subscribers through SSE. Status/assignment events have ordered IDs for reconnect; the stream reads the current location row and emits updates without storing every five-second ping as history.

## Data model

```mermaid
erDiagram
    USERS ||--o{ ORDERS : customer
    USERS ||--o{ ORDERS : restaurant
    USERS ||--o{ ORDERS : assigned_rider
    USERS ||--o{ OFFERS : receives
    ORDERS ||--o{ OFFERS : offered_for
    ORDERS ||--o| DISPATCH_JOBS : queued_as
    ORDERS ||--o{ TRACKING_EVENTS : emits
    ORDERS ||--o{ IDEMPOTENCY_RECORDS : created_with

    USERS {
        string id PK
        string role
        int capacity
        float lat
        float lng
        float last_seen_at
        string email
        string password_hash
    }
    ORDERS {
        string id PK
        string customer_id FK
        string restaurant_id FK
        string assigned_rider_id FK
        string status
        string payment_status
        int total_cents
        json items_json
        float delivery_lat
        float delivery_lng
    }
    OFFERS {
        string id PK
        string order_id FK
        string rider_id FK
        string status
        float expires_at
    }
    DISPATCH_JOBS {
        string order_id PK_FK
        float available_at
        int attempts
    }
    IDEMPOTENCY_RECORDS {
        string customer_id PK_FK
        string idempotency_key PK
        string request_hash
        string order_id FK
    }
    PAYMENT_EVENTS {
        string id PK
        string body_hash
        float received_at
    }
    TRACKING_EVENTS {
        int id PK
        string order_id FK
        string event_type
        json payload_json
        float created_at
    }
```

`users` retains one indexed latest location per rider instead of an unbounded ping history. `orders.total_cents` uses integer minor units. A single `assigned_rider_id` stores the assignment; offers carry pending, accepted, expired, or cancelled state. A unique payment event ID and `(customer_id, idempotency_key)` key make retries explicit. Dispatch jobs use `order_id` as their primary key to avoid duplicate queue entries for one order.

## Security and authorization

- API tokens are signed HS256 JWTs with role, subject, and expiry claims; the account and its current role are checked on each request. Production startup requires a JWT secret of at least 32 bytes.
- Account passwords are stored as salted PBKDF2-SHA256 hashes.
- Webhook signatures cover `<timestamp>.<raw-body>`, use constant-time comparison, and are limited to a five-minute clock window. Payment event IDs are persisted atomically with the order update.
- The evaluation-actor endpoint is off by default. Keep it confined to an isolated evaluation deployment; it creates bearer tokens without password provisioning.
- Keep real JWT and webhook secrets in deployment secret storage. `.env.example` contains placeholders only.
- Customers, restaurants, and riders can access only their permitted orders. Rider location and offer endpoints are bound to the rider identity in the JWT.

## Trade-offs and scaling limits

**SQLite WAL instead of PostgreSQL/Redis.** This keeps the hackathon project easy to run and gives both API and worker a real durable shared job store. `BEGIN IMMEDIATE` serializes offer selection and acceptance across API/worker processes sharing the same database, making the single-assignment and capacity checks atomic. SQLite is not a multi-host distributed database: deploy one shared local volume and do not put the WAL database on an arbitrary network filesystem. For multiple application hosts or higher write throughput, migrate transactional state to PostgreSQL with row locks/unique constraints and move location indexing to PostGIS or Redis GEO.

**Bounding-box location search instead of a dedicated GEO service.** The rider table has a composite lookup index on role, latitude, and last-seen time; dispatch narrows candidates in SQL before computing exact Haversine distance and applying the 5 km radius. This avoids one permanent row per ping, but a large, dense rider fleet should use a spatial index and measured query plans.

**Database queue instead of a broker.** The dispatch job is committed with the `READY` transition and survives worker restarts. Workers poll at short intervals and process one job per transaction. This is simple and reliable for the single-host demo; a broker-backed queue and explicit worker leasing are a better fit for high-volume multi-host operation.

**SSE instead of WebSockets.** Tracking is server-to-client, so SSE supports one-way updates and `Last-Event-ID` replay with fewer connection semantics. The API polls current rider location for each subscriber and currently has no cross-instance pub/sub; use Redis Pub/Sub or a managed event gateway if the API is horizontally scaled.

**Approximate ETA.** ETA uses Haversine distance and a nominal speed, routed through the restaurant before pickup and directly to the customer after pickup. It is transparent and coordinate-based, not traffic-aware navigation; production ETAs should use a routing provider and measured travel times.

**No order batching or surge pricing.** Offers assign one order at a time and rider capacity is enforced per active order. Route batching and surge-aware scoring are intentionally not claimed as implemented.
