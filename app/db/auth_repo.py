import hashlib
import hmac
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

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


def create_user_with_api_key(
    user_id: str,
    raw_key: str,
    email: str | None = None,
    label: str = "default",
    daily_run_limit: int | None = None,
    daily_usd_cap: float | None = None,
    session: Session | None = None,
) -> tuple[User, ApiKey]:
    """Creates (or reuses) a user and stores a hashed API key."""
    key_hash = hash_api_key(raw_key)

    def _upsert(s: Session) -> tuple[User, ApiKey]:
        user = s.get(User, user_id)
        if user is None:
            user = User(
                id=user_id,
                email=email,
                is_active=True,
                daily_run_limit=daily_run_limit,
                daily_usd_cap=daily_usd_cap,
            )
            s.add(user)
            s.flush()
        api_key_row = ApiKey(
            id=f"key_{uuid.uuid4().hex[:12]}",
            user_id=user.id,
            key_hash=key_hash,
            label=label,
            is_active=True,
        )
        s.add(api_key_row)
        s.flush()
        return user, api_key_row

    if session is not None:
        return _upsert(session)

    init_db()
    with get_db_session() as s:
        return _upsert(s)


def authenticate_api_key(raw_key: str) -> User | None:
    """
    Looks up an active API key by SHA-256 + pepper hash and verifies it
    with constant-time comparison. Returns the owning active User or None.
    """
    if not raw_key:
        return None
    candidate_hash = hash_api_key(raw_key)
    with get_db_session() as s:
        stmt = (
            select(ApiKey, User)
            .join(User, ApiKey.user_id == User.id)
            .where(ApiKey.key_hash == candidate_hash, ApiKey.is_active.is_(True), User.is_active.is_(True))
        )
        row = s.execute(stmt).first()
        if row is None:
            return None
        key_row, user_row = row
        if not hmac.compare_digest(key_row.key_hash.encode("utf-8"), candidate_hash.encode("utf-8")):
            return None
        return user_row


def get_user_quotas(user_id: str) -> tuple[int, float]:
    """Returns (daily_run_limit, daily_usd_cap) for the given user_id."""
    if user_id == "__admin__":
        return (10_000, 10_000.0)
    with get_db_session() as s:
        user = s.get(User, user_id)
        if user is None:
            return (settings.daily_run_limit, settings.daily_usd_cap)
        run_limit = user.daily_run_limit if user.daily_run_limit is not None else settings.daily_run_limit
        usd_cap = user.daily_usd_cap if user.daily_usd_cap is not None else settings.daily_usd_cap
        return (run_limit, usd_cap)
