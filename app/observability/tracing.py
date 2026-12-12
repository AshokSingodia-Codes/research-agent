import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)


def init_observability() -> None:
    """Initializes optional Sentry SDK and OpenTelemetry hooks when configured."""
    if settings.sentry_dsn:
        try:
            import sentry_sdk  # type: ignore[import-not-found]

            sentry_sdk.init(dsn=settings.sentry_dsn, environment=settings.env, traces_sample_rate=0.1)
            logger.info("Sentry observability initialized.")
        except ImportError:
            logger.warning("SENTRY_DSN is set but sentry-sdk is not installed.")
        except Exception as exc:
            logger.warning("Failed to initialize Sentry: %s", exc)


@contextmanager
def trace_span(name: str, attributes: dict[str, Any] | None = None) -> Iterator[None]:
    """Optional OpenTelemetry span wrapper (no-op if opentelemetry is not installed)."""
    try:
        from opentelemetry import trace  # type: ignore[import-not-found]

        tracer = trace.get_tracer("research-agent")
        with tracer.start_as_current_span(name, attributes=attributes or {}):
            yield
    except ImportError:
        yield
    except Exception:
        yield
