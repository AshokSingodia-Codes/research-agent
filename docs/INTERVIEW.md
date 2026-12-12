# Research Agent — Interview & Demo Pack

## 1. 60-Second Project Pitch

**Problem:** Most LLM agent demos run LangGraph synchronously inside an HTTP request handler, store state only in memory or short-lived Redis keys, share a single static API key, trust fetched web pages as raw prompt text, and have no SSRF protection, budget enforcement, or crash recovery.

**Architecture:** `research-agent` is a production-hardened multi-agent research platform built with **FastAPI**, **LangGraph**, **Redis Streams**, and **PostgreSQL** (SQLAlchemy 2 async + Alembic). The API validates requests, enforces per-user auth/quotas/concurrency limits, persists durable run metadata to Postgres, and enqueues jobs onto a Redis Stream (`research:jobs`). A dedicated `ResearchStreamWorker` (`python -m app.worker`) consumes jobs via consumer groups (`XREADGROUP` + `XAUTOCLAIM`), executes the LangGraph state machine (Planner → Research Specialists → Critic → Writer/Revision) with Redis HMAC-signed checkpoints after every node, and persists reports and incremental step traces back to Postgres.

**What makes it production-grade:** Fail-closed startup in `ENV=production`, per-user SHA-256+pepper API keys with `404` ownership isolation, connect-time SSRF protection (`SSRFSafeTransport`), prompt-injection delimiters + strict Pydantic repair loops, runtime citation grounding, per-provider circuit breakers, Dead Letter Queue (`research:jobs:dlq`) inspection/requeue, real `prometheus_client` metrics, and an automated CI pipeline (ruff, mypy, 81%+ test coverage, `pip-audit`, `gitleaks`, Docker build, and Trivy).

---

## 2. Architecture Diagram

```mermaid
flowchart LR
    Client["Client / Web UI"] -->|"X-API-Key / Idempotency-Key"| API["FastAPI API (/v1/research)"]
    API -->|"Auth, Ownership, Quotas, Runs"| DB[("PostgreSQL (users, api_keys, runs, reports, trace_steps)")]
    API -->|"XADD research:jobs / Rate Limits"| Redis[("Redis 7 (Streams, Locks, Checkpoints, SSE)")]
    API -->|"SSE /events?token=..."| Client
    Worker["ResearchStreamWorker (python -m app.worker)"] -->|"XREADGROUP / XAUTOCLAIM / DLQ"| Redis
    Worker -->|"HMAC Checkpoints & Step Traces"| DB
    Worker -->|"Circuit Breaker + Fallback"| LLMs["LLM Providers (Groq, Anthropic, OpenAI, Fake)"]
    Worker -->|"SSRFSafeTransport (Web / PDF)"| Tools["Search & Fetch (Tavily, arXiv, OpenAlex, Semantic Scholar)"]
    Prom["Prometheus"] -->|"GET /metrics (Bearer METRICS_TOKEN)"| API
    API -.->|"Optional DSN"| Sentry["Sentry / OpenTelemetry"]
    Worker -.->|"Optional DSN"| Sentry
```

---

## 3. Production Hardening Matrix

