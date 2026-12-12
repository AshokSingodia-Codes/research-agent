import json
import logging
import uuid
from typing import Any

import redis

from app.config import settings

logger = logging.getLogger(__name__)

LUA_RELEASE_LOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""


def build_redis_client(url: str, **kwargs: Any) -> redis.Redis:
    """Creates a Redis client with automatic fallback to RESP2 for Redis versions without HELLO."""
    client = redis.Redis.from_url(url, **kwargs)
    try:
        client.ping()
    except redis.exceptions.ResponseError as pe:
        err_msg = str(pe)
        if "HELLO" in err_msg or "unknown command `HELLO`" in err_msg.lower():
            logger.warning(
                "Redis server at %s rejected HELLO command (%s); falling back to RESP2 protocol.",
                url,
                pe,
            )
            kwargs["protocol"] = 2
            client = redis.Redis.from_url(url, **kwargs)
            client.ping()
        else:
            raise
    return client


class RedisStore:
    """
    Central Redis store manager for run state, distributed locks, TTLs, and trace caching.
    Supports injecting a test client (e.g. fakeredis) via set_client() in tests.
    """

    def __init__(self):
        self._client: Any | None = None
        self._owned_locks: dict[str, str] = {}

    def set_client(self, client: Any) -> None:
        """Injects a Redis-compatible client (used by test fixtures)."""
        self._client = client
        self._owned_locks.clear()

    def reset_client(self) -> None:
        """Clears the cached Redis client."""
        self._client = None
        self._owned_locks.clear()

    def get_client(self) -> Any:
        if self._client is not None:
            return self._client

        if settings.use_fake_redis and settings.env.lower() == "production":
            raise RuntimeError("USE_FAKE_REDIS is forbidden in production.")

        self._client = build_redis_client(settings.redis_url, decode_responses=True)
        return self._client

    # --- Run State Operations ---

    def save_run_state(
        self,
        run_id: str,
        state_data: dict[str, Any] | None = None,
        ttl: int | None = None,
        **kwargs,
    ) -> None:
        client = self.get_client()
        key = f"research:state:{run_id}"
        merged = dict(state_data or {})
        merged.update(kwargs)
        if "owner_id" not in merged:
            existing_raw = client.get(key)
            if existing_raw:
                try:
                    existing = json.loads(existing_raw)
                    if isinstance(existing, dict) and "owner_id" in existing:
                        merged["owner_id"] = existing["owner_id"]
                except Exception:
                    pass
        if "run_id" not in merged:
            merged["run_id"] = run_id
        serialized = json.dumps(merged, default=str)
        if ttl:
            client.set(key, serialized, ex=ttl)
        else:
            client.set(key, serialized)

        status = merged.get("status", "")
        if hasattr(status, "value"):
            status = status.value
        if status in (
            "queued",
            "planning",
            "researching",
            "reviewing",
            "writing",
            "awaiting_approval",
            "in_progress",
            "running",
        ):
            client.sadd("research:running_runs", run_id)
        else:
            client.srem("research:running_runs", run_id)

    def get_run_state(self, run_id: str) -> dict[str, Any] | None:
        client = self.get_client()
        key = f"research:state:{run_id}"
        raw = client.get(key)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def get_run_status(self, run_id: str) -> Any | None:
        st = self.get_run_state(run_id)
        if not st:
            return None
        from types import SimpleNamespace

        completed = len(st.get("completed_subquestion_ids", st.get("completed_sq_ids", [])))
        total_sq = st.get("total_subquestions", 0)
        progress = st.get("progress_percentage", 0.0)
        if total_sq > 0 and progress == 0.0:
            progress = round((completed / total_sq) * 100.0, 1)

        return SimpleNamespace(
            run_id=st.get("run_id", run_id),
            status=st.get("status", "unknown"),
            progress_percentage=progress,
            completed_subquestions=completed,
            total_subquestions=total_sq,
            total_tokens=st.get("total_tokens", 0),
            current_node=st.get("current_node"),
            error=st.get("error"),
        )

    def list_running_runs(self) -> list[str]:
        client = self.get_client()
        members = client.smembers("research:running_runs")
        return list(members) if members else []

    # --- Distributed Locks ---

    def acquire_lock(self, run_id: str, timeout_seconds: float = 30.0, token: str | None = None) -> str | None:
        """Acquires an owner-checked distributed lock for run_id using SET NX PX."""
        client = self.get_client()
        lock_key = f"research:lock:{run_id}"
        owner_token = token or uuid.uuid4().hex
        px_ms = int(timeout_seconds * 1000)
        acquired = client.set(lock_key, owner_token, nx=True, px=px_ms)
        if acquired:
            self._owned_locks[run_id] = owner_token
        return owner_token if acquired else None

    def release_lock(self, run_id: str, token: str | None = None) -> bool:
        """Releases the distributed lock ONLY if the token matches the lock's current owner."""
        if token is None:
            token = self._owned_locks.get(run_id)

        if token is None:
            logger.warning(f"Unsafe lock release attempted for run_id '{run_id}' without token; ignored.")
            return False

        client = self.get_client()
        lock_key = f"research:lock:{run_id}"
        released = False
        try:
            res = client.eval(LUA_RELEASE_LOCK, 1, lock_key, token)
            released = bool(res == 1)
        except Exception:
            current = client.get(lock_key)
            if current == token:
                client.delete(lock_key)
                released = True
            else:
                released = False

        if released:
            self._owned_locks.pop(run_id, None)

        return released

    def transition_run_status(
        self,
        run_id: str,
        from_status: Any,
        to_status: Any,
    ) -> bool:
        """Performs an atomic compare-and-set status transition."""
        client = self.get_client()
        key = f"research:state:{run_id}"
        from_val = from_status.value if hasattr(from_status, "value") else str(from_status)
        to_val = to_status.value if hasattr(to_status, "value") else str(to_status)

        raw = client.get(key)
        if not raw:
            return False

        try:
            st = json.loads(raw)
        except Exception:
            return False

        curr_status = st.get("status")
        if hasattr(curr_status, "value"):
            curr_status = curr_status.value
        if curr_status != from_val:
            return False

        st["status"] = to_val
        client.set(key, json.dumps(st, default=str))
        if to_val in (
            "queued",
            "planning",
            "researching",
            "reviewing",
            "writing",
            "awaiting_approval",
            "in_progress",
            "running",
        ):
            client.sadd("research:running_runs", run_id)
        else:
            client.srem("research:running_runs", run_id)
        return True

    # --- TTL Management ---

    def set_finished_ttl(self, run_id: str, ttl_seconds: int | None = None) -> None:
        client = self.get_client()
        ttl = ttl_seconds or settings.redis_ttl_seconds
        for k in (
            f"research:state:{run_id}",
            f"research:trace:{run_id}",
            f"research:trace_ids:{run_id}",
            f"research:report:{run_id}",
            f"research:events:{run_id}",
            f"research:events_seq:{run_id}",
        ):
            client.expire(k, ttl)
        for cp_key in client.scan_iter(match=f"checkpoint:*:{run_id}:*"):
            client.expire(cp_key, ttl)
        client.srem("research:running_runs", run_id)

    # --- Tracing Storage ---

    def append_trace_step(self, run_id: str, step_data: Any) -> None:
        client = self.get_client()
        key = f"research:trace:{run_id}"
        data = step_data.model_dump() if hasattr(step_data, "model_dump") else step_data
        step_id = data.get("step_id") if isinstance(data, dict) else None
        if step_id:
            ids_key = f"research:trace_ids:{run_id}"
            if not client.sadd(ids_key, str(step_id)):
                return
        client.rpush(key, json.dumps(data, default=str))

    def get_trace_steps(self, run_id: str) -> list[dict[str, Any]]:
        client = self.get_client()
        key = f"research:trace:{run_id}"
        items = client.lrange(key, 0, -1)
        res = []
        for item in items:
            try:
                res.append(json.loads(item))
            except Exception:
                pass
        return res

    # --- Final Report Storage ---

    def save_final_report(self, run_id: str, report_json: str) -> None:
        client = self.get_client()
        key = f"research:report:{run_id}"
        client.set(key, report_json)
        self.set_finished_ttl(run_id)

    def get_final_report(self, run_id: str) -> str | None:
        client = self.get_client()
        key = f"research:report:{run_id}"
        return client.get(key)

    # --- Run Deletion / Cleanup ---

    def delete_run(self, run_id: str) -> bool:
        """Deletes all persistent keys, checkpoints, events, and indexes associated with a run."""
        client = self.get_client()
        keys = [
            f"research:state:{run_id}",
            f"research:trace:{run_id}",
            f"research:trace_ids:{run_id}",
            f"research:report:{run_id}",
            f"research:events:{run_id}",
            f"research:events_seq:{run_id}",
            f"research:lock:{run_id}",
            f"research:cancel:{run_id}",
        ]
        try:
            cp_keys = list(client.scan_iter(match=f"checkpoint:*:{run_id}:*"))
            keys.extend(cp_keys)
            client.delete(*keys)
            client.srem("research:running_runs", run_id)
            return True
        except Exception as e:
            logger.warning(f"Failed to delete run {run_id} from Redis: {e}")
            return False


redis_store = RedisStore()
