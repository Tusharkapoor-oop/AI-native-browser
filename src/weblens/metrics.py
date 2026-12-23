"""Dependency-free metrics collector with optional Prometheus export.

The collector records latency histograms and counters for the search router and
research engine. It works with no third-party libraries; Prometheus exposition
is produced on demand as plain text. If ``prometheus_client`` is installed, it
also exposes the metrics through that library's registry, but that path is
optional and lazily imported.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Timing:
    """One sampled timing in milliseconds."""

    name: str
    duration_ms: float
    labels: dict[str, str] = field(default_factory=dict)


class _Histogram:
    """In-memory histogram with configurable buckets (milliseconds)."""

    _DEFAULT_BUCKETS = (10.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10_000.0, float("inf"))

    def __init__(self, name: str, description: str = "", buckets: tuple[float, ...] | None = None):
        self.name = name
        self.description = description
        self.buckets = buckets or self._DEFAULT_BUCKETS
        self._lock = threading.Lock()
        self._sum: float = 0.0
        self._count: int = 0
        # Cumulative bucket counts maintained in observe(): bounded memory and
        # O(buckets) snapshots instead of retaining every sample forever.
        self._bucket_counts: list[int] = [0] * len(self.buckets)

    def observe(self, value_ms: float) -> None:
        with self._lock:
            self._sum += value_ms
            self._count += 1
            for index, bound in enumerate(self.buckets):
                if value_ms <= bound:
                    self._bucket_counts[index] += 1

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            counts = list(self._bucket_counts)
            total = self._sum
            count = self._count
        buckets: list[dict[str, object]] = [
            {"le": bound, "count": counts[index]} for index, bound in enumerate(self.buckets)
        ]
        return {
            "count": count,
            "sum": round(total, 3),
            "buckets": buckets,
        }

    def prometheus(self, labels: str = "") -> str:
        snap = self.snapshot()
        lines: list[str] = [f"# HELP {self.name} {self.description}", f"# TYPE {self.name} histogram"]
        buckets = snap.get("buckets")
        bucket_list: list[dict[str, object]] = list(buckets) if isinstance(buckets, list) else []
        # ``labels`` is a comma-prefixed suffix such as ``,tool="x"``.
        # Bucket series already have an ``le`` label; append to that set. Other
        # series wrap the suffix in braces so exposition stays valid.
        for bucket in bucket_list:
            le_value = bucket.get("le")
            le = "+Inf" if le_value == float("inf") else str(le_value)
            lines.append(f'{self.name}_bucket{{le="{le}"{labels}}} {bucket["count"]}')
        suffix = f"{{{labels.lstrip(',')}}}" if labels else ""
        lines.append(f"{self.name}_count{suffix} {snap['count']}")
        lines.append(f"{self.name}_sum{suffix} {snap['sum']}")
        return "\n".join(lines) + "\n"


class _Counter:
    def __init__(self, name: str, description: str = ""):
        self.name = name
        self.description = description
        self._lock = threading.Lock()
        self._value: int = 0

    def inc(self, delta: int = 1) -> None:
        with self._lock:
            self._value += delta

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {"count": self._value}

    def prometheus(self, labels: str = "") -> str:
        snap = self.snapshot()
        # ``labels`` is a comma-prefixed suffix such as ``,provider="x"``.
        suffix = f"{{{labels.lstrip(',')}}}" if labels else ""
        # Counter names already end in ``_total``; appending another one emits
        # invalid ``*_total_total`` series that Prometheus parses as unknown.
        metric_name = self.name if self.name.endswith("_total") else f"{self.name}_total"
        return (
            f"# HELP {metric_name} {self.description}\n"
            f"# TYPE {metric_name} counter\n"
            f"{metric_name}{suffix} {snap['count']}\n"
        )


class MetricsCollector:
    """Shared collector for provider timings and research counters.

    Use the module-level ``METRICS`` singleton, or construct a local instance
    for tests.
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self._lock = threading.Lock()
        self._provider_histogram: dict[str, _Histogram] = defaultdict(
            lambda: _Histogram("weblens_provider_request_duration_ms", "Provider request latency")
        )
        self._provider_failures: dict[str, _Counter] = defaultdict(
            lambda: _Counter("weblens_provider_failures_total", "Provider failure count")
        )
        self._research_iterations = _Counter("weblens_research_iterations_total", "Research iterations executed")
        self._research_searches = _Counter("weblens_research_searches_total", "Research searches executed")
        self._extra: dict[str, Any] = {}
        self._tool_histogram: dict[str, _Histogram] = defaultdict(
            lambda: _Histogram("weblens_tool_call_duration_ms", "MCP tool call latency")
        )
        self._tool_errors: dict[str, _Counter] = defaultdict(
            lambda: _Counter("weblens_tool_errors_total", "MCP tool error count")
        )
        self._tool_cancelled: dict[str, _Counter] = defaultdict(
            lambda: _Counter("weblens_tool_cancelled_total", "MCP tool cancellation count")
        )
        self._tool_calls_total = _Counter("weblens_tool_calls_total", "MCP tool calls executed")

    def record_provider_timing(self, provider: str, duration_ms: float, *, status: str = "ok") -> None:
        if not self.enabled:
            return
        self._provider_histogram[provider].observe(duration_ms)
        if status != "ok":
            self._provider_failures[provider].inc()

    def record_research_iteration(self, iteration: int = 1) -> None:
        if not self.enabled:
            return
        self._research_iterations.inc(iteration)

    def record_research_search(self, searches: int = 1) -> None:
        if not self.enabled:
            return
        self._research_searches.inc(searches)

    def record_tool_timing(self, tool: str, duration_ms: float, *, status: str = "ok") -> None:
        """Record tool latency; client cancellation is not a server error."""
        if not self.enabled:
            return
        self._tool_histogram[tool].observe(duration_ms)
        self._tool_calls_total.inc()
        if status == "cancelled":
            self._tool_cancelled[tool].inc()
        elif status != "ok":
            self._tool_errors[tool].inc()

    def set(self, key: str, value: object) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._extra[key] = value

    def as_dict(self) -> dict[str, object]:
        if not self.enabled:
            return {"enabled": False}
        with self._lock:
            extra = dict(self._extra)
        return {
            "enabled": True,
            "providers": {
                name: {
                    "duration_ms": hist.snapshot(),
                    "failures": self._provider_failures[name].snapshot()["count"],
                }
                for name, hist in self._provider_histogram.items()
            },
            "research": {
                "iterations": self._research_iterations.snapshot()["count"],
                "searches": self._research_searches.snapshot()["count"],
            },
            "tools": {
                "calls": self._tool_calls_total.snapshot()["count"],
                "by_tool": {
                    name: {
                        "duration_ms": hist.snapshot(),
                        "errors": self._tool_errors[name].snapshot()["count"],
                        "cancelled": self._tool_cancelled[name].snapshot()["count"],
                    }
                    for name, hist in self._tool_histogram.items()
                },
            },
            "extra": extra,
        }

    def prometheus(self) -> str:
        """Return Prometheus exposition text for all metrics."""
        if not self.enabled:
            return ""
        parts: list[str] = []
        for name, hist in self._provider_histogram.items():
            parts.append(hist.prometheus(labels=f',provider="{name}"'))
        for name, counter in self._provider_failures.items():
            parts.append(counter.prometheus(labels=f',provider="{name}"'))
        parts.append(self._research_iterations.prometheus())
        parts.append(self._research_searches.prometheus())
        parts.append(self._tool_calls_total.prometheus())
        for name, hist in self._tool_histogram.items():
            parts.append(hist.prometheus(labels=f',tool="{name}"'))
        for name, counter in self._tool_errors.items():
            parts.append(counter.prometheus(labels=f',tool="{name}"'))
        for name, counter in self._tool_cancelled.items():
            parts.append(counter.prometheus(labels=f',tool="{name}"'))
        return "".join(parts)

    @contextmanager
    def time_provider(self, provider: str, *, status: str = "ok") -> Iterator[None]:
        """Context manager that records one provider timing on exit."""
        start = time.perf_counter()
        try:
            yield
        finally:
            self.record_provider_timing(provider, (time.perf_counter() - start) * 1000, status=status)


