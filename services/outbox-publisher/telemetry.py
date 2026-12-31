"""Zero-dependency stdlib observability helpers for ForgeRun Python worker services.

Provides:
- Prometheus text exposition (`/metrics`) and `/healthz` HTTP server (`MetricsHttpServer`).
- Thread-safe counters, gauges, and histograms (`MetricsRegistry`).
- Structured JSON logging with required ForgeRun correlation/trace fields.
- W3C `traceparent` generation, validation, and Kafka header propagation helpers.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

DEFAULT_LATENCY_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
)

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_ALL_ZERO_TRACE = "0" * 32
_ALL_ZERO_SPAN = "0" * 16


def parse_traceparent(value: str | None) -> tuple[str, str, str] | None:
    """Validates and parses a W3C traceparent header into `(trace_id, span_id, flags)`."""
    if not value:
        return None
    normalized = value.strip().lower()
    match = _TRACEPARENT_RE.match(normalized)
    if not match:
        return None
    version, trace_id, span_id, flags = match.groups()
    if version == "ff" or trace_id == _ALL_ZERO_TRACE or span_id == _ALL_ZERO_SPAN:
        return None
    return trace_id, span_id, flags


def extract_trace_id(traceparent: str | None) -> str | None:
    parsed = parse_traceparent(traceparent)
    return parsed[0] if parsed else None


def generate_traceparent(trace_id: str | None = None, sampled: bool = True) -> str:
    """Generates a valid W3C `traceparent` value, reusing `trace_id` when valid."""
    tid = (trace_id or "").strip().lower()
    if len(tid) != 32 or not all(ch in "0123456789abcdef" for ch in tid) or tid == _ALL_ZERO_TRACE:
        tid = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    while span_id == _ALL_ZERO_SPAN:
        span_id = secrets.token_hex(8)
    flags = "01" if sampled else "00"
    return f"00-{tid}-{span_id}-{flags}"


def ensure_traceparent(incoming: str | None = None, seed_uuid: UUID | str | None = None) -> str:
    """Returns a valid W3C `traceparent`, propagating `incoming` or deriving a trace ID."""
    parsed = parse_traceparent(incoming)
    if parsed:
        # Preserve trace_id and sampling flag while assigning a fresh child span_id.
        trace_id, _parent_span_id, flags = parsed
        sampled = (int(flags, 16) & 0x01) == 0x01
        return generate_traceparent(trace_id=trace_id, sampled=sampled)
    derived_tid: str | None = None
    if seed_uuid is not None:
        raw = str(seed_uuid).replace("-", "").lower()
        if len(raw) == 32 and all(ch in "0123456789abcdef" for ch in raw):
            derived_tid = raw
    return generate_traceparent(trace_id=derived_tid, sampled=True)


def extract_kafka_header(
    headers: Sequence[tuple[str, bytes | None]] | None, name: str
) -> str | None:
    """Extracts a UTF-8 header value from an aiokafka record's `headers` sequence."""
    if not headers:
        return None
    target = name.lower()
    for key, val in headers:
        if key.lower() == target and val is not None:
            return val.decode("utf-8", errors="replace").strip() or None
    return None


def encode_kafka_headers(
    *,
    correlation_id: UUID | str | None = None,
    causation_id: UUID | str | None = None,
    traceparent: str | None = None,
    extra: dict[str, str] | None = None,
) -> list[tuple[str, bytes]]:
    """Encodes correlation, causation, and W3C traceparent headers for Kafka records."""
    out: list[tuple[str, bytes]] = []
    if correlation_id is not None:
        out.append(("correlation_id", str(correlation_id).encode("utf-8")))
    if causation_id is not None:
        out.append(("causation_id", str(causation_id).encode("utf-8")))
    if traceparent:
        out.append(("traceparent", traceparent.encode("utf-8")))
    if extra:
        for key, value in extra.items():
            out.append((key, str(value).encode("utf-8")))
    return out


class StructuredJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON matching ForgeRun's worker logging schema."""

    def __init__(self, service_name: str):
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service", self.service_name),
            "trace_id": getattr(record, "trace_id", None),
            "correlation_id": _stringify_opt(getattr(record, "correlation_id", None)),
            "submission_id": _stringify_opt(getattr(record, "submission_id", None)),
            "attempt_id": _stringify_opt(getattr(record, "attempt_id", None)),
            "event": getattr(record, "event", "log"),
            "message": record.getMessage(),
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            for key, value in extra_fields.items():
                if key not in payload:
                    payload[key] = _stringify_opt(value) if isinstance(value, UUID) else value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True, default=str)


