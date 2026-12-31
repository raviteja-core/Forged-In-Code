import contextvars
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="")
span_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("span_id", default="")
correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default=""
)
submission_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("submission_id", default="")
attempt_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("attempt_id", default="")

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_SENSITIVE_KEY_SUBSTRINGS = (
    "password",
    "secret",
    "token",
    "authorization",
    "source_code",
    "jwt",
    "cookie",
    "api_key",
)
_STANDARD_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


def parse_or_create_traceparent(header_value: str | None) -> tuple[str, str, str]:
    """Extracts W3C traceparent or generates a new one.

    Returns (trace_id, span_id, formatted_traceparent).
    """
    if header_value:
        match = _TRACEPARENT_RE.match(header_value.strip().lower())
        if match:
            trace_id, _parent_span_id, flags = match.groups()
            if trace_id != "0" * 32 and _parent_span_id != "0" * 16:
                new_span_id = secrets.token_hex(8)
                return trace_id, new_span_id, f"00-{trace_id}-{new_span_id}-{flags}"

    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    return trace_id, span_id, f"00-{trace_id}-{span_id}-01"


def get_trace_id() -> str:
    return trace_id_var.get() or ""


def get_correlation_id() -> str:
    return correlation_id_var.get() or str(uuid4())


def get_traceparent() -> str | None:
    trace_id = trace_id_var.get()
    span_id = span_id_var.get()
    if trace_id and span_id:
        return f"00-{trace_id}-{span_id}-01"
    return None


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(sub in lowered for sub in _SENSITIVE_KEY_SUBSTRINGS)


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): "[REDACTED]" if _is_sensitive_key(str(k)) else _sanitize_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": "api",
            "trace_id": trace_id_var.get() or None,
            "correlation_id": correlation_id_var.get() or None,
            "submission_id": submission_id_var.get() or None,
            "attempt_id": attempt_id_var.get() or None,
            "event": getattr(record, "event", record.name),
            "message": record.getMessage(),
        }

        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_ATTRS or key in payload or key.startswith("_"):
                continue
            if _is_sensitive_key(key):
                payload[key] = "[REDACTED]"
            else:
                payload[key] = _sanitize_value(value)

        return json.dumps(payload, separators=(",", ":"), default=str)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger("forgerun.api")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if not any(isinstance(h.formatter, JsonLogFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.handlers.clear()
        root.addHandler(handler)
        root.propagate = False
