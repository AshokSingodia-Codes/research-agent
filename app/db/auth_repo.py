import hashlib
import hmac
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models import ApiKey, User
from app.db.session import get_db_session, init_db


def _get_pepper() -> str:
    pepper = settings.api_key_pepper
    if not pepper:
        if settings.env.lower() == "production":
            raise RuntimeError("API_KEY_PEPPER must be configured in production.")
        pepper = "dev-insecure-pepper-do-not-use-in-prod"
    return pepper


def hash_api_key(raw_key: str, pepper: str | None = None) -> str:
    """Hashes a raw API key with SHA-256 and the configured pepper."""
    resolved_pepper = pepper if pepper is not None else _get_pepper()
    digest_input = f"{resolved_pepper}:{raw_key}".encode()
    return hashlib.sha256(digest_input).hexdigest()


async def create_user_with_api_key(
    user_id: str,
    raw_key: str,
    email: str | None = None,
    label: str = "default",
    daily_run_limit: int | None = None,
    daily_usd_cap: float | None = None,
    session: AsyncSession | None = None,
) -> tuple[User, ApiKey]:
    """Creates (or reuses) a user and stores a hashed API key."""
    key_hash = hash_api_key(raw_key)

    async def _upsert(s: AsyncSession) -> tuple[User, ApiKey]:
        user = await s.get(User, user_id)
        if user is None:
            user = User(
                id=user_id,
                email=email,
                is_active=True,
                daily_run_limit=daily_run_limit,
                daily_usd_cap=daily_usd_cap,
            )
            s.add(user)
            await s.flush()
        api_key_row = ApiKey(
            id=f"key_{uuid.uuid4().hex[:12]}",
            user_id=user.id,
            key_hash=key_hash,
            label=label,
            is_active=True,
        )
        s.add(api_key_row)
        await s.flush()
        return user, api_key_row

    if session is not None:
        return await _upsert(session)

    await init_db()
    async with get_db_session() as s:
        return await _upsert(s)


async def authenticate_api_key(raw_key: str) -> User | None:
    """
    Looks up an active API key by SHA-256 + pepper hash and verifies it
    with constant-time comparison. Returns the owning active User or None.
    """
    if not raw_key:
        return None
    candidate_hash = hash_api_key(raw_key)
    async with get_db_session() as s:
        stmt = (
            select(ApiKey, User)
            .join(User, ApiKey.user_id == User.id)
            .where(ApiKey.key_hash == candidate_hash, ApiKey.is_active.is_(True), User.is_active.is_(True))
        )
        res = await s.execute(stmt)
        row = res.first()
        if row is None:
            return None
        key_row, user_row = row
        if not hmac.compare_digest(key_row.key_hash.encode("utf-8"), candidate_hash.encode("utf-8")):
            return None
        return user_row


async def get_user_quotas(user_id: str) -> tuple[int, float]:
    """Returns (daily_run_limit, daily_usd_cap) for the given user_id."""
    if user_id == "__admin__":
        return (10_000, 10_000.0)
    async with get_db_session() as s:
        user = await s.get(User, user_id)
        if user is None:
            return (settings.daily_run_limit, settings.daily_usd_cap)
        run_limit = user.daily_run_limit if user.daily_run_limit is not None else settings.daily_run_limit
        usd_cap = user.daily_usd_cap if user.daily_usd_cap is not None else settings.daily_usd_cap
        return (run_limit, usd_cap)


async def create_user(
    email: str,
    user_id: str | None = None,
    daily_run_limit: int | None = None,
    daily_usd_cap: float | None = None,
) -> User:
    """Creates a user by email if not already present and returns the User."""
    await init_db()
    async with get_db_session() as s:
        existing = (await s.execute(select(User).where(User.email == email))).scalar_one_or_none()
        if existing is not None:
            return existing
        uid = user_id or f"usr_{uuid.uuid4().hex[:12]}"
        user = User(
            id=uid,
            email=email,
            is_active=True,
            daily_run_limit=daily_run_limit,
            daily_usd_cap=daily_usd_cap,
        )
        s.add(user)
        await s.flush()
        return user


async def issue_key_for_email(email: str, raw_key: str, label: str = "cli") -> tuple[User, ApiKey]:
    """Issues and stores a hashed API key for an existing active user looked up by email."""
    await init_db()
    key_hash = hash_api_key(raw_key)
    async with get_db_session() as s:
        user = (await s.execute(select(User).where(User.email == email, User.is_active.is_(True)))).scalar_one_or_none()
        if user is None:
            raise ValueError(f"Active user with email '{email}' not found.")
        api_key_row = ApiKey(
            id=f"key_{uuid.uuid4().hex[:12]}",
            user_id=user.id,
            key_hash=key_hash,
            label=label,
            is_active=True,
        )
        s.add(api_key_row)
        await s.flush()
        return user, api_key_row


async def revoke_api_key(key_id: str) -> bool:
    """Revokes an API key by its ID. Returns True if found and revoked, False otherwise."""
    from datetime import UTC, datetime

    await init_db()
    async with get_db_session() as s:
        key_row = await s.get(ApiKey, key_id)
        if key_row is None:
            return False
        key_row.is_active = False
        key_row.revoked_at = datetime.now(UTC)
        await s.flush()
        return True
