import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from app.api.auth import check_and_increment_user_quotas
from app.config import settings
from app.main import app, lifespan
from app.models.enums import RunStatus
from app.persistence.redis_store import redis_store
from app.persistence.stream_adapter import RedisStreamAdapter
from app.worker import ResearchStreamWorker, run_dlq_cli

_OWNERSHIP_ROUTES = [
    ("GET", "/v1/research/{id}"),
    ("GET", "/v1/research/{id}/trace"),
    ("GET", "/v1/research/{id}/run.json"),
    ("GET", "/v1/research/{id}/report.md"),
    ("GET", "/v1/research/{id}/report.html"),
    ("POST", "/v1/research/{id}/stream-token"),
    ("GET", "/v1/research/{id}/stream-token"),
    ("GET", "/v1/research/{id}/events"),
    ("GET", "/v1/research/{id}/stream"),
    ("POST", "/v1/research/{id}/approve"),
    ("POST", "/v1/research/{id}/reject"),
    ("POST", "/v1/research/{id}/cancel"),
    ("DELETE", "/v1/research/{id}"),
    ("GET", "/research/{id}"),
    ("GET", "/research/{id}/trace"),
    ("GET", "/research/{id}/run.json"),
    ("GET", "/research/{id}/report.md"),
    ("GET", "/research/{id}/report.html"),
    ("POST", "/research/{id}/stream-token"),
    ("GET", "/research/{id}/stream-token"),
    ("GET", "/research/{id}/events"),
    ("GET", "/research/{id}/stream"),
    ("POST", "/research/{id}/approve"),
    ("POST", "/research/{id}/reject"),
    ("POST", "/research/{id}/cancel"),
    ("DELETE", "/research/{id}"),
]


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(("method", "path_tmpl"), _OWNERSHIP_ROUTES)
async def test_ownership_404_parametrized_v1_and_legacy(method: str, path_tmpl: str):
    """Every /v1/research/{id}* and deprecated /research/{id}* route returns 404 for another user's run."""
    run_id = "run_owner_alice_param"
    redis_store.save_run_state(
        run_id,
        {"run_id": run_id, "owner_id": "test_user", "status": RunStatus.AWAITING_APPROVAL},
    )
    redis_store.save_final_report(
        run_id,
        '{"topic":"T","summary":"S","sections":[],"conflicting_evidence":[],"citations":{}}',
    )

    other_headers = {"X-API-Key": "other-user-key-for-ownership-tests"}
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.request(method, path_tmpl.format(id=run_id), headers=other_headers)
        assert resp.status_code == 404


@pytest.mark.asyncio
@pytest.mark.unit
@pytest.mark.parametrize(
    ("bad_field", "bad_value", "expected_msg"),
    [
        ("use_fake_redis", True, "USE_FAKE_REDIS"),
        ("redis_url", "redis://localhost:6379/0", "REDIS_URL"),
        ("stream_token_secret", "too-short", "STREAM_TOKEN_SECRET"),
        ("checkpoint_hmac_key", "too-short", "CHECKPOINT_HMAC_KEY"),
        ("api_key_pepper", "", "API_KEY_PEPPER"),
        ("cors_origins", ["*"], "CORS allow_origins"),
        ("database_url", "", "DATABASE_URL"),
    ],
)
async def test_app_lifespan_fails_closed_in_production(monkeypatch, bad_field, bad_value, expected_msg):
    """Booting the app via lifespan with ENV=production and any insecure setting must fail fast."""
    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "use_fake_redis", False)
    monkeypatch.setattr(settings, "redis_url", "redis://redis.internal:6379/0")
    monkeypatch.setattr(settings, "stream_token_secret", "a" * 32)
    monkeypatch.setattr(settings, "checkpoint_hmac_key", "b" * 32)
    monkeypatch.setattr(settings, "api_key_pepper", "c" * 16)
    monkeypatch.setattr(settings, "cors_origins", ["https://app.example.com"])
    monkeypatch.setattr(settings, "database_url", "sqlite+aiosqlite:///:memory:")

    monkeypatch.setattr(settings, bad_field, bad_value)
    with pytest.raises(RuntimeError, match=expected_msg):
        async with lifespan(app):
            pass


@pytest.mark.asyncio
@pytest.mark.unit
async def test_metrics_counters_change_after_mock_run_and_ready_checks_redis():
    """Verifies /metrics counters increment after a mock run and /ready returns 503 when Redis is down."""
    transport = ASGITransport(app=app)
    headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}
    metrics_headers = {"Authorization": f"Bearer {settings.metrics_token}"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Unauthorized /metrics
        r_unauth = await client.get("/metrics")
        assert r_unauth.status_code in (401, 403)

        # 2. Submit and execute one mock run via worker
        post_resp = await client.post(
            "/v1/research",
            json={"question": "Metrics counter increment test"},
            headers=headers,
        )
        assert post_resp.status_code == 202
        adapter = RedisStreamAdapter()
        adapter.create_group("research:jobs", "research-workers")
        jobs = adapter.read_job("research:jobs", "research-workers", "metrics-worker", count=1, block=500)
        assert len(jobs) == 1
        worker = ResearchStreamWorker(consumer_name="metrics-worker")
        await worker.process_job(jobs[0][0], jobs[0][1])

        # 3. /metrics shows real counters incremented
        m_resp = await client.get("/metrics", headers=metrics_headers)
        assert m_resp.status_code == 200
        assert "research_runs_total{" in m_resp.text
        assert "research_tokens_total{" in m_resp.text
        assert "http_requests_total{" in m_resp.text

        # 4. /ready returns 503 when Redis ping fails
        broken_redis = MagicMock()
        broken_redis.ping.side_effect = RuntimeError("redis connection failed")
        with patch.object(redis_store, "get_client", return_value=broken_redis):
            r_ready = await client.get("/ready")
            assert r_ready.status_code == 503
            assert r_ready.json()["redis"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_quota_check_fails_closed_on_redis_error():
    broken_client = MagicMock()
    broken_client.get.side_effect = RuntimeError("redis down")
    with patch.object(redis_store, "get_client", return_value=broken_client):
        with pytest.raises(HTTPException) as exc:
            await check_and_increment_user_quotas("test_user")
        assert exc.value.status_code == 503


@pytest.mark.unit
def test_worker_dlq_cli_inspect_and_requeue(capsys):
    w = ResearchStreamWorker(consumer_name="dlq-cli-test")
    w.client.xadd(
        w.dlq_stream,
        {"run_id": "run_dlq_cli_1", "error": "boom", "payload": '{"run_id": "run_dlq_cli_1", "type": "initial"}'},
    )

    rc_inspect = run_dlq_cli(["dlq", "inspect"])
    assert rc_inspect == 0
    out_inspect = json.loads(capsys.readouterr().out)
    assert len(out_inspect) == 1
    assert out_inspect[0]["run_id"] == "run_dlq_cli_1"

    rc_requeue = run_dlq_cli(["dlq", "requeue"])
    assert rc_requeue == 0
    out_requeue = capsys.readouterr().out
    assert "Requeued 1 DLQ entries." in out_requeue
    assert w.client.xlen(w.dlq_stream) == 0
    assert w.client.xlen(w.stream) == 1