def _stringify_opt(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def configure_json_logging(service_name: str, level: str | None = None) -> logging.Logger:
    """Configures a dedicated JSON logger for a ForgeRun worker service."""
    logger = logging.getLogger(service_name)
    resolved = (level or os.environ.get("LOG_LEVEL", "INFO")).upper()
    logger.setLevel(getattr(logging, resolved, logging.INFO))
    if not any(isinstance(h.formatter, StructuredJsonFormatter) for h in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(StructuredJsonFormatter(service_name))
        logger.addHandler(handler)
    logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    *,
    service: str | None = None,
    trace_id: str | None = None,
    correlation_id: UUID | str | None = None,
    submission_id: UUID | str | None = None,
    attempt_id: UUID | str | None = None,
    exc_info: bool = False,
    **fields: Any,
) -> None:
    extra: dict[str, Any] = {
        "event": event,
        "trace_id": trace_id,
        "correlation_id": _stringify_opt(correlation_id),
        "submission_id": _stringify_opt(submission_id),
        "attempt_id": _stringify_opt(attempt_id),
        "fields": fields,
    }
    if service:
        extra["service"] = service
    logger.log(level, message, extra=extra, exc_info=exc_info)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(label_names: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not label_names:
        return ""
    pairs = [f'{k}="{_escape_label_value(v)}"' for k, v in zip(label_names, values, strict=True)]
    return "{" + ",".join(pairs) + "}"


class _HistogramState:
    def __init__(self, buckets: tuple[float, ...]):
        self.buckets = buckets
        self.counts = [0] * len(buckets)
        self.count = 0
        self.sum = 0.0

    def observe(self, value: float) -> None:
        clamped = max(0.0, float(value))
        for idx, bound in enumerate(self.buckets):
            if clamped <= bound:
                self.counts[idx] += 1
        self.count += 1
        self.sum += clamped


class MetricsRegistry:
    """Minimal thread-safe Prometheus text-format metrics registry (zero external deps)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, tuple[str, tuple[str, ...], dict[tuple[str, ...], float]]] = {}
        self._gauges: dict[str, tuple[str, tuple[str, ...], dict[tuple[str, ...], float]]] = {}
        self._histograms: dict[
            str,
            tuple[str, tuple[str, ...], tuple[float, ...], dict[tuple[str, ...], _HistogramState]],
        ] = {}

    def register_counter(
        self, name: str, help_text: str, label_names: tuple[str, ...] = ()
    ) -> None:
        with self._lock:
            self._counters.setdefault(name, (help_text, label_names, {}))

    def register_gauge(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> None:
        with self._lock:
            self._gauges.setdefault(name, (help_text, label_names, {}))

    def register_histogram(
        self,
        name: str,
        help_text: str,
        label_names: tuple[str, ...] = (),
        buckets: tuple[float, ...] = DEFAULT_LATENCY_BUCKETS,
    ) -> None:
        with self._lock:
            self._histograms.setdefault(name, (help_text, label_names, buckets, {}))

    def inc_counter(self, name: str, value: float = 1.0, **labels: str) -> None:
        with self._lock:
            help_text, label_names, series = self._counters[name]
            key = tuple(str(labels[k]) for k in label_names)
            series[key] = series.get(key, 0.0) + value
            self._counters[name] = (help_text, label_names, series)

    def set_gauge(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            help_text, label_names, series = self._gauges[name]
            key = tuple(str(labels[k]) for k in label_names)
            series[key] = float(value)
            self._gauges[name] = (help_text, label_names, series)

    def observe_histogram(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            help_text, label_names, buckets, series = self._histograms[name]
            key = tuple(str(labels[k]) for k in label_names)
            state = series.get(key)
            if state is None:
                state = _HistogramState(buckets)
                series[key] = state
            state.observe(value)
            self._histograms[name] = (help_text, label_names, buckets, series)

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            for name, (help_text, label_names, series) in self._counters.items():
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} counter")
                if not label_names and not series:
                    lines.append(f"{name} 0")
                else:
                    for key, val in sorted(series.items()):
                        lbl = _format_labels(label_names, key)
                        formatted = str(int(val)) if val.is_integer() else f"{val:.6f}"
                        lines.append(f"{name}{lbl} {formatted}")

            for name, (help_text, label_names, series) in self._gauges.items():
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} gauge")
                if not label_names and not series:
                    lines.append(f"{name} 0")
                else:
                    for key, val in sorted(series.items()):
                        lbl = _format_labels(label_names, key)
                        formatted = str(int(val)) if val.is_integer() else f"{val:.6f}"
                        lines.append(f"{name}{lbl} {formatted}")

            for name, (help_text, label_names, buckets, series) in self._histograms.items():
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} histogram")
                if not label_names and not series:
                    for bound in buckets:
                        lines.append(f'{name}_bucket{{le="{bound}"}} 0')
                    lines.append(f'{name}_bucket{{le="+Inf"}} 0')
                    lines.append(f"{name}_sum 0")
                    lines.append(f"{name}_count 0")
                else:
                    for key, state in sorted(series.items()):
                        base_pairs = [
                            f'{k}="{_escape_label_value(v)}"'
                            for k, v in zip(label_names, key, strict=True)
                        ]
                        base_lbl = "{" + ",".join(base_pairs) + "}" if base_pairs else ""
                        for bound, count in zip(state.buckets, state.counts, strict=True):
                            le_pair = f'le="{bound}"'
                            lbl = (
                                "{" + ",".join([*base_pairs, le_pair]) + "}"
                                if base_pairs
                                else "{" + le_pair + "}"
                            )
                            lines.append(f"{name}_bucket{lbl} {count}")
                        inf_pair = 'le="+Inf"'
                        inf_lbl = (
                            "{" + ",".join([*base_pairs, inf_pair]) + "}"
                            if base_pairs
                            else "{" + inf_pair + "}"
                        )
                        lines.append(f"{name}_bucket{inf_lbl} {state.count}")
                        lines.append(f"{name}_sum{base_lbl} {state.sum:.6f}")
                        lines.append(f"{name}_count{base_lbl} {state.count}")

        return "\n".join(lines) + "\n"


def parse_bind_addr(addr: str) -> tuple[str, int]:
    """Parses `host:port` (e.g. `0.0.0.0:9101` or `:9101`) into `(host, port)`."""
    raw = addr.strip()
    if ":" not in raw:
        raise ValueError(f"Invalid metrics bind address {addr!r}; expected host:port")
    host, port_str = raw.rsplit(":", 1)
    return (host or "0.0.0.0"), int(port_str)


MAX_CONCURRENT_METRICS_CONNECTIONS = 32
METRICS_SOCKET_TIMEOUT_SECONDS = 2


class MetricsHttpServer:
    """Background daemon HTTP server exposing `/metrics`, `/healthz`, and `/readyz`."""

    def __init__(
        self,
        addr: str,
        registry: MetricsRegistry,
        service_name: str,
        *,
        max_connections: int = MAX_CONCURRENT_METRICS_CONNECTIONS,
        socket_timeout: float = METRICS_SOCKET_TIMEOUT_SECONDS,
    ):
        self.addr = addr
        self.host, self.port = parse_bind_addr(addr)
        self.registry = registry
        self.service_name = service_name
        self.max_connections = max(1, max_connections)
        self.socket_timeout = socket_timeout
        self._conn_semaphore = threading.BoundedSemaphore(self.max_connections)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> tuple[str, int]:
        if self._server is not None:
            return self._server.server_address[0], int(self._server.server_address[1])

        registry = self.registry
        service_name = self.service_name
        conn_semaphore = self._conn_semaphore
        socket_timeout = self.socket_timeout
        health_body = (json.dumps({"status": "ok", "service": service_name}) + "\n").encode("utf-8")

        class _Handler(BaseHTTPRequestHandler):
            timeout = socket_timeout

            def handle_one_request(self) -> None:
                if not conn_semaphore.acquire(blocking=False):
                    self._send_raw_503()
                    return
                try:
                    super().handle_one_request()
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    return
                finally:
                    conn_semaphore.release()

            def _send_raw_503(self) -> None:
                try:
                    self.wfile.write(
                        b"HTTP/1.1 503 Service Unavailable\r\n"
                        b"Content-Type: text/plain; charset=utf-8\r\n"
                        b"Content-Length: 0\r\n"
                        b"Connection: close\r\n\r\n"
                    )
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    return

            def do_GET(self) -> None:  # noqa: N802
                self._respond(send_body=True)

            def do_HEAD(self) -> None:  # noqa: N802
                self._respond(send_body=False)

            def do_POST(self) -> None:  # noqa: N802
                self._method_not_allowed()

            def do_PUT(self) -> None:  # noqa: N802
                self._method_not_allowed()

            def do_DELETE(self) -> None:  # noqa: N802
                self._method_not_allowed()

            def do_PATCH(self) -> None:  # noqa: N802
                self._method_not_allowed()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._method_not_allowed()

            def _method_not_allowed(self) -> None:
                self._write(405, "text/plain; charset=utf-8", b"method not allowed\n", True)

            def _respond(self, *, send_body: bool) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/metrics":
                    body = registry.render_prometheus().encode("utf-8")
                    self._write(200, "text/plain; version=0.0.4; charset=utf-8", body, send_body)
                elif path in ("/healthz", "/readyz"):
                    self._write(200, "application/json", health_body, send_body)
                else:
                    self._write(404, "text/plain; charset=utf-8", b"not found\n", send_body)

            def _write(self, status: int, content_type: str, body: bytes, send_body: bool) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if send_body:
                        self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    return

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._handler_class = _Handler
        self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name=f"{service_name}-metrics",
            daemon=True,
        )
        self._thread.start()
        return self._server.server_address[0], int(self._server.server_address[1])

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