METRICS = MetricsCollector()


def _try_attach_prometheus() -> None:
    """If prometheus_client is installed, mirror METRICS into a real registry."""
    try:
        from prometheus_client import CollectorRegistry, Counter, Histogram  # type: ignore[import]
    except ImportError:
        return

    registry = CollectorRegistry()
    histograms: dict[str, Histogram] = {}
    counters: dict[str, Counter] = {}

    def _observe(provider: str, duration_ms: float) -> None:
        if provider not in histograms:
            histograms[provider] = Histogram(
                "weblens_provider_request_duration_ms",
                "Provider request latency",
                ["provider"],
                registry=registry,
            )
        # The metric is named ``..._duration_ms``; mirror milliseconds so the
        # exported unit matches the name.
        histograms[provider].labels(provider=provider).observe(duration_ms)

    def _fail(provider: str) -> None:
        if provider not in counters:
            counters[provider] = Counter(
                "weblens_provider_failures_total",
                "Provider failure count",
                ["provider"],
                registry=registry,
            )
        counters[provider].labels(provider=provider).inc()

    # Monkey-patch the singleton so future calls push into the real registry too.
    original_record = METRICS.record_provider_timing

    def _patched(provider: str, duration_ms: float, *, status: str = "ok") -> None:
        original_record(provider, duration_ms, status=status)
        try:
            _observe(provider, duration_ms)
            if status != "ok":
                _fail(provider)
        except Exception:
            pass

    METRICS.record_provider_timing = _patched  # type: ignore[method-assign]


# Attach lazily on first import; safe to call repeatedly.
_try_attach_prometheus()
