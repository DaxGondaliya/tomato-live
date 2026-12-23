# Tomato Live

Order dispatch and live-tracking backend for the India AI Open 2026 brief. This repository contains a FastAPI API, a durable dispatch queue, an SSE tracking endpoint, and a load simulator. Local development uses SQLite and an in-process worker; Vercel deployments use PostgreSQL and Vercel Queues. The verified production API is [tomato-live-weld.vercel.app](https://tomato-live-weld.vercel.app), with Swagger UI at [tomato-live-weld.vercel.app/docs](https://tomato-live-weld.vercel.app/docs). The public source repository is [github.com/DaxGondaliya/tomato-live](https://github.com/DaxGondaliya/tomato-live).

## Local setup

Requirements: Python 3.12 or later.

```powershell
cd "D:\Hackathon\India AI Open 2026"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt

# Generate local-only secrets; provide the evaluator's webhook key through
# the deployment secret store on the evaluation deployment.
$env:TOMATO_JWT_SECRET = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:TOMATO_WEBHOOK_SECRET = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:TOMATO_ENABLE_EVAL = "true"
python -m uvicorn app.main:app --reload
```

Open [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) for Swagger UI. The OpenAPI schema is at `/openapi.json`. The server initializes the database at `data/tomato.sqlite3`; set `TOMATO_DATABASE_PATH` to use another path.

`.env.example` lists supported settings with placeholders, not usable credentials. The local `uvicorn` command above uses PowerShell environment variables; Uvicorn does not automatically load `.env`. Docker Compose reads `.env` for variable substitution. Never commit a filled-in `.env`, access token, or production secret.

### Test identities (no static test passwords)

When `TOMATO_ENABLE_EVAL=true`, create temporary customer, restaurant, and rider identities and receive bearer JWTs:

```powershell
$actors = Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/eval/actors `
  -ContentType "application/json" `
  -Body '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":19.076,"lng":72.8777},"rider_capacity":2}'

$customerToken = $actors.customers[0].token
$restaurantToken = $actors.restaurants[0].token
$riderToken = $actors.riders[0].token
```

Use `Authorization: Bearer <token>` for authenticated endpoints. These generated tokens are the test logins: the hook creates no reusable email/password credentials. It is disabled by default; enable it only on an isolated evaluation deployment. Production accounts can be created with `python -m app.cli create-admin <email>` or `python -m app.cli create-user <customer|restaurant|rider> <email>`.

### Run tests and simulator

```powershell
python -m pytest
```

The simulator creates 200 orders and 100 moving riders by default. It requires the API's evaluation hook and `TOMATO_WEBHOOK_SECRET` set in its own environment to the same value used by the API:

```powershell
python scripts/simulate.py --base-url http://127.0.0.1:8000
```

See [app/README_API.md](app/README_API.md) for request bodies, roles, webhook signing, state transitions, and SSE reconnection.

## Feature status

| Area | Status | Notes |
| --- | --- | --- |
| API, JWT roles, validation, consistent errors, OpenAPI | Implemented | Swagger UI at `/docs`; admin/customer/restaurant/rider roles |
| Idempotent orders and paid-order state machine | Implemented | Amounts calculated by the API; order creation idempotency scoped to customer |
| HMAC-signed payment webhook | Implemented | Raw-body signature verification, timestamp window, exact amount and event-ID replay checks |
| Async dispatch and rider capacity | Implemented | SQLite worker locally; Vercel Queues + PostgreSQL advisory locking in serverless deployments; durable outbox and 30-second offers |
| Rider location and offline detection | Implemented | Current location is overwritten in place; riders silent for 60 seconds are excluded |
| SSE tracking and ETA | Implemented | Persisted status/assignment events, live latest-location updates, approximate straight-line ETA |
| Support and operations delay reasons | Implemented | Deterministic order/location/delay tools; no generative model or unsupported status claims |
| Dispatch race/timeout tests | Implemented | `python -m pytest`; see `tests/test_api.py` |
| 200-order / 100-rider simulator | Implemented | `scripts/simulate.py`; requires an active API and dispatch worker |
| Two-order route batching, surge pricing, road-routing ETA | Not implemented | Explicitly outside the current feature set |
| Multi-instance dispatch and persistence | Deployed | Neon PostgreSQL with transaction-scoped advisory locks and Vercel Queues; location lookup uses indexed coordinate bounds, not PostGIS/Redis GEO |
| Public live API deployment | Deployed and verified | Production health, OpenAPI, idempotency, signed payment, rider dispatch/acceptance, and SSE location/ETA smoke checks passed |

## Deployment

### Vercel (serverless deployment)

Import `DaxGondaliya/tomato-live` as a FastAPI project with the repository root as the project root. Before deploying, configure a PostgreSQL integration (Neon is suitable). Vercel Queues is currently in beta on all plans; the Python subscriber is registered in `pyproject.toml`. Use the pooled PostgreSQL connection URL; set it as `TOMATO_DATABASE_URL` (or expose it as `DATABASE_URL`/`POSTGRES_URL`). The application initializes its schema on startup.

Set these environment variables in Vercel, never in source control:

| Variable | Value |
| --- | --- |
| `ENVIRONMENT` | `production` |
| `TOMATO_JWT_SECRET` | A newly generated random value of at least 32 bytes |
| `TOMATO_WEBHOOK_SECRET` | The webhook secret supplied for the evaluation deployment |
| `TOMATO_ENABLE_EVAL` | `true` for the isolated evaluation deployment |
| `TOMATO_DISPATCH_BACKEND` | `vercel` |
| `TOMATO_DATABASE_URL` or `DATABASE_URL` | Pooled PostgreSQL connection URL from the database integration |
| `CRON_SECRET` | A separate randomly generated value for the outbox retry endpoint |

Normal dispatch is queued as soon as an order becomes `READY`. The Vercel subscriber handles rider selection and schedules the 30-second offer timeout or five-second no-rider retry. A daily Vercel Cron schedule retries stranded outbox records as a fallback; queue delivery, not Cron, is the normal dispatch path. The cron endpoint is protected by `CRON_SECRET`. Review Vercel's current Queues beta limits for the selected plan.

After deployment, verify `/health`, `/docs`, evaluation actor creation, payment signing, rider offer acceptance, and SSE tracking from an incognito browser. SSE clients should reconnect because serverless function duration is bounded.

### Docker Compose (single-host deployment)

Use Docker Compose on a host with Docker installed. Supply secrets through the host's environment or an untracked `.env` file, then run:

```powershell
$env:TOMATO_JWT_SECRET = "<at-least-32-random-bytes-from-your-secret-manager>"
$env:TOMATO_WEBHOOK_SECRET = "<challenge-provided-webhook-key>"
$env:TOMATO_ENABLE_EVAL = "true"
docker compose up --build
```

The API listens on port 8000; Compose runs the API and dispatch worker as separate services sharing one persistent SQLite volume. Configure the challenge-provided webhook key in the evaluation deployment's secret settings, never in a tracked file. Set `TOMATO_ENABLE_EVAL=false` outside that isolated deployment. See [`.env.example`](.env.example) and [ARCHITECTURE.md](ARCHITECTURE.md).

## AI usage log

- **2026-12-24 — GitHub Copilot:** assisted with the initial backend, tests, simulator, and documentation; implementation and test results were reviewed in the development session.
- **2026-12-24 — GitHub Copilot:** assisted with PostgreSQL/Vercel Queues deployment support and focused retry tests; no runtime external AI service is used.
- **Runtime AI behavior:** none. `/api/support/ask` calls the named deterministic tools `lookup_order`, `lookup_rider_location`, and `classify_delay_reason`; responses are grounded in the database rather than generated by an external model.
