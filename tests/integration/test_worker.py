import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.models.enums import RunStatus
from app.persistence.redis_store import redis_store
from app.persistence.stream_adapter import RedisStreamAdapter
from app.worker import ResearchStreamWorker


@pytest.mark.asyncio
@pytest.mark.integration
async def test_worker_reclaim_idle_jobs_empty():
    """Validates reclaim_idle_jobs when there are no pending jobs."""
    w = ResearchStreamWorker(consumer_name="test-reclaim-empty")
    w.stream_adapter.create_group(w.stream, w.group)
    count = await w.reclaim_idle_jobs(min_idle_ms=0)
    assert count == 0


@pytest.mark.asyncio
@pytest.mark.integration
async def test_worker_reclaim_idle_jobs_detects_abandoned_pending():
    """Validates reclaim_idle_jobs reclaims pending jobs left unacked by a crashed worker."""
    adapter = RedisStreamAdapter()
    adapter.create_group("research:jobs", "research-workers")

    run_id = "test_run_interrupted_worker"
    redis_store.save_run_state(
        run_id,
        {"run_id": run_id, "owner_id": "test_user", "status": RunStatus.RESEARCHING, "question": "Quantum Cryptography"},
    )
    adapter.publish_job("research:jobs", {"run_id": run_id, "question": "Quantum Cryptography", "type": "initial"})

    # Simulate dead worker reading without ACK
    jobs = adapter.read_job("research:jobs", "research-workers", "dead-worker", count=1, block=500)
    assert len(jobs) == 1

    w = ResearchStreamWorker(consumer_name="recovery-worker")
    with patch.object(w, "process_job", new_callable=AsyncMock) as mock_proc:
        mock_proc.return_value = True
        count = await w.reclaim_idle_jobs(min_idle_ms=0)
        assert count == 1
        await asyncio.sleep(0.05)
        mock_proc.assert_called_once()
