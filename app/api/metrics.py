from typing import Any

from fastapi import APIRouter, Depends, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.api.auth import verify_metrics_access
from app.db.session import db_healthcheck
from app.observability.metrics import DLQ_SIZE, QUEUE_DEPTH, RESEARCH_ACTIVE_RUNS
from app.persistence.redis_store import redis_store

router = APIRouter(tags=["Monitoring"])


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Minimal liveness probe with zero configuration leakage."""
    return {"status": "ok"}


@router.get("/ready")
async def readiness_check(response: Response) -> dict[str, Any]:
    """Readiness probe checking Redis and database connectivity; returns 503 on failure."""
    redis_ok = False
    try:
        redis_store.get_client().ping()
        redis_ok = True
    except Exception:
        redis_ok = False

    db_ok = await db_healthcheck()

    if not (redis_ok and db_ok):
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "not_ready",
            "redis": "ok" if redis_ok else "unavailable",
            "db": "ok" if db_ok else "unavailable",
        }

    return {
        "status": "ready",
        "redis": "ok",
        "db": "ok",
    }


@router.get("/metrics")
async def prometheus_metrics(_caller: str = Depends(verify_metrics_access)) -> Response:
    """Prometheus metrics exporter powered by prometheus_client (protected)."""
    try:
        client = redis_store.get_client()
        RESEARCH_ACTIVE_RUNS.set(float(client.scard("research:running_runs") or 0))
        QUEUE_DEPTH.set(float(client.xlen("research:jobs") or 0))
        DLQ_SIZE.set(float(client.xlen("research:jobs:dlq") or 0))
    except Exception:
        pass

    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)
