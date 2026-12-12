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

## 2. Redis Failure & Memory Policy
- Redis MUST run with `--maxmemory-policy noeviction` so stream entries, locks, and checkpoints are never silently evicted.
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

## 5. Retention Cleanup
Runs older than `RUN_RETENTION_DAYS` (default `30`) can be purged from SQL via:
```python
import asyncio
from app.db.run_repo import purge_expired_runs
asyncio.run(purge_expired_runs())
```