| Area | Problem Found | Fix Implemented | Evidence (Tests / CI) |
| :--- | :--- | :--- | :--- |
| **Auth & Ownership** | Single shared `API_KEY`; raw key used as `caller_id` and in Redis keys; no ownership checks | Per-user `SHA-256 + API_KEY_PEPPER` hashed keys in `api_keys` table; `owner_id` on every run; every `/v1/research/{id}*` and `/research/{id}*` returns `404` for other users; `ADMIN_API_KEY` for ops | `tests/unit/test_phase1_security.py`, `tests/unit/test_step2_hardening_claims.py` |
| **Metrics & Probes** | Unauthenticated fake `/metrics`; `/health` leaked config | Minimal `GET /health` (`{"status": "ok"}`); `GET /ready` (Redis + DB check, `503` on failure); `GET /metrics` protected by `METRICS_TOKEN` or `ADMIN_API_KEY` using `prometheus_client` | `tests/unit/test_phase4_observability.py`, `tests/unit/test_step2_hardening_claims.py` |
| **CORS** | `allow_origin_regex` allowed `*.vercel.app` and localhost in production | Removed wildcard regex when `ENV=production`; restricted to explicit `CORS_ORIGINS` list, methods, and headers; startup rejects `"*"` in production | `app/main.py`, `tests/unit/test_step2_hardening_claims.py` |
| **Fail-Closed Config** | `ENV` defaulted permissive; hardcoded fallback stream-token secret; rate limiter passed through on Redis error | `ENV` defaults to `"production"`; startup raises on `USE_FAKE_REDIS=true`, localhost/missing `REDIS_URL`, missing `DATABASE_URL`, `<32` char secrets, `<16` char pepper, or `"*"` CORS; rate limiters/quotas return `503` on Redis error | `app/main.py`, `app/api/auth.py`, `tests/unit/test_step2_hardening_claims.py` |
| **SSRF Protection** | Needed uniform enforcement across all HTTP clients, redirects, and PDFs | `SSRFSafeTransport` connect-time peer-IP check blocking private/loopback/link-local/metadata IPs; per-hop redirect re-validation; 2 MB cap and content-type checks on HTML and PDFs | `app/tools/fetch_extract.py`, `tests/unit/test_ssrf.py` |
| **Prompt Injection** | Untrusted web/PDF text passed directly into prompts | Sanitizer neutralizes instruction-like patterns; prompts wrap external content in `<untrusted_source_content>` delimiters with explicit data-only instructions; strict Pydantic validation with bounded repair | `app/services/sanitizer.py`, `app/prompts/*.md`, `tests/unit/test_phase2_quality.py` |
| **Citation Grounding** | `validate_citations` only checked cited IDs/URLs existed; threshold mismatch (`0.70` vs `0.80`) | Added runtime lexical claim-support check (`citation_validator.py`), flagged/removed unsupported claims, unified threshold on `settings.citation_coverage_threshold` | `app/services/citation_validator.py`, `tests/unit/test_citation_validator.py`, `tests/unit/test_phase2_quality.py` |
| **Single Execution Path** | 3 duplicated workflow runners (`routes.py`, `persistence/worker.py`, `app/worker.py`) + `.fake_redis.json` disk snapshot | Removed duplicated runners and `.fake_redis.json` from production code; API enqueues to Redis Stream; `app/worker.py` is sole executor | `app/api/routes.py`, `app/worker.py`, `tests/unit/test_phase3_architecture.py` |
| **Durable Storage & Retention** | Redis-only state (24h TTL) lost run history and reports on expiry | Added PostgreSQL (`users`, `api_keys`, `runs`, `reports`, `trace_steps`) via SQLAlchemy 2 async + Alembic; incremental per-step trace persistence; `python -m app.admin purge-expired` + Render daily cron; `DELETE` purges DB + Redis | `app/db/models.py`, `app/db/run_repo.py`, `render.yaml`, `tests/unit/test_phase3_architecture.py` |
| **Worker Reliability** | Needed crash/hang resilience and provider fault isolation | Graceful `SIGTERM` checkpointing, `XAUTOCLAIM` stale-lock recovery, max delivery attempts to `research:jobs:dlq`, `dlq inspect`/`requeue` CLI, per-provider circuit breakers with backoff/jitter, cancellation check at every node boundary | `app/worker.py`, `app/llm/client.py`, `tests/chaos/test_sigkill_recovery.py`, `tests/unit/test_step2_hardening_claims.py` |
| **CI/CD & Supply Chain** | CI only ran basic tests without typechecking, security scans, or coverage gate | `.github/workflows/ci.yml`: `ruff check` + `ruff format --check`, `mypy`, `pytest --cov=app --cov-fail-under=80`, `pytest -m "chaos or e2e or redis_real"`, `pip-audit` on hash-locked `runtime.lock`, `gitleaks`, Docker build, and `trivy` | `.github/workflows/ci.yml`, `.github/workflows/deploy.yml` |

---

## 4. 5-Minute Live Demo Script

Set your environment variables first:

```bash
export BASE_URL="https://<your-render-api-url>"   # or http://localhost:8000 locally
export API_KEY="<your-ra-user-key>"
export METRICS_TOKEN="<your-metrics-token>"
```

