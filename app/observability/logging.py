import contextvars
import json
import logging
from datetime import UTC, datetime
from typing import Any

_request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
_run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)
_user_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("user_id", default=None)
_node_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("node", default=None)


def bind_log_context(
    *,
    request_id: str | None = None,
    run_id: str | None = None,
    user_id: str | None = None,
    node: str | None = None,
) -> None:
    if request_id is not None:
        _request_id_var.set(request_id)
    if run_id is not None:
        _run_id_var.set(run_id)
    if user_id is not None:
        _user_id_var.set(user_id)
    if node is not None:
        _node_var.set(node)


def clear_log_context() -> None:
    _request_id_var.set(None)
    _run_id_var.set(None)
    _user_id_var.set(None)
    _node_var.set(None)


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON with correlation fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", None) or _request_id_var.get(),
            "run_id": getattr(record, "run_id", None) or _run_id_var.get(),
            "user_id": getattr(record, "user_id", None) or _user_id_var.get(),
            "node": getattr(record, "node", None) or _node_var.get(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    """Configures root logger with structured JSON formatting."""
    root = logging.getLogger()
    root.setLevel(level)
    handler = logging.StreamHandler()
    handler.setFormatter(JsonLogFormatter())
    root.handlers = [handler]
