import pytest
from fastapi import HTTPException

from app.api.auth import check_research_rate_limit, verify_api_key
from app.config import settings
from app.db.auth_repo import create_user_with_api_key
from app.persistence.redis_store import redis_store


def test_research_rate_limiter_blocks_excessive_submissions():
    """Validates that research submission rate limiter trips after 10 requests per minute."""
    user_id = "test_rate_limited_user"

    # First 10 requests must succeed
    for _ in range(10):
        check_research_rate_limit(user_id)

    # 11th request must raise 429
    with pytest.raises(HTTPException) as exc_info:
        check_research_rate_limit(user_id)
    assert exc_info.value.status_code == 429
    assert "rate limit exceeded" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_api_key_auth_verification():
    """Validates that verify_api_key authenticates against hashed DB keys and returns user_id (never raw key)."""
    raw_key = "secret-test-key-xyz-per-user"
    await create_user_with_api_key(user_id="usr_alice", raw_key=raw_key)

    # Missing key raises 401
    with pytest.raises(HTTPException) as exc_info:
        await verify_api_key(api_key="")
    assert exc_info.value.status_code == 401

    # Invalid key raises 403
    with pytest.raises(HTTPException) as exc_info:
        await verify_api_key(api_key="wrong-key")
    assert exc_info.value.status_code == 403

    # Valid key returns user_id, never the raw key
    caller = await verify_api_key(api_key=raw_key)
    assert caller == "usr_alice"
    assert caller != raw_key


@pytest.mark.asyncio
async def test_stream_token_lifecycle_and_single_use(monkeypatch):
    """Validates that stream tokens are run-scoped, owner-scoped, time-bounded, and single-use."""
    from app.api.auth import create_stream_token, verify_stream_access, verify_stream_token

    monkeypatch.setattr(settings, "stream_token_secret", "custom-stream-secret-token-32chars!")

    run_id = "run_test_stream_123"
    redis_store.save_run_state(run_id, {"run_id": run_id, "owner_id": "test_user", "status": "in_progress"})
    token = create_stream_token(run_id, owner_id="test_user", ttl_seconds=60)

    # 1. First verification must succeed and return owner_id
    assert verify_stream_token(run_id, token) == "test_user"

    # 2. Replay must fail (single-use token enforcement)
    assert verify_stream_token(run_id, token) is None

    # 3. Token for different run_id must fail
    another_token = create_stream_token("run_diff_abc", owner_id="test_user", ttl_seconds=60)
    assert verify_stream_token(run_id, another_token) is None

    # 4. Expired token must fail
    expired_token = create_stream_token(run_id, owner_id="test_user", ttl_seconds=-10)
    assert verify_stream_token(run_id, expired_token) is None

    # 5. verify_stream_access allows valid fresh token for owner
    fresh_token = create_stream_token(run_id, owner_id="test_user", ttl_seconds=60)
    caller = await verify_stream_access(run_id=run_id, token=fresh_token, header_key=None)
    assert caller == "test_user"

    # 6. verify_stream_access returns 404 if token owner does not own the run
    other_token = create_stream_token(run_id, owner_id="other_user", ttl_seconds=60)
    with pytest.raises(HTTPException) as exc:
        await verify_stream_access(run_id=run_id, token=other_token, header_key=None)
    assert exc.value.status_code == 404

    # 7. verify_stream_access rejects when no token and no header provided
    with pytest.raises(HTTPException) as exc:
        await verify_stream_access(run_id=run_id, token=None, header_key=None)
    assert exc.value.status_code == 401


def test_production_lifespan_refuses_insecure_config(monkeypatch):
    """Validates that production environment fails closed on any insecure configuration."""
    from app.main import validate_production_security

    monkeypatch.setattr(settings, "env", "production")
    monkeypatch.setattr(settings, "use_fake_redis", False)
    monkeypatch.setattr(settings, "redis_url", "redis://redis.internal:6379/0")
    monkeypatch.setattr(settings, "stream_token_secret", "a" * 32)
    monkeypatch.setattr(settings, "checkpoint_hmac_key", "b" * 32)
    monkeypatch.setattr(settings, "api_key_pepper", "c" * 16)
    monkeypatch.setattr(settings, "cors_origins", ["https://app.example.com"])

    # Baseline valid production config passes
    validate_production_security()

    # 1. USE_FAKE_REDIS=true forbidden
    monkeypatch.setattr(settings, "use_fake_redis", True)
    with pytest.raises(RuntimeError, match="USE_FAKE_REDIS"):
        validate_production_security()
    monkeypatch.setattr(settings, "use_fake_redis", False)

    # 2. Localhost REDIS_URL forbidden
    monkeypatch.setattr(settings, "redis_url", "redis://localhost:6379/0")
    with pytest.raises(RuntimeError, match="REDIS_URL"):
        validate_production_security()
    monkeypatch.setattr(settings, "redis_url", "redis://redis.internal:6379/0")

    # 3. Short STREAM_TOKEN_SECRET forbidden
    monkeypatch.setattr(settings, "stream_token_secret", "too-short")
    with pytest.raises(RuntimeError, match="STREAM_TOKEN_SECRET"):
        validate_production_security()
    monkeypatch.setattr(settings, "stream_token_secret", "a" * 32)

    # 4. Short CHECKPOINT_HMAC_KEY forbidden
    monkeypatch.setattr(settings, "checkpoint_hmac_key", "short")
    with pytest.raises(RuntimeError, match="CHECKPOINT_HMAC_KEY"):
        validate_production_security()
    monkeypatch.setattr(settings, "checkpoint_hmac_key", "b" * 32)

    # 5. Missing API_KEY_PEPPER forbidden
    monkeypatch.setattr(settings, "api_key_pepper", "")
    with pytest.raises(RuntimeError, match="API_KEY_PEPPER"):
        validate_production_security()
    monkeypatch.setattr(settings, "api_key_pepper", "c" * 16)

    # 6. CORS wildcard forbidden
    monkeypatch.setattr(settings, "cors_origins", ["*"])
    with pytest.raises(RuntimeError, match="CORS allow_origins"):
        validate_production_security()
