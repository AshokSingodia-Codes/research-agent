from types import SimpleNamespace

import fakeredis
import pytest

from app.models.enums import RunStatus
from app.persistence.redis_store import RedisStore


@pytest.mark.unit
def test_redis_store_state_and_running_index():
    """Validates save_run_state, owner_id preservation, and running_runs index updates."""
    store = RedisStore()
    store.set_client(fakeredis.FakeRedis(decode_responses=True))
    run_id = "run_state_index_test"

    store.save_run_state(run_id, {"owner_id": "usr_1", "status": RunStatus.PLANNING})
    assert run_id in store.list_running_runs()

    # Subsequent update preserves owner_id and removes from running_runs on completion
    store.save_run_state(run_id, {"status": RunStatus.COMPLETED})
    state = store.get_run_state(run_id)
    assert state["owner_id"] == "usr_1"
    assert run_id not in store.list_running_runs()


@pytest.mark.unit
def test_redis_store_trace_dedup_and_delete():
    """Validates trace step deduplication by step_id and full run deletion."""
    store = RedisStore()
    store.set_client(fakeredis.FakeRedis(decode_responses=True))
    run_id = "run_trace_del_test"

    store.save_run_state(run_id, {"owner_id": "usr_1", "status": RunStatus.COMPLETED})
    store.append_trace_step(run_id, {"step_id": "s1", "agent": "planner"})
    store.append_trace_step(run_id, {"step_id": "s1", "agent": "planner"})
    assert len(store.get_trace_steps(run_id)) == 1

    assert store.delete_run(run_id) is True
    assert store.get_run_state(run_id) is None
    assert store.get_trace_steps(run_id) == []


@pytest.mark.unit
def test_redis_store_get_run_status():
    """Validates get_run_status parsing and progress calculation."""
    store = RedisStore()
    store.set_client(fakeredis.FakeRedis(decode_responses=True))
    run_id = "run_status_calc_test"

    # State with completed subquestions
    store.save_run_state(
        run_id,
        {
            "run_id": run_id,
            "status": RunStatus.RESEARCHING,
            "completed_subquestion_ids": ["sq_1", "sq_2"],
            "total_subquestions": 4,
            "progress_percentage": 0.0,
            "total_tokens": 1500,
            "current_node": "research",
        },
    )

    status = store.get_run_status(run_id)
    assert isinstance(status, SimpleNamespace)
    assert status.run_id == run_id
    assert status.status == RunStatus.RESEARCHING.value
    assert status.progress_percentage == 50.0  # (2/4) * 100
    assert status.completed_subquestions == 2
    assert status.total_subquestions == 4
    assert status.total_tokens == 1500
    assert status.current_node == "research"

    # Non-existent run
    assert store.get_run_status("non_existent_run_xyz") is None


@pytest.mark.unit
def test_redis_store_locks():
    """Validates distributed lock acquisition, renewal, and release."""
    store = RedisStore()
    store.set_client(fakeredis.FakeRedis(decode_responses=True))
    lock_id = "test_resource_lock"

    assert bool(store.acquire_lock(lock_id, timeout_seconds=10.0)) is True
    # Re-acquisition fails while locked
    assert store.acquire_lock(lock_id, timeout_seconds=10.0) is None

    # Release
    store.release_lock(lock_id)
    # Now acquisition succeeds again
    assert bool(store.acquire_lock(lock_id, timeout_seconds=10.0)) is True
    store.release_lock(lock_id)
