import hashlib
import hmac
import secrets
import time
from datetime import UTC, datetime

from fastapi import Header, HTTPException, Path, Query, Security, status
from fastapi.security import APIKeyHeader

from app.config import settings
from app.db.auth_repo import authenticate_api_key, get_user_quotas
from app.persistence.redis_store import redis_store

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)

ADMIN_USER_ID = "__admin__"

# General API rate limit: 120 requests per minute
RATE_LIMIT_MAX_REQUESTS = 120
RATE_LIMIT_WINDOW_SECONDS = 60.0

# Research submission rate limit: 10 requests per minute
RESEARCH_RATE_LIMIT_MAX = 10
RESEARCH_RATE_LIMIT_WINDOW = 60.0

QUOTA_TTL_SECONDS = 48 * 3600


def is_admin_user(user_id: str) -> bool:
    return user_id == ADMIN_USER_ID


def _get_stream_secret() -> bytes:
    """Returns the secret bytes used for signing HMAC stream tokens. Never falls back to a hardcoded secret."""
    secret = settings.stream_token_secret
    if not secret:
        raise RuntimeError("STREAM_TOKEN_SECRET is not configured.")
    if settings.env.lower() == "production" and len(secret) < 32:
        raise RuntimeError("STREAM_TOKEN_SECRET must be at least 32 characters in production.")
    return secret.encode("utf-8")


def create_stream_token(run_id: str, owner_id: str = "", ttl_seconds: int = 60) -> str:
    """Generates a short-lived (default 60s), run-scoped and owner-scoped, single-use HMAC token for SSE streaming."""
    if not owner_id:
        raise ValueError("owner_id is required to create a stream token.")
    exp = int(time.time()) + ttl_seconds
    nonce = secrets.token_hex(8)
    payload = f"{run_id}|{owner_id}|{exp}|{nonce}"
    sig = hmac.new(_get_stream_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}|{sig}"


def verify_stream_token(run_id: str, token: str) -> str | None:
    """
    Validates the run-scoped, owner-scoped HMAC stream token, checks expiration,
    and enforces single-use via Redis. Returns the embedded owner_id on success, or None.
    """
    try:
        parts = token.split("|")
        if len(parts) != 5:
            return None
        token_run_id, owner_id, exp_str, nonce, sig = parts

        if token_run_id != run_id or not owner_id:
            return None

        exp = int(exp_str)
        if time.time() > exp:
            return None

        payload = f"{token_run_id}|{owner_id}|{exp_str}|{nonce}"
        expected_sig = hmac.new(_get_stream_secret(), payload.encode("utf-8"), hashlib.sha256).hexdigest()

        if not hmac.compare_digest(sig, expected_sig):
            return None

        # Single-use enforcement via Redis
        client = redis_store.get_client()
        used_key = f"research:stream_token:used:{nonce}"
        remaining_ttl = max(int(exp - time.time()) + 60, 60)
        is_new = bool(client.set(used_key, "1", nx=True, ex=remaining_ttl))
        if not is_new:
            return None

        return owner_id
    except Exception:
        return None


async def _authenticate_raw_key(raw_key: str) -> str:
    """Authenticates a raw X-API-Key against ADMIN_API_KEY or the hashed per-user DB keys. Returns user_id."""
    if not raw_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing X-API-Key authentication header.",
        )

    # Check optional ADMIN_API_KEY
    if settings.admin_api_key and hmac.compare_digest(raw_key.encode("utf-8"), settings.admin_api_key.encode("utf-8")):
        return ADMIN_USER_ID

    user = await authenticate_api_key(raw_key)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API Key provided.",
        )
    return user.id


async def verify_api_key(
    header_key: str | None = Security(api_key_header),
    api_key: str | None = None,
) -> str:
    """Validates per-user API Key from X-API-Key header and enforces per-user rate limiting. Returns user_id."""
    resolved_header = header_key if isinstance(header_key, str) else None
    resolved_key = api_key if isinstance(api_key, str) else resolved_header

    user_id = await _authenticate_raw_key(resolved_key or "")
    _check_general_rate_limit(user_id)
    return user_id


async def verify_stream_access(
    run_id: str = Path(...),
    token: str | None = Query(None),
    header_key: str | None = Security(api_key_header),
) -> str:
    """
    Authorizes SSE stream connections.
    Accepts either an X-API-Key header or a short-lived run-scoped HMAC token (?token=).
    Verifies that the run exists and is owned by the caller (returns 404 otherwise).
    """
    resolved_header = header_key if isinstance(header_key, str) else None
    caller_user_id: str | None = None

    if resolved_header:
        caller_user_id = await _authenticate_raw_key(resolved_header)
        _check_general_rate_limit(caller_user_id)
    elif token:
        caller_user_id = verify_stream_token(run_id, token)
        if not caller_user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid, expired, or already-used stream token.",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Stream authentication required: provide X-API-Key header or valid ?token=.",
        )

    # Verify run existence and ownership (404 for non-existent or other user's run)
    state = redis_store.get_run_state(run_id)
    owner_id = state.get("owner_id") if state else None
    if not state:
        from app.db.run_repo import get_run

        db_run = await get_run(run_id)
        if db_run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Research run '{run_id}' not found.")
        owner_id = db_run.owner_id
    if not is_admin_user(caller_user_id) and owner_id != caller_user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Research run '{run_id}' not found.")

    return caller_user_id


