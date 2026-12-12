# Research Agent

[![CI](https://github.com/AshokSingodia-Codes/research-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/AshokSingodia-Codes/research-agent/actions/workflows/ci.yml)

A production-ready multi-agent research platform built with **FastAPI**, **LangGraph**, **Redis Streams**, and **PostgreSQL** (SQLAlchemy 2 async + Alembic).

## Architecture

```mermaid
flowchart LR
    Client["Client / Browser UI"] -->|X-API-Key| API["FastAPI API (/v1/research)"]
    API -->|Auth & Quotas| DB["PostgreSQL (users, api_keys, runs, reports, trace_steps)"]
    API -->|XADD research:jobs| Redis["Redis 7 (Streams, Locks, Checkpoints, Rate Limits, SSE)"]
    Worker["ResearchStreamWorker (python -m app.worker)"] -->|XREADGROUP| Redis
    Worker -->|LangGraph Checkpoints| Redis
    Worker -->|Persist Runs/Reports/Traces| DB
    Worker -->|Search & Fetch (SSRFSafeTransport)| Web["Web / PDFs / Academic APIs"]
    Prometheus["Prometheus"] -->|Bearer METRICS_TOKEN| API
```

## Key Features

- **Per-User Auth & Ownership**: API keys are stored hashed (`SHA-256` + `API_KEY_PEPPER`) and verified in constant time. Every `/v1/research/{id}*` route enforces run ownership and returns `404` for non-owned runs.
- **Fail-Closed Production Startup**: `ENV=production` refuses to start if `USE_FAKE_REDIS=true`, `REDIS_URL` is missing or localhost, `STREAM_TOKEN_SECRET` or `CHECKPOINT_HMAC_KEY` is `< 32` chars, `API_KEY_PEPPER` is `< 16` chars, or `CORS_ORIGINS` contains `*`. Rate limiters fail closed (`503`) on Redis errors.
- **Quotas & Rate Limits**: Sliding-window per-user rate limits (120 req/min general, 10 req/min research dispatch) plus daily run count (`DAILY_RUN_LIMIT`) and daily USD cap (`DAILY_USD_CAP`).
- **Single Execution Path**: The API validates, persists, and enqueues to Redis Streams; `app.worker` (`python -m app.worker`) is the sole workflow executor with distributed locks, heartbeats, `XAUTOCLAIM` recovery, cancellation checks at every node boundary, and Dead Letter Queue (`research:jobs:dlq`).
- **Durable SQL Persistence**: Run history, reports, and incremental step traces persist in PostgreSQL/SQLite beyond Redis TTL expiry, with configurable retention (`RUN_RETENTION_DAYS`).
- **Citation Grounding & Security**: Runtime lexical NLI claim-support verification against `CITATION_COVERAGE_THRESHOLD`, prompt-injection sanitization with `<untrusted_source_content>` delimiters, and `SSRFSafeTransport` with connect-time peer-IP checks, per-hop redirect validation, and 2 MB HTML/PDF caps.
- **Observability**: Structured JSON logging (`request_id`, `run_id`, `user_id`, `node`), real Prometheus metrics at `/metrics`, `/health` (liveness), `/ready` (Redis + DB readiness), and optional Sentry/OpenTelemetry hooks.

## API (`/v1/research`)

All endpoints require `X-API-Key` (except `/health`, `/ready`, and SSE `/stream` with a single-use `owner_id`-scoped `?token=` from `POST /v1/research/{id}/stream-token`). Legacy `/research/*` paths remain available as deprecated aliases.

| Method | Path | Description |
| :--- | :--- | :--- |
| `GET` | `/v1/research` | Paginated, owner-scoped run list (`?status=&limit=20&offset=0`) |
| `POST` | `/v1/research` | Submit a research question (supports `Idempotency-Key` header) |
| `GET` | `/v1/research/{id}` | Get run status, progress, and report |
| `GET` | `/v1/research/{id}/trace` | Get ordered step traces, tokens, cost, and latency |
| `GET` | `/v1/research/{id}/report.md` | Export Markdown report |
| `GET` | `/v1/research/{id}/report.html` | Export HTML report |
| `GET` | `/v1/research/{id}/run.json` | Export full run bundle |
| `POST` | `/v1/research/{id}/stream-token` | Mint a 60s single-use SSE stream token |
| `GET` | `/v1/research/{id}/events` | SSE progress stream (`Last-Event-ID` replay) |
| `POST` | `/v1/research/{id}/approve` | Approve paused `awaiting_approval` run |
| `POST` | `/v1/research/{id}/reject` | Reject paused `awaiting_approval` run (`409` if terminal) |
| `POST` | `/v1/research/{id}/cancel` | Cancel an active run |
| `DELETE` | `/v1/research/{id}` | Delete run from Redis and SQL DB |
| `GET` | `/health` | Minimal liveness probe (`{"status": "ok"}`) |
| `GET` | `/ready` | Dependency readiness probe (Redis + DB) |
| `GET` | `/metrics` | Prometheus metrics (requires `ADMIN_API_KEY` or `METRICS_TOKEN`) |

## Quick Start (Local Development / Run Locally in 2 Minutes)

Run the API + worker locally in 2 minutes using Mock LLM/Search mode (no external provider keys required):

```bash
pip install -r requirements/dev.txt
cp .env.example .env
# Set ENV=development, USE_FAKE_REDIS=true, MOCK_LLM=true, MOCK_SEARCH=true
# and set DATABASE_URL=sqlite+aiosqlite:///./local.db
alembic upgrade head
# Create a user and issue an API key (printed once)
python -m app.admin create-user --email you@example.com --issue-key
# Start API and Worker (in two terminals)
uvicorn app.main:app --reload
python -m app.worker
```

Or with Docker Compose (`docker-compose.yml` starts Redis, Postgres, migrations, API, and Worker):

```bash
docker compose up -d --build
docker compose run --rm api python -m app.admin create-user --email demo@example.com --issue-key
```

To run the optional Streamlit UI locally:

```bash
pip install -r requirements/ui.txt && streamlit run ui/app.py
```

For interview prep, 60-second pitch, 5-minute demo script, and Q&A, see [docs/INTERVIEW.md](docs/INTERVIEW.md).

Run tests, lint, and typecheck:

```bash
ruff check app
ruff format --check app
mypy app --ignore-missing-imports
pytest --cov=app --cov-fail-under=80
```

## Deployment

- **Docker Compose**: `docker compose up --build` starts Redis (`--maxmemory-policy noeviction`), API, Worker (`python -m app.worker`), and optional UI.
- **Render**: Configured in `render.yaml` with PostgreSQL (`databases:` + shared `envVarGroups`), `preDeployCommand: alembic upgrade head` on the API service, `healthCheckPath: /health`, and `maxmemoryPolicy: noeviction`.
- **Database Migrations**: Run `alembic upgrade head` before starting API/Worker in production.

## User & API Key Management (`app.admin`)

```bash
python -m app.admin create-user --email alice@example.com --issue-key
python -m app.admin issue-key --email alice@example.com
python -m app.admin revoke-key --key-id key_123456abcdef
```

## Frontend Known Limitation

- The browser dashboard (`static/js/app.js`) stores the API key **in memory only** (never in `localStorage` or cookies) to prevent XSS exfiltration across sessions. Users must re-enter their API key on page reload.

## Smoke Test

Verify a live deployment against `/health`, `/ready`, `/metrics` auth, and a full `/v1/research` run:

```bash
BASE_URL=https://your-api.onrender.com API_KEY=ra_... python scripts/smoke_test.py
```

## Environment Variables

See [`.env.example`](.env.example) for the complete list, including `ENV`, `DATABASE_URL`, `REDIS_URL`, `API_KEY_PEPPER`, `ADMIN_API_KEY`, `METRICS_TOKEN`, `STREAM_TOKEN_SECRET`, `CHECKPOINT_HMAC_KEY`, `CORS_ORIGINS`, `DAILY_RUN_LIMIT`, `DAILY_USD_CAP`, `RUN_RETENTION_DAYS`, and `SENTRY_DSN`.

## Additional Documentation

- [Security Threat Model](docs/SECURITY.md)
- [Operations Runbook](docs/RUNBOOK.md)
- [Prometheus Alert Rules](docs/ALERTS.md)
- [Contributing](CONTRIBUTING.md)
