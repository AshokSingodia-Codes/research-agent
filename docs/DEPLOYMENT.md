# Production Deployment Guide

## 1. Prerequisites & Required Environment Variables

| Variable | Format / Constraint | Required |
| :--- | :--- | :--- |
| `ENV` | `production` | Yes |
| `DATABASE_URL` | `postgresql+asyncpg://...` (Render `postgres://...` is auto-converted) | Yes |
| `REDIS_URL` | `rediss://...` or `redis://...` (must not be `localhost`) | Yes |
| `USE_FAKE_REDIS` | `false` | Yes |
| `API_KEY_PEPPER` | Random hex/string, **>= 16 chars** (shared across API, worker, cron) | Yes |
| `STREAM_TOKEN_SECRET` | Random hex/string, **>= 32 chars** (shared across API, worker) | Yes |
| `CHECKPOINT_HMAC_KEY` | Random hex/string, **>= 32 chars** (shared across API, worker) | Yes |
| `CORS_ORIGINS` | JSON array of allowed origins, e.g. `["https://app.example.com"]` (no `*`) | Yes |
| `ADMIN_API_KEY` | Random ops key | Recommended |
| `METRICS_TOKEN` | Random bearer token for `/metrics` | Recommended |
| `GROQ_API_KEY` / `GEMINI_API_KEY` / `ANTHROPIC_API_KEY` / `TAVILY_API_KEY` | Provider keys (configure in dashboard secrets) | At least 1 LLM key |
| `MAX_ACTIVE_RUNS_PER_USER` | Integer (default `3`) | Optional |

## 2. Ordered Production Deployment Steps (Render Blueprint)

1. **Sync Blueprint**: Connect the repository and sync `render.yaml`. This provisions:
   - `multiagent-research-db` (PostgreSQL)
   - `multiagent-research-redis` (Redis with `maxmemoryPolicy: noeviction`)
   - `research-agent-secrets` (`envVarGroup` with auto-generated `API_KEY_PEPPER`, `STREAM_TOKEN_SECRET`, `CHECKPOINT_HMAC_KEY`)
   - `multiagent-research-api` (Web service with `preDeployCommand: alembic upgrade head`, `healthCheckPath: /health`, `--timeout-graceful-shutdown 30`)
   - `multiagent-research-worker` (`python -m app.worker`, no migrations)
   - `multiagent-research-retention` (Daily cron `0 3 * * *` running `python -m app.admin purge-expired`)
2. **Set Provider Secrets & CORS**: In the Render dashboard, set `GROQ_API_KEY`, `TAVILY_API_KEY` (and any fallback provider keys), and `CORS_ORIGINS` on the API and worker.
3. **Verify Health & Readiness**:
   - `GET /health` -> `200 {"status": "ok"}`
   - `GET /ready` -> `200 {"status": "ready", "redis": "ok", "db": "ok"}`
4. **Create First User & API Key**:
   Open a shell on `multiagent-research-api` and run:
   ```bash
   python -m app.admin create-user --email admin@example.com --issue-key
   ```
5. **Run Smoke Test**:
   ```bash
   SMOKE_BASE_URL=https://<your-api-url> SMOKE_API_KEY=<issued-key> python scripts/smoke_test.py
   ```

## 3. Rollback Procedure

1. **Application Rollback**: In Render Dashboard -> **Events / Deploys**, select the previous known-good deploy and click **Rollback**.
2. **Database Schema Rollback** (only if a migration introduced breaking schema changes):
   ```bash
   alembic downgrade -1
   ```
3. **Database Point-in-Time / Dump Restore**: Follow [RUNBOOK.md](RUNBOOK.md#5-retention-cleanup--postgres-backups) to restore from Render snapshot or `pg_restore`.
