"""Resilience primitives: token bucket, backoff, circuit breaker, host limits."""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Literal

Outcome = Literal["success", "failure", "timeout", "blocked"]


@dataclass
class TokenBucket:
    """Simple async token bucket with floating-point rate and burst capacity."""

    rate: float = 1.0
    burst: int = 3
    _tokens: float = field(init=False)
    _last: float = field(default_factory=time.monotonic, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    def __post_init__(self) -> None:
        # A configured burst is immediately usable. Starting at zero silently
        # inserted one full refill delay before every host's first request.
        self._tokens = float(self.burst)

    async def acquire(self, n: float = 1.0) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
            self._last = now
            if self._tokens < n:
                wait = (n - self._tokens) / self.rate if self.rate > 0 else 0.0
                if wait > 0:
                    await asyncio.sleep(wait)
                    self._tokens = n
            self._tokens -= n


@dataclass
class BackoffPolicy:
    base_s: float = 1.0
    cap_s: float = 60.0
    max_attempts: int = 3

    def delay(self, attempt: int) -> float:
        if attempt < 0:
            return 0.0
        exp = self.base_s * (2**attempt)
        return min(exp, self.cap_s) * random.uniform(0.5, 1.0)


@dataclass
class CircuitBreaker:
    """Per-host circuit breaker with exponential-cooldown recovery."""

    failure_threshold: int = 5
    recovery_s: float = 30.0
    _failures: dict[str, int] = field(default_factory=dict, init=False)
    _last_failure: dict[str, float] = field(default_factory=dict, init=False)
    _state: dict[str, Literal["closed", "open"]] = field(default_factory=dict, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def is_open(self, host: str) -> bool:
        async with self._lock:
            if self._state.get(host) != "open":
                return False
            last = self._last_failure.get(host, 0.0)
            if time.monotonic() - last > self.recovery_s:
                self._state[host] = "closed"
                self._failures[host] = 0
                return False
            return True

    async def record_success(self, host: str) -> None:
        async with self._lock:
            self._failures[host] = 0
            self._state[host] = "closed"

    async def record_failure(self, host: str) -> None:
        async with self._lock:
            self._failures[host] = self._failures.get(host, 0) + 1
            self._last_failure[host] = time.monotonic()
            if self._failures[host] >= self.failure_threshold:
                self._state[host] = "open"

    async def failures(self, host: str) -> int:
        async with self._lock:
            return self._failures.get(host, 0)


@dataclass
class HostRateLimiter:
    """Enforces per-host spacing and per-host burst."""

    min_interval_s: float = 1.0
    burst: int = 3
    _buckets: dict[str, TokenBucket] = field(default_factory=dict, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def wait_slot(self, host: str, *, min_interval: float | None = None) -> None:
        interval = min_interval if min_interval is not None else self.min_interval_s
        async with self._lock:
            bucket = self._buckets.get(host)
            if bucket is None:
                bucket = TokenBucket(rate=1.0 / max(interval, 0.001), burst=self.burst)
                self._buckets[host] = bucket
        await bucket.acquire(1.0)


@dataclass
class AdaptiveLimiter:
    """Adjusts effective concurrency based on recent per-host outcomes."""

    min_concurrency: int = 1
    max_concurrency: int = 4
    window_size: int = 20
    success_threshold: float = 0.75
    blocked_threshold: float = 0.25
    _windows: dict[str, list[Outcome]] = field(default_factory=dict, init=False)
    _limits: dict[str, int] = field(default_factory=dict, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def adjust(self, host: str, outcome: Outcome) -> None:
        async with self._lock:
            window = self._windows.setdefault(host, [])
            window.append(outcome)
            if len(window) > self.window_size:
                window.pop(0)

    async def limit(self, host: str, default: int) -> int:
        """Return the effective per-host concurrency limit."""
        return await self.effective_concurrency(host, default)

    async def effective_concurrency(self, host: str, default: int) -> int:
        async with self._lock:
            window = self._windows.get(host, [])
            if not window:
                return self._limits.get(host, default)
            total = len(window)
            successes = sum(1 for o in window if o == "success")
            blocked = sum(1 for o in window if o == "blocked")
            success_rate = successes / total
            blocked_rate = blocked / total
            current = self._limits.get(host, default)
            if success_rate < self.success_threshold or blocked_rate > self.blocked_threshold:
                new_limit = max(self.min_concurrency, current - 1)
            elif success_rate > 0.9 and blocked_rate < 0.05:
                new_limit = min(self.max_concurrency, current + 1)
            else:
                new_limit = current
            self._limits[host] = new_limit
            return new_limit
