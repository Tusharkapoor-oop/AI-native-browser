"""Structured per-request telemetry for the managed fetcher.

``TelemetryCollector`` produces lightweight, JSON-serializable spans that a
caller can forward to a logging pipeline or metrics store.  It intentionally
keeps the dependency surface tiny: only stdlib ``logging`` and ``dataclasses``.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

SpanKind = Literal["fetch", "redirect", "cache", "captcha"]
Outcome = Literal["success", "failure", "timeout", "blocked", "retry", "cache_hit", "stale"]


@dataclass
class FetchTelemetry:
    """One record summarizing a request attempt or final outcome."""

    span_id: str
    trace_id: str = ""
    url: str = ""
    method: str = "GET"
    host: str = ""
    proxy: str | None = None
    profile: str = ""
    attempt: int = 0
    max_attempts: int = 0
    status: int | None = None
    block_type: str | None = None
    error: str | None = None
    error_code: str | None = None
    retry_after: float | None = None
    elapsed_ms: float = 0.0
    bytes_read: int = 0
    truncated: bool = False
    cache_hit: bool = False
    stale: bool = False
    outcome: Outcome = "success"
    kind: SpanKind = "fetch"
    tags: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_json(self) -> str:
        return json.dumps(self.as_dict(), default=str, ensure_ascii=False)


@dataclass
class RequestSpan:
    """Mutable context captured while a request is in flight."""

    span_id: str
    trace_id: str
    url: str
    method: str
    host: str
    started_at: float = field(default_factory=time.monotonic)
    attempt: int = 1
    proxy: str | None = None
    profile: str = ""

    # Internal mutable state; not part of the emitted payload.
    _attributes: dict[str, Any] = field(default_factory=dict, init=False)
    _final: FetchTelemetry | None = field(default=None, init=False)

    def set_attr(self, key: str, value: Any) -> None:
        self._attributes[key] = value

    def get_attr(self, key: str, default: Any = None) -> Any:
        return self._attributes.get(key, default)

    def finish(
        self,
        *,
        outcome: Outcome = "success",
        status: int | None = None,
        bytes_read: int = 0,
        error: str | None = None,
        error_code: str | None = None,
        block_type: str | None = None,
        retry_after: float | None = None,
        truncated: bool = False,
        cache_hit: bool = False,
        stale: bool = False,
        kind: SpanKind = "fetch",
        tags: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> FetchTelemetry:
        elapsed_ms = max(0.0, (time.monotonic() - self.started_at) * 1000)
        telemetry = FetchTelemetry(
            span_id=self.span_id,
            trace_id=self.trace_id,
            url=self.url,
            method=self.method,
            host=self.host,
            proxy=self.proxy,
            profile=self.profile,
            attempt=self.attempt,
            status=status,
            block_type=block_type,
            error=error,
            error_code=error_code,
            retry_after=retry_after,
            elapsed_ms=elapsed_ms,
            bytes_read=bytes_read,
            truncated=truncated,
            cache_hit=cache_hit,
            stale=stale,
            outcome=outcome,
            kind=kind,
            tags=tags or {},
        )
        if extra:
            for k, v in extra.items():
                setattr(telemetry, k, v)
        self._final = telemetry
        return telemetry

    @property
    def finished(self) -> FetchTelemetry | None:
        return self._final


class TelemetryCollector:
    """Factory + sink for request spans.

    A single collector is owned by ``SafeFetcher``.  Spans can be emitted to the
    configured logger as JSON, or inspected synchronously in tests via
    ``recent()``.
    """

    def __init__(
        self,
        logger: logging.Logger | None = None,
        *,
        emit_json: bool = True,
        keep_recent: int = 100,
    ) -> None:
        self.log = logger or logging.getLogger("weblens.net.telemetry")
        self.emit_json = emit_json
        self._keep_recent = max(0, keep_recent)
        self._recent: list[FetchTelemetry] = []

    def start(
        self,
        *,
        url: str,
        method: str = "GET",
        host: str = "",
        span_id: str = "",
        trace_id: str = "",
        proxy: str | None = None,
        profile: str = "",
    ) -> RequestSpan:
        return RequestSpan(
            span_id=span_id or self._new_id(),
            trace_id=trace_id or self._new_id(),
            url=url,
            method=method,
            host=host,
            proxy=proxy,
            profile=profile,
        )

    def emit(self, span: RequestSpan) -> FetchTelemetry | None:
        final = span.finished
        if final is None:
            final = span.finish(outcome="failure", error="emit called before finish")
        self._recent.append(final)
        if self._keep_recent and len(self._recent) > self._keep_recent:
            self._recent.pop(0)
        if self.emit_json:
            self.log.info(final.as_json())
        return final

    def recent(self, *, host: str | None = None, limit: int = 10) -> list[FetchTelemetry]:
        items = list(self._recent)
        if host:
            items = [item for item in items if item.host == host]
        return items[-limit:] if limit else items

    def clear(self) -> None:
        self._recent.clear()

    def _new_id(self) -> str:
        return str(int(time.time() * 1_000_000) & 0xFFFFFFFF)
