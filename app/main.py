from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.staticfiles import StaticFiles

from app.api.metrics import router as metrics_router
from app.api.routes import router as research_router
from app.config import settings
from app.db.session import init_db
from app.persistence.redis_store import redis_store
from app.persistence.worker import worker

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def validate_production_security() -> None:
    """Enforces strict fail-closed security requirements when running in production."""
    if settings.env.lower() != "production":
        return

    if settings.use_fake_redis:
        raise RuntimeError("CRITICAL: USE_FAKE_REDIS must be false in production.")

    if not settings.redis_url:
        raise RuntimeError("CRITICAL: REDIS_URL must be configured in production.")

    parsed_redis = urlparse(settings.redis_url)
    redis_host = (parsed_redis.hostname or "").lower()
    if redis_host in ("", "localhost", "127.0.0.1", "::1"):
        raise RuntimeError("CRITICAL: REDIS_URL must not point to localhost in production.")

    if not settings.stream_token_secret or len(settings.stream_token_secret) < 32:
        raise RuntimeError("CRITICAL: STREAM_TOKEN_SECRET must be at least 32 characters in production.")

    if not settings.checkpoint_hmac_key or len(settings.checkpoint_hmac_key) < 32:
        raise RuntimeError("CRITICAL: CHECKPOINT_HMAC_KEY must be at least 32 characters in production.")

    if not settings.api_key_pepper or len(settings.api_key_pepper) < 16:
        raise RuntimeError("CRITICAL: API_KEY_PEPPER must be at least 16 characters in production.")

    if any(origin == "*" for origin in settings.cors_origins):
        raise RuntimeError("CRITICAL: CORS allow_origins must not contain '*' in production.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Production security validation (fail closed)
    validate_production_security()

    # Initialize database tables
    init_db()

    # Startup: resume any incomplete or crashed workflows
    await worker.resume_interrupted_runs()

    # In-process worker task if RUN_WORKER_INPROCESS is true
    worker_task = None
    inprocess_worker = None
    if settings.run_worker_inprocess:
        import asyncio

        from app.worker import ResearchStreamWorker

        inprocess_worker = ResearchStreamWorker()

        async def _safe_worker_loop():
            import logging

            log = logging.getLogger("app.main")
            log.info("Starting in-process ResearchStreamWorker run_loop...")
            try:
                await inprocess_worker.run_loop()
                log.info("In-process ResearchStreamWorker run_loop exited cleanly.")
            except Exception as e:
                log.exception(f"In-process stream worker crashed: {e}")

        worker_task = asyncio.create_task(_safe_worker_loop())

    yield

    # Shutdown
    if worker_task is not None and inprocess_worker is not None:
        inprocess_worker.stop()
        try:
            await asyncio.wait_for(worker_task, timeout=5.0)
        except Exception:
            pass
    redis_store.flush()


app = FastAPI(
    title="Multi-Agent Research Assistant API",
    description="Production-grade multi-agent research platform with LangGraph, Redis durable checkpoints, hard budget enforcement, and step-level tracing.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def security_headers_and_body_limit_middleware(request: Request, call_next) -> Response:
    """Enforces max request body size and attaches defensive HTTP security headers."""
    max_bytes = settings.max_request_body_bytes
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                return JSONResponse(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    content={"detail": f"Request body exceeds maximum allowed size of {max_bytes} bytes."},
                )
        except ValueError:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"detail": "Invalid Content-Length header."},
            )

    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
        if len(body) > max_bytes:
            return JSONResponse(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                content={"detail": f"Request body exceeds maximum allowed size of {max_bytes} bytes."},
            )

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://cdn.tailwindcss.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'"
    )
    if settings.env.lower() == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# CORS Middleware: strict allowlist in production; localhost regex only in non-production
_is_prod = settings.env.lower() == "production"
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_origin_regex=None if _is_prod else r"http://localhost:\d+|http://127\.0\.0\.1:\d+",
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization", "Last-Event-ID", "Idempotency-Key"],
)

# Mount Routers
app.include_router(research_router)
app.include_router(metrics_router)

# Mount Static UI assets
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=FileResponse, tags=["Dashboard"])
async def serve_dashboard():
    """Serves the minimal single-page HTML viewer dashboard."""
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return HTMLResponse("<h1>Multi-Agent Research Assistant API is running</h1>")