def verify_metrics_access(
    header_key: str | None = Security(api_key_header),
    authorization: str | None = Header(None),
) -> str:
    """Protects /metrics using ADMIN_API_KEY (X-API-Key) or METRICS_TOKEN (Authorization: Bearer)."""
    resolved_header = header_key if isinstance(header_key, str) else None
    if resolved_header and settings.admin_api_key:
        if hmac.compare_digest(resolved_header.encode("utf-8"), settings.admin_api_key.encode("utf-8")):
            return ADMIN_USER_ID

    if isinstance(authorization, str) and authorization.lower().startswith("bearer ") and settings.metrics_token:
        bearer_token = authorization[7:].strip()
        if hmac.compare_digest(bearer_token.encode("utf-8"), settings.metrics_token.encode("utf-8")):
            return "metrics"

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Metrics endpoint requires admin API key or valid bearer token.",
    )


def check_research_rate_limit(user_id: str) -> None:
    """Enforces Redis-backed sliding window rate limiting for research submissions (10 req/min). Fails closed (503)."""
    key = f"research:ratelimit:create:{user_id}"
    now = time.time()
    cutoff = now - RESEARCH_RATE_LIMIT_WINDOW

    try:
        client = redis_store.get_client()
        client.zremrangebyscore(key, 0, cutoff)
        current_count = client.zcard(key)

        if current_count >= RESEARCH_RATE_LIMIT_MAX:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Research dispatch rate limit exceeded: maximum {RESEARCH_RATE_LIMIT_MAX} runs per minute.",
            )

        client.zadd(key, {f"{now}_{time.perf_counter()}": now})
        client.expire(key, int(RESEARCH_RATE_LIMIT_WINDOW + 5))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Rate limiter backend unavailable.",
        ) from exc


def _check_general_rate_limit(user_id: str) -> None:
    """Redis-backed sliding window rate limiter for general endpoint calls. Fails closed (503)."""
    key = f"research:ratelimit:general:{user_id}"
    now = time.time()
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS

    try:
        client = redis_store.get_client()
        client.zremrangebyscore(key, 0, cutoff)
        current_count = client.zcard(key)

        if current_count >= RATE_LIMIT_MAX_REQUESTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded: {RATE_LIMIT_MAX_REQUESTS} requests per {int(RATE_LIMIT_WINDOW_SECONDS)}s.",
            )

        client.zadd(key, {f"{now}_{time.perf_counter()}": now})
        client.expire(key, int(RATE_LIMIT_WINDOW_SECONDS + 5))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Rate limiter backend unavailable.",
        ) from exc


def _today_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


async def check_and_increment_user_quotas(user_id: str) -> None:
    """Enforces per-user daily run count and daily USD spending cap. Fails closed (503) on Redis error."""
    if is_admin_user(user_id):
        return
    daily_run_limit, daily_usd_cap = await get_user_quotas(user_id)
    today = _today_utc()
    runs_key = f"research:quota:runs:{user_id}:{today}"
    usd_key = f"research:quota:usd:{user_id}:{today}"

    try:
        client = redis_store.get_client()
        current_usd = float(client.get(usd_key) or 0.0)
        if current_usd >= daily_usd_cap:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Daily USD spending cap exceeded (${daily_usd_cap:.2f}).",
            )

        new_count = int(client.incr(runs_key))
        if new_count == 1:
            client.expire(runs_key, QUOTA_TTL_SECONDS)
        if new_count > daily_run_limit:
            client.decr(runs_key)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Daily run quota exceeded ({daily_run_limit} runs/day).",
            )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Quota backend unavailable.",
        ) from exc


def record_user_usd_usage(user_id: str | None, usd_cost: float) -> None:
    """Records USD cost against the user's daily quota."""
    if not user_id or is_admin_user(user_id) or usd_cost <= 0:
        return
    today = _today_utc()
    usd_key = f"research:quota:usd:{user_id}:{today}"
    try:
        client = redis_store.get_client()
        client.incrbyfloat(usd_key, float(usd_cost))
        client.expire(usd_key, QUOTA_TTL_SECONDS)
    except Exception:
        pass


async def check_user_concurrency_limit(user_id: str) -> None:
    """Enforces per-user max active concurrent runs (default 3, returns 429)."""
    if is_admin_user(user_id):
        return
    from app.db.run_repo import count_active_runs

    active = await count_active_runs(user_id)
    if active >= settings.max_active_runs_per_user:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Concurrent active run limit exceeded (max {settings.max_active_runs_per_user} active runs per user).",
        )
