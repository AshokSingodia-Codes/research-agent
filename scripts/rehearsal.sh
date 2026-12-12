#!/usr/bin/env bash
set -euo pipefail

COMPOSE="docker compose -f docker-compose.prod-test.yml"

if [ ! -f .env.prod-test ]; then
  cat > .env.prod-test <<EOF
API_KEY_PEPPER=$(python3 -c "import secrets; print(secrets.token_hex(16))")
STREAM_TOKEN_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(24))")
CHECKPOINT_HMAC_KEY=$(python3 -c "import secrets; print(secrets.token_hex(24))")
ADMIN_API_KEY=$(python3 -c "import secrets; print(secrets.token_hex(16))")
METRICS_TOKEN=$(python3 -c "import secrets; print(secrets.token_hex(16))")
CORS_ORIGINS=["http://localhost:8000"]
MOCK_LLM=true
MOCK_SEARCH=true
EOF
fi

source .env.prod-test

trap '$COMPOSE down -v' EXIT

$COMPOSE up -d --build

# 1. Run Alembic migrations
$COMPOSE exec -T api alembic upgrade head

# 2. Create two users
KEY_A=$($COMPOSE exec -T api python -m app.admin create-user --email alice@rehearsal.local --issue-key | tail -n 1 | tr -d '\r')
KEY_B=$($COMPOSE exec -T api python -m app.admin create-user --email bob@rehearsal.local --issue-key | tail -n 1 | tr -d '\r')

# 3. Run smoke test with User A
SMOKE_BASE_URL="http://localhost:8000" SMOKE_API_KEY="$KEY_A" python3 scripts/smoke_test.py

# 4. Verify User B gets 404 on User A's run
RUN_ID=$(curl -sf -H "X-API-Key: $KEY_A" -H "Content-Type: application/json" \
  -d '{"question":"Rehearsal ownership and crash test"}' http://localhost:8000/v1/research | python3 -c "import sys,json; print(json.load(sys.stdin)['run_id'])")
CODE_B=$(curl -s -o /dev/null -w "%{http_code}" -H "X-API-Key: $KEY_B" "http://localhost:8000/v1/research/$RUN_ID")
test "$CODE_B" = "404"

# 5. Kill worker mid-run and restart to verify resumption
$COMPOSE kill worker
$COMPOSE up -d worker
for _ in $(seq 1 60); do
  ST=$(curl -sf -H "X-API-Key: $KEY_A" "http://localhost:8000/v1/research/$RUN_ID" | python3 -c "import sys,json; print(json.load(sys.stdin)['status'])")
  if [ "$ST" = "completed" ] || [ "$ST" = "needs_review" ]; then
    break
  fi
  sleep 2
done
test "$ST" = "completed" -o "$ST" = "needs_review"

# 6. Verify /metrics auth and real counters
M_UNAUTH=$(curl -s -o /dev/null -w "%{http_code}" http://localhost:8000/metrics)
test "$M_UNAUTH" = "401" -o "$M_UNAUTH" = "403"
curl -sf -H "Authorization: Bearer $METRICS_TOKEN" http://localhost:8000/metrics | grep -q "research_runs_total"

# 7. Verify app refuses insecure settings in production
! $COMPOSE exec -T -e USE_FAKE_REDIS=true api python -c "from app.main import validate_production_security; validate_production_security()"
! $COMPOSE exec -T -e STREAM_TOKEN_SECRET=short api python -c "from app.main import validate_production_security; validate_production_security()"
! $COMPOSE exec -T -e CORS_ORIGINS='["*"]' api python -c "from app.main import validate_production_security; validate_production_security()"

echo "Full-stack production rehearsal PASSED."
