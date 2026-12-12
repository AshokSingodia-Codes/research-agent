from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app


@pytest.mark.asyncio
@pytest.mark.unit
async def test_per_user_max_active_runs_concurrency_limit(monkeypatch):
    """Enforces MAX_ACTIVE_RUNS_PER_USER and returns 429 when exceeded."""
    monkeypatch.setattr(settings, "max_active_runs_per_user", 2)
    headers = {"X-API-Key": "test-ci-key-for-unit-tests-only"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post("/v1/research", json={"question": "Concurrent run 1"}, headers=headers)
        assert r1.status_code == 202
        r2 = await client.post("/v1/research", json={"question": "Concurrent run 2"}, headers=headers)
        assert r2.status_code == 202
        r3 = await client.post("/v1/research", json={"question": "Concurrent run 3"}, headers=headers)
        assert r3.status_code == 429
        assert "concurrent active run limit" in r3.json()["detail"].lower()


@pytest.mark.unit
def test_render_cron_dockerfile_hashes_and_graceful_shutdown():
    render_txt = Path("render.yaml").read_text(encoding="utf-8")
    assert "type: cron" in render_txt
    assert "python -m app.admin purge-expired" in render_txt
    assert "--timeout-graceful-shutdown 30" in render_txt

    dockerfile_txt = Path("Dockerfile").read_text(encoding="utf-8")
    assert "--require-hashes" in dockerfile_txt
    assert "--timeout-graceful-shutdown 30" in dockerfile_txt
