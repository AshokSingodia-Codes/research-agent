# Operations Runbook

## 1. Dead Letter Queue (DLQ) Handling
Jobs that exceed `WORKER_MAX_DELIVERY_ATTEMPTS` (default `3`) are moved to `research:jobs:dlq`.

Inspect DLQ entries:
```bash
python -m app.worker dlq inspect
```

Requeue a specific entry or all entries back to `research:jobs`:
```bash
python -m app.worker dlq requeue <entry_id>
python -m app.worker dlq requeue
```

## 2. Redis Persistence, Failure & Memory Policy
- Redis **MUST** run on a plan with persistence enabled (**AOF** or **RDB** snapshots) AND `--maxmemory-policy noeviction` so stream entries, locks, and LangGraph checkpoints are never silently evicted or lost on restart. Without persistence, in-flight runs may be lost if Redis restarts; completed runs, reports, and traces remain durable in PostgreSQL.
- To recover abandoned or failed in-flight jobs after a Redis/worker incident, inspect and requeue the DLQ:
  ```bash
  python -m app.worker dlq inspect
  python -m app.worker dlq requeue
  ```
- If Redis becomes unreachable:
  - `/ready` returns `503` (`redis: unavailable`).
  - Rate limiters and quotas fail closed with `503`.
  - Completed runs, reports, and traces remain readable from PostgreSQL via `/v1/research/{id}*`.

## 3. Rotating Keys & Secrets
- **API Keys (Admin CLI)**:
  ```bash
  python -m app.admin create-user --email user@example.com --issue-key
  python -m app.admin issue-key --email user@example.com
  python -m app.admin revoke-key --key-id <key_id>
  ```
  Each issued key is printed to stdout once and stored only as a salted/peppered SHA-256 hash.
- **`STREAM_TOKEN_SECRET`**: Safe to rotate with a brief overlap (tokens expire in 60s).
- **`CHECKPOINT_HMAC_KEY`**: Rotate during a maintenance window when no runs are in flight (in-flight checkpoints signed with the old key will fail HMAC verification).
- **`API_KEY_PEPPER`**: Requires re-hashing or re-issuing user API keys when rotated.

## 4. Database Migrations & Rollback
Apply pending migrations:
```bash
alembic upgrade head
```

Roll back the most recent migration:
```bash
alembic downgrade -1
```

## 5. Retention Cleanup & Postgres Backups
Runs older than `RUN_RETENTION_DAYS` (default `30`) are purged daily by the Render cron job (`multiagent-research-retention`) or manually via:
```bash
python -m app.admin purge-expired
python -m app.admin purge-expired --days 30
```

### PostgreSQL Backup & Restore
- **Render Managed Postgres**: Enable automated daily backups (and point-in-time recovery on paid plans) in the Render Dashboard under **multiagent-research-db -> Backups**.
- **Manual Backup (`pg_dump`)**:
  ```bash
  pg_dump "$DATABASE_URL" --format=custom --file=research_agent_$(date +%F).dump
  ```
- **Manual Restore (`pg_restore`)**:
  ```bash
  pg_restore --clean --if-exists --no-owner --dbname="$DATABASE_URL" research_agent_YYYY-MM-DD.dump
  ```

## 6. Graceful Shutdown
- **API (`uvicorn`)**: Configured with `--timeout-graceful-shutdown 30` so in-flight HTTP requests drain for up to 30 seconds before exit.
- **Worker (`app.worker`)**: Handles `SIGINT` / `SIGTERM`, stops reading new jobs, waits for active node tasks to finish/checkpoint, and leaves any interrupted job unacked in Redis Streams for `XAUTOCLAIM` recovery by the next worker.