1. **Liveness & Readiness (30s):**
   ```bash
   curl -s "$BASE_URL/health"
   # {"status":"ok"}
   curl -s "$BASE_URL/ready"
   # {"status":"ready","redis":"ok","db":"ok"}
   ```
2. **Auth Failure vs Success & Ownership Isolation (45s):**
   ```bash
   # Unauthenticated -> 401
   curl -i -s "$BASE_URL/v1/research" | head -n 1
   # Unauthenticated /metrics -> 401
   curl -i -s "$BASE_URL/metrics" | head -n 1
   # Authenticated run list -> 200
   curl -s -H "X-API-Key: $API_KEY" "$BASE_URL/v1/research"
   ```
3. **Submit a Research Run with Idempotency-Key (30s):**
   ```bash
   RUN_JSON=$(curl -s -X POST "$BASE_URL/v1/research" \
     -H "Content-Type: application/json" \
     -H "X-API-Key: $API_KEY" \
     -H "Idempotency-Key: demo-run-001" \
     -d '{"question":"Compare Raft and Paxos consensus trade-offs in distributed databases"}')
   echo "$RUN_JSON"
   RUN_ID=$(echo "$RUN_JSON" | python -c "import sys,json; print(json.load(sys.stdin)['run_id'])")
   ```
4. **Stream Progress via Scoped Stream Token (45s):**
   ```bash
   STREAM_TOKEN=$(curl -s -X POST "$BASE_URL/v1/research/$RUN_ID/stream-token" \
     -H "X-API-Key: $API_KEY" | python -c "import sys,json; print(json.load(sys.stdin)['token'])")
   curl -N "$BASE_URL/v1/research/$RUN_ID/events?token=$STREAM_TOKEN"
   ```
5. **View Cited Report & Step Trace (45s):**
   ```bash
   curl -s -H "X-API-Key: $API_KEY" "$BASE_URL/v1/research/$RUN_ID/report.md" | head -n 40
   curl -s -H "X-API-Key: $API_KEY" "$BASE_URL/v1/research/$RUN_ID/trace" | head -n 30
   ```
6. **Crash Recovery (SIGKILL Mid-Run) — Local/Chaos Demo (45s):**
   ```bash
   pytest -m chaos --no-cov -v
   # Kills worker subprocess mid-run with SIGKILL, starts replacement worker,
   # and proves completed nodes are not re-executed (Redis checkpoints + XAUTOCLAIM).
   ```
7. **Prometheus Metrics & CI Green (30s):**
   ```bash
   curl -s -H "Authorization: Bearer $METRICS_TOKEN" "$BASE_URL/metrics" | grep -E "research_runs|http_requests" | head -n 20
   ```
   Show the GitHub Actions CI tab (`lint`, `typecheck`, `test`, `security`) all green.

---

## 5. Known Limitations & Next Steps

1. **Lexical citation grounding:** `app/services/citation_validator.py` uses a fast lexical/token-overlap first-pass filter for claim support rather than a cross-encoder NLI or LLM-based entailment verifier. Next step: add an optional async NLI/LLM verifier for high-stakes runs.
2. **In-memory frontend API key:** `static/js/app.js` keeps the user's API key in memory only (no `localStorage`), so reloading the browser tab requires re-entering the key. Next step: exchange for an `HttpOnly` session cookie via a login endpoint.
3. **Redis persistence depends on hosting tier:** Redis Streams and checkpoints require AOF/RDB persistence on the Redis plan (`noeviction` policy is configured in `render.yaml` and `docker-compose.yml`). An ephemeral free-tier Redis restart loses in-flight queue/checkpoint state (completed runs remain in Postgres).
4. **No formal load test yet:** Functional, integration, E2E, and SIGKILL chaos tests are automated, but sustained high-concurrency load testing (e.g., Locust/k6 against multi-worker Postgres + Redis) has not been executed yet.

---

## 6. 12 Likely Interview Questions & Concise Answers

