from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.auth import (
    _check_general_rate_limit,
    check_and_increment_user_quotas,
    check_research_rate_limit,
    record_user_usd_usage,
)
from app.config import settings
from app.db.auth_repo import create_user_with_api_key
from app.main import app
from app.models.enums import RunStatus
from app.models.schemas import ResearchRequest
from app.persistence.redis_store import redis_store


@pytest.mark.asyncio
@pytest.mark.unit
async def test_run_ownership_enforced_with_404_across_all_routes():
    """Another user cannot read or modify a run and receives 404 (not 403) on every /research/{id}* route."""
    owner_headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}
    other_headers = {"X-API-Key": "other-user-key-for-ownership-tests"}

    run_id = "run_owned_by_alice"
    redis_store.save_run_state(
        run_id,
        {"run_id": run_id, "owner_id": "test_user", "status": RunStatus.AWAITING_APPROVAL},
    )
    redis_store.save_final_report(
        run_id,
        '{"topic":"T","summary":"S","sections":[],"conflicting_evidence":[],"citations":{}}',
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Owner can read status
        ok_resp = await client.get(f"/research/{run_id}", headers=owner_headers)
        assert ok_resp.status_code == 200

        # Other user gets 404 on every single /research/{id}* route
        routes = [
            ("GET", f"/research/{run_id}"),
            ("GET", f"/research/{run_id}/trace"),
            ("GET", f"/research/{run_id}/run.json"),
            ("GET", f"/research/{run_id}/report.md"),
            ("GET", f"/research/{run_id}/report.html"),
            ("POST", f"/research/{run_id}/stream-token"),
            ("GET", f"/research/{run_id}/stream-token"),
            ("GET", f"/research/{run_id}/events"),
            ("GET", f"/research/{run_id}/stream"),
            ("POST", f"/research/{run_id}/approve"),
            ("POST", f"/research/{run_id}/reject"),
            ("POST", f"/research/{run_id}/cancel"),
            ("DELETE", f"/research/{run_id}"),
        ]
        for method, path in routes:
            resp = await client.request(method, path, headers=other_headers)
            assert resp.status_code == 404, f"{method} {path} returned {resp.status_code}, expected 404"


@pytest.mark.asyncio
@pytest.mark.unit
async def test_reject_uses_atomic_transition_and_never_overwrites_terminal():
    """POST /research/{id}/reject transitions AWAITING_APPROVAL -> CANCELLED and returns 409 on terminal states."""
    headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Valid reject from awaiting_approval
        run_awaiting = "run_reject_ok"
        redis_store.save_run_state(
            run_awaiting,
            {"run_id": run_awaiting, "owner_id": "test_user", "status": RunStatus.AWAITING_APPROVAL},
        )
        r1 = await client.post(f"/research/{run_awaiting}/reject", headers=headers)
        assert r1.status_code == 200
        assert r1.json()["status"] == "cancelled"
        assert redis_store.get_run_state(run_awaiting)["status"] == RunStatus.CANCELLED

        # 2. Cannot overwrite completed, failed, or cancelled runs
        for terminal in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
            rid = f"run_terminal_{terminal.value}"
            redis_store.save_run_state(rid, {"run_id": rid, "owner_id": "test_user", "status": terminal})
            r_bad = await client.post(f"/research/{rid}/reject", headers=headers)
            assert r_bad.status_code == 409
            assert redis_store.get_run_state(rid)["status"] == terminal


@pytest.mark.unit
def test_rate_limiters_fail_closed_on_redis_error():
    """Rate limiters must raise HTTP 503 when Redis fails, never pass through."""
    broken_client = MagicMock()
    broken_client.zremrangebyscore.side_effect = RuntimeError("redis down")

    with patch.object(redis_store, "get_client", return_value=broken_client):
        with pytest.raises(HTTPException) as exc1:
            check_research_rate_limit("test_user")
        assert exc1.value.status_code == 503

        with pytest.raises(HTTPException) as exc2:
            _check_general_rate_limit("test_user")
        assert exc2.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.unit
async def test_per_user_daily_run_and_usd_quotas():
    """Enforces daily run count and daily USD spending cap per user."""
    await create_user_with_api_key(
        user_id="quota_user",
        raw_key="quota-user-raw-key-123",
        daily_run_limit=2,
        daily_usd_cap=0.50,
    )

    # First 2 runs allowed
    await check_and_increment_user_quotas("quota_user")
    await check_and_increment_user_quotas("quota_user")

    # 3rd run blocked by daily run count
    with pytest.raises(HTTPException) as exc_runs:
        await check_and_increment_user_quotas("quota_user")
    assert exc_runs.value.status_code == 429

    # New user hitting USD cap
    await create_user_with_api_key(
        user_id="usd_user",
        raw_key="usd-user-raw-key-123",
        daily_run_limit=10,
        daily_usd_cap=0.25,
    )
    record_user_usd_usage("usd_user", 0.30)
    with pytest.raises(HTTPException) as exc_usd:
        await check_and_increment_user_quotas("usd_user")
    assert exc_usd.value.status_code == 429


@pytest.mark.asyncio
@pytest.mark.unit
async def test_security_headers_body_limit_and_readiness():
    """Verifies security headers, 413 body limit, /ready 503 on failure, and admin /metrics access."""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]

        # Oversized body rejected with 413
        oversized = {"question": "A" * (settings.max_request_body_bytes + 100)}
        r_big = await client.post(
            "/research",
            json=oversized,
            headers={"X-API-Key": "test-ci-key-for-unit-tests-only"},
        )
        assert r_big.status_code == 413

        # Admin key can access /metrics
        r_metrics = await client.get("/metrics", headers={"X-API-Key": settings.admin_api_key})
        assert r_metrics.status_code == 200

        # /ready returns 503 if DB check fails
        with patch("app.api.metrics.db_healthcheck", return_value=False):
            r_ready = await client.get("/ready")
            assert r_ready.status_code == 503
            assert r_ready.json()["status"] == "not_ready"


@pytest.mark.unit
def test_research_request_strips_control_chars_and_validates_budget_overrides():
    req = ResearchRequest(question="Hello\x00\x07\nWorld\x1f")
    assert req.question == "Hello World"

    with pytest.raises(ValidationError):
        ResearchRequest(question="Valid question", budget_overrides={"unknown_key": 1})

    with pytest.raises(ValidationError):
        ResearchRequest(question="Valid question", budget_overrides={"max_total_tokens": 999999999})


@pytest.mark.unit
def test_frontend_does_not_store_api_key_in_local_storage():
    app_js = Path("static/js/app.js").read_text(encoding="utf-8")
    assert "multiagent_api_key" not in app_js
