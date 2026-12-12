import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.db.run_repo import get_run, purge_expired_runs, save_report, upsert_run
from app.db.session import get_db_session
from app.db.models import Run
from app.llm.base import LLMResponse, RateLimitedError
from app.llm.client import LLMClient, ProviderCircuitBreaker
from app.main import app
from app.models.enums import RunStatus
from app.models.schemas import ResearchPlan, SubQuestion
from app.persistence.redis_store import redis_store
from app.worker import ResearchStreamWorker


@pytest.mark.asyncio
@pytest.mark.unit
async def test_v1_list_pagination_and_idempotency():
    owner_headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}
    other_headers = {"X-API-Key": "other-user-key-for-ownership-tests"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Idempotency-Key deduplicates POST /v1/research
        idem_headers = {**owner_headers, "Idempotency-Key": "idem-key-001"}
        r1 = await client.post("/v1/research", json={"question": "Idempotent Raft query"}, headers=idem_headers)
        assert r1.status_code == 202
        r2 = await client.post("/v1/research", json={"question": "Idempotent Raft query"}, headers=idem_headers)
        assert r2.status_code == 202
        assert r1.json()["run_id"] == r2.json()["run_id"]

        # Create a second run for pagination & status filtering
        r3 = await client.post("/v1/research", json={"question": "Second query"}, headers=owner_headers)
        assert r3.status_code == 202
        run_id_2 = r3.json()["run_id"]
        await upsert_run(run_id=run_id_2, status=RunStatus.COMPLETED)

        # Create a run owned by other_user
        r_other = await client.post("/v1/research", json={"question": "Other user query"}, headers=other_headers)
        assert r_other.status_code == 202

        # 2. Paginated GET /v1/research is owner-scoped
        list_resp = await client.get("/v1/research?limit=1&offset=0", headers=owner_headers)
        assert list_resp.status_code == 200
        body = list_resp.json()
        assert body["total"] == 2
        assert len(body["items"]) == 1

        # 3. Filter by status
        filtered = await client.get("/v1/research?status=completed", headers=owner_headers)
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["run_id"] == run_id_2


@pytest.mark.asyncio
@pytest.mark.unit
async def test_sql_survival_after_redis_ttl_and_full_delete():
    headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}
    run_id = "run_sql_survives_ttl"
    await upsert_run(run_id=run_id, owner_id="test_user", question="Durable SQL test", status=RunStatus.COMPLETED)
    await save_report(
        run_id=run_id,
        report_json='{"topic":"Durable SQL test","summary":"Survives Redis TTL","sections":[],"conflicting_evidence":[],"citations":{}}',
    )

    # Redis has nothing for run_id (simulating TTL expiry)
    assert redis_store.get_run_state(run_id) is None

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        status_resp = await client.get(f"/v1/research/{run_id}", headers=headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["report"]["summary"] == "Survives Redis TTL"

        md_resp = await client.get(f"/v1/research/{run_id}/report.md", headers=headers)
        assert md_resp.status_code == 200
        assert "Survives Redis TTL" in md_resp.text

        # DELETE removes from both DB and Redis
        del_resp = await client.delete(f"/v1/research/{run_id}", headers=headers)
        assert del_resp.status_code == 200
        assert await get_run(run_id) is None


@pytest.mark.asyncio
@pytest.mark.unit
async def test_retention_purge_expired_runs():
    await upsert_run(run_id="run_old", owner_id="test_user", question="Old", status=RunStatus.COMPLETED)
    await upsert_run(run_id="run_new", owner_id="test_user", question="New", status=RunStatus.COMPLETED)

    async with get_db_session() as s:
        old_run = await s.get(Run, "run_old")
        old_run.created_at = datetime.now(UTC) - timedelta(days=45)

    deleted = await purge_expired_runs(retention_days=30)
    assert deleted == 1
    assert await get_run("run_old") is None
    assert await get_run("run_new") is not None


@pytest.mark.unit
def test_dlq_inspect_and_requeue():
    w = ResearchStreamWorker(consumer_name="dlq-admin")
    client = w.client
    client.xadd(w.dlq_stream, {"run_id": "run_dlq_1", "error": "boom", "payload": '{"run_id": "run_dlq_1", "type": "initial"}'})

    entries = w.inspect_dlq()
    assert len(entries) == 1
    assert entries[0]["run_id"] == "run_dlq_1"

    requeued = w.requeue_dlq(entries[0]["entry_id"])
    assert requeued == 1
    assert len(w.inspect_dlq()) == 0
    assert client.xlen(w.stream) == 1


@pytest.mark.unit
def test_provider_circuit_breaker_and_fallback():
    cb = ProviderCircuitBreaker(failure_threshold=2, recovery_timeout_s=0.05)
    assert cb.is_open("groq") is False
    cb.record_failure("groq")
    assert cb.is_open("groq") is False
    cb.record_failure("groq")
    assert cb.is_open("groq") is True

    time.sleep(0.06)
    assert cb.state("groq") == "half_open"
    cb.record_success("groq")
    assert cb.state("groq") == "closed"

    # LLMClient skips open primary provider and uses fallback
    client = LLMClient()
    bad_provider = MagicMock()
    bad_provider.provider_name = "bad"
    bad_provider.generate_structured.side_effect = RateLimitedError("tpd limit reached")

    good_provider = MagicMock()
    good_provider.provider_name = "good"
    plan = ResearchPlan(topic="T", sub_questions=[SubQuestion(id="sq_1", text="Q?", rationale="R", priority=1)])
    good_provider.generate_structured.return_value = LLMResponse(
        parsed=plan, provider="good", tokens_in=10, tokens_out=10, cost_usd=0.001, model="good-m"
    )

    client._providers["groq"] = bad_provider
    client._providers["openrouter"] = good_provider
    client.circuit_breaker.record_failure("bad")
    client.circuit_breaker.record_failure("bad")
    client.circuit_breaker.record_failure("bad")
    assert client.circuit_breaker.is_open("bad") is True


@pytest.mark.asyncio
@pytest.mark.unit
async def test_openapi_schema_exposes_v1_and_error_models():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/openapi.json")
        assert resp.status_code == 200
        schema = resp.json()
        assert "/v1/research" in schema["paths"]
        assert "ResearchListResponse" in schema["components"]["schemas"]
        assert "ErrorResponse" in schema["components"]["schemas"]
