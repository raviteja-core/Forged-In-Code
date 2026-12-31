import math
import threading
from collections.abc import Sequence

CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

DEFAULT_HTTP_BUCKETS: tuple[float, ...] = (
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
)


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _format_number(value: float | int) -> str:
    if isinstance(value, int):
        return str(value)
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if math.isnan(value):
        return "NaN"
    return f"{value:g}"


def _format_labels(label_names: tuple[str, ...], label_values: tuple[str, ...]) -> str:
    if not label_names:
        return ""
    pairs = [
        f'{name}="{_escape_label_value(val)}"'
        for name, val in zip(label_names, label_values, strict=True)
    ]
    return "{" + ",".join(pairs) + "}"


class Counter:
    def __init__(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("Counter increment must be non-negative")
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def get(self, **labels: str) -> float:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            return self._values.get(key, 0.0)

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} counter",
        ]
        with self._lock:
            items = sorted(self._values.items())
        if not items and not self.label_names:
            lines.append(f"{self.name} 0")
            return lines
        for key, value in items:
            lines.append(f"{self.name}{_format_labels(self.label_names, key)} {value:g}")
        return lines


class Gauge:
    def __init__(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def dec(self, amount: float = 1.0, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) - amount

    def set(self, value: float, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            self._values[key] = float(value)

    def get(self, **labels: str) -> float:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            return self._values.get(key, 0.0)

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} gauge",
        ]
        with self._lock:
            items = sorted(self._values.items())
        if not items and not self.label_names:
            lines.append(f"{self.name} 0")
            return lines
        for key, value in items:
            lines.append(f"{self.name}{_format_labels(self.label_names, key)} {value:g}")
        return lines


class Histogram:
    def __init__(
        self,
        name: str,
        help_text: str,
        label_names: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_HTTP_BUCKETS,
    ) -> None:
        self.name = name
        self.help_text = help_text
        self.label_names = tuple(label_names)
        self.buckets = tuple(sorted(buckets))
        self._lock = threading.Lock()
        # key -> [bucket_counts..., total_sum, total_count]
        self._buckets: dict[tuple[str, ...], list[int]] = {}
        self._sums: dict[tuple[str, ...], float] = {}
        self._counts: dict[tuple[str, ...], int] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = tuple(str(labels[name]) for name in self.label_names)
        with self._lock:
            bucket_counts = self._buckets.get(key)
            if bucket_counts is None:
                bucket_counts = [0] * len(self.buckets)
                self._buckets[key] = bucket_counts
                self._sums[key] = 0.0
                self._counts[key] = 0
            for idx, bound in enumerate(self.buckets):
                if value <= bound:
                    bucket_counts[idx] += 1
            self._sums[key] += value
            self._counts[key] += 1

    def render(self) -> list[str]:
        lines = [
            f"# HELP {self.name} {_escape_help(self.help_text)}",
            f"# TYPE {self.name} histogram",
        ]
        with self._lock:
            keys = sorted(self._counts.keys())
            snapshot = [(k, list(self._buckets[k]), self._sums[k], self._counts[k]) for k in keys]

        for key, bucket_counts, total_sum, total_count in snapshot:
            base_names = self.label_names + ("le",)
            for bound, count in zip(self.buckets, bucket_counts, strict=True):
                labels = _format_labels(base_names, key + (_format_number(bound),))
                lines.append(f"{self.name}_bucket{labels} {count}")
            inf_labels = _format_labels(base_names, key + ("+Inf",))
            lines.append(f"{self.name}_bucket{inf_labels} {total_count}")
            base_labels = _format_labels(self.label_names, key)
            lines.append(f"{self.name}_sum{base_labels} {total_sum:.6f}")
            lines.append(f"{self.name}_count{base_labels} {total_count}")
        return lines


class MetricsRegistry:
    def __init__(self) -> None:
        self._metrics: list[Counter | Gauge | Histogram] = []

    def counter(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> Counter:
        metric = Counter(name, help_text, label_names)
        self._metrics.append(metric)
        return metric

    def gauge(self, name: str, help_text: str, label_names: Sequence[str] = ()) -> Gauge:
        metric = Gauge(name, help_text, label_names)
        self._metrics.append(metric)
        return metric

    def histogram(
        self,
        name: str,
        help_text: str,
        label_names: Sequence[str] = (),
        buckets: Sequence[float] = DEFAULT_HTTP_BUCKETS,
    ) -> Histogram:
        metric = Histogram(name, help_text, label_names, buckets)
        self._metrics.append(metric)
        return metric

    def render(self) -> str:
        lines: list[str] = []
        for metric in self._metrics:
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"


registry = MetricsRegistry()

http_requests_total = registry.counter(
    "forgerun_http_requests_total",
    "Total number of HTTP requests handled by the API.",
    ("method", "route", "status"),
)
http_request_duration_seconds = registry.histogram(
    "forgerun_http_request_duration_seconds",
    "HTTP request latency in seconds.",
    ("method", "route"),
)
http_active_requests = registry.gauge(
    "forgerun_http_active_requests",
    "Number of in-flight HTTP requests currently being handled by the API.",
)
submissions_total = registry.counter(
    "forgerun_submissions_total",
    "Total number of newly accepted code submissions.",
    ("language",),
)
submissions_duplicate_total = registry.counter(
    "forgerun_submissions_duplicate_total",
    "Total number of idempotent duplicate submission requests.",
)
submissions_canceled_total = registry.counter(
    "forgerun_submissions_canceled_total",
    "Total number of canceled submission attempts.",
)
rate_limit_rejected_total = registry.counter(
    "forgerun_rate_limit_rejected_total",
    "Total number of requests rejected by Redis rate limiting.",
    ("scope",),
)
auth_events_total = registry.counter(
    "forgerun_auth_events_total",
    "Total number of authentication and authorization events.",
    ("event", "outcome"),
)
redis_errors_total = registry.counter(
    "forgerun_redis_errors_total",
    "Total number of Redis operational errors encountered by the API.",
    ("operation",),
)


def render_metrics() -> str:
    return registry.render()
