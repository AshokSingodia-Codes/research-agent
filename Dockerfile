# Multi-stage production Dockerfile for research-agent (API & Worker)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

WORKDIR /build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements/runtime.lock requirements/runtime.lock
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements/runtime.lock

# Final runtime image (read-only rootfs friendly: writable /tmp)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runner

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOME=/tmp \
    UVICORN_WORKERS=1

RUN apt-get update && apt-get upgrade -y --no-install-recommends && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --upgrade pip \
    && rm -rf /usr/local/lib/python3.12/ensurepip

RUN groupadd -r appgroup && useradd -r -g appgroup -d /app appuser

COPY --from=builder /install /usr/local
COPY . /app

RUN pip uninstall -y setuptools wheel || true \
    && find / -xdev -depth \( -iname "*setuptools*" -o -iname "*pkg_resources*" -o -iname "*wheel*" \) -exec rm -rf {} + 2>/dev/null || true \
    && chown -R appuser:appgroup /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers ${UVICORN_WORKERS:-1} --timeout-graceful-shutdown 30"]