1. **Why Redis Streams instead of Celery or RQ?**
   Redis Streams gives us consumer groups (`XREADGROUP`), explicit `XACK`, `XPENDING`/`XAUTOCLAIM` stale-message recovery without a separate broker, and natural integration with Redis locks, rate limits, and SSE pub/sub—all in one dependency.
2. **How do you prevent SSRF in web/PDF fetching?**
   `SSRFSafeTransport` resolves and validates peer IPs at connect time (blocking loopback, RFC1918 private, link-local, and cloud metadata ranges like `169.254.169.254`), disables automatic blind redirects so every hop is re-validated, and enforces content-type and 2 MB size caps on both HTML and PDFs.
3. **How does a run resume after a worker crashes (`SIGKILL`)?**
   Every LangGraph node writes an HMAC-SHA256-signed checkpoint to Redis keyed by `run_id`. When a worker dies mid-run, its consumer lease expires, a healthy worker reclaims the message via `XAUTOCLAIM`, reloads the latest verified checkpoint, and resumes from the next uncompleted node without replaying finished work.
4. **How do you prevent prompt injection from untrusted web pages?**
   Extracted text passes through `app/services/sanitizer.py`, is wrapped in explicit `<untrusted_source_content>` delimiters with instructions treating it strictly as data, and all LLM outputs are validated against strict Pydantic schemas with bounded repair attempts.
5. **Why use both PostgreSQL and Redis? What are the trade-offs?**
   Redis handles high-churn ephemeral coordination (Streams, locks, sliding-window rate limits, checkpoints, SSE replay), while Postgres stores durable relational state (users, hashed API keys, runs, reports, incremental trace steps) that must survive Redis TTL expiry. The trade-off is maintaining two stores and dual-writing run status/traces, mitigated by clear ownership boundaries and a unified `DELETE` + retention cron.
6. **How are API keys stored and verified?**
   Keys are prefixed (`ra_...`), hashed with `SHA-256(pepper + raw_key)` using `API_KEY_PEPPER`, and compared with `hmac.compare_digest`. Raw keys are printed once by `python -m app.admin` and never stored, logged, or used in Redis key names.
7. **Why return `404` instead of `403` on unauthorized run access?**
   Returning `404` prevents run-ID enumeration: an attacker cannot distinguish between a non-existent `run_id` and another user's `run_id`.
8. **What does "fail-closed" mean in this system?**
   In `ENV=production`, the app refuses to boot if Redis is fake or localhost, `DATABASE_URL` is missing, secrets are under 32 chars, `API_KEY_PEPPER` is missing/short, or `CORS_ORIGINS` contains `*`. At runtime, rate limiters and daily quotas return `503` if Redis is unreachable instead of letting unthrottled traffic through.
9. **How do you bound LLM cost and runaway loops?**
   Three layers: per-user daily run count (`DAILY_RUN_LIMIT`), daily USD cap (`DAILY_USD_CAP`), per-user concurrent active run cap (`MAX_ACTIVE_RUNS_PER_USER`, HTTP `429`), plus per-run budget caps (`MAX_TOKENS_PER_RUN`, `MAX_COST_USD_PER_RUN`) and bounded revision loops in the graph.
10. **How do you handle LLM provider outages?**
    `LLMClient` wraps providers in per-provider circuit breakers with exponential backoff + jitter and automatic fallback across configured providers (e.g., Groq → Anthropic → OpenAI). Repeatedly failing jobs move to `research:jobs:dlq` after max delivery attempts for operator inspection/requeue.
11. **How do you stream progress securely to browsers without exposing `X-API-Key` in URLs?**
    The client calls `POST /v1/research/{id}/stream-token` with `X-API-Key` in a header. The API verifies ownership and mints a 60-second single-use HMAC token embedding `run_id` and `owner_id`, which the browser passes to `GET /v1/research/{id}/events?token=...`.
12. **How would you scale this to 10x traffic?**
    Run multiple stateless API replicas behind a load balancer (`UVICORN_WORKERS`), horizontally scale `ResearchStreamWorker` replicas in the same Redis consumer group, move Postgres to a managed primary + connection pooler (PgBouncer), move heavy embeddings/vector search out-of-process, and use Redis Sentinel/Cluster with AOF persistence.
