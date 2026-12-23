"""Rotating, health-checked proxy chain for managed egress."""

from __future__ import annotations

import asyncio
import ipaddress
import time
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlparse

import httpx

from ..config import Settings
from ..errors import FetchError

RotateStrategy = Literal["round_robin", "random", "per_host"]


@dataclass
class ProxyDescriptor:
    url: str
    weight: float = 1.0
    healthy: bool = True
    last_failure: float = 0.0
    failure_count: int = 0
    username: str | None = None
    password: str | None = None

    def as_httpx(self) -> httpx.Proxy:
        url = httpx.URL(self.url)
        if self.username and self.password:
            return httpx.Proxy(
                str(url.copy_with(username=self.username or "", password=self.password or "")),
            )
        return httpx.Proxy(self.url)

    def __hash__(self) -> int:
        return hash(self.url)


@dataclass
class ProxyChain:
    descriptors: list[ProxyDescriptor] = field(default_factory=list)
    strategy: RotateStrategy = "per_host"
    required: bool = False
    health_url: str = "https://www.google.com/generate_204"
    allow_private_networks: bool = False
    _round_robin: int = field(default=0, init=False)
    _per_host: dict[str, ProxyDescriptor | None] = field(default_factory=dict, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> ProxyChain:
        descriptors: list[ProxyDescriptor] = []
        allow_private = settings.allow_private_networks
        if getattr(settings, "proxy_list", ""):
            for raw in settings.proxy_list.split(","):
                raw = raw.strip()
                if not raw:
                    continue
                parsed = urlparse(raw)
                host = parsed.hostname
                if not host:
                    continue
                try:
                    addr = ipaddress.ip_address(host)
                    if addr.is_private and not allow_private:
                        continue
                except ValueError:
                    pass
                desc = ProxyDescriptor(
                    url=raw,
                    username=parsed.username,
                    password=parsed.password,
                )
                descriptors.append(desc)
        return cls(
            descriptors=descriptors,
            strategy=getattr(settings, "proxy_rotate_strategy", "per_host"),
            required=getattr(settings, "proxy_required", False),
            health_url=getattr(settings, "proxy_health_url", "https://www.google.com/generate_204"),
            allow_private_networks=allow_private,
        )

    def is_configured(self) -> bool:
        return bool(self.descriptors)

    async def pick(self, host: str | None = None) -> ProxyDescriptor | None:
        async with self._lock:
            healthy = [p for p in self.descriptors if p.healthy]
            if not healthy:
                if self.required:
                    raise FetchError("no healthy proxy available", retryable=True)
                return None
            if self.strategy == "per_host" and host:
                picked = self._per_host.get(host)
                if picked is None or not picked.healthy:
                    picked = self._next(healthy, host)
                    self._per_host[host] = picked
                return picked
            if self.strategy == "round_robin":
                picked = healthy[self._round_robin % len(healthy)]
                self._round_robin += 1
                return picked
            # random
            idx = time.time_ns() % len(healthy)
            return healthy[idx]

    def _next(self, healthy: list[ProxyDescriptor], host: str) -> ProxyDescriptor:
        if len(healthy) == 1:
            return healthy[0]
        idx = hash((host, time.time_ns())) % len(healthy)
        return healthy[idx]

    async def mark_failed(self, proxy: ProxyDescriptor) -> None:
        async with self._lock:
            proxy.healthy = False
            proxy.last_failure = time.time()
            proxy.failure_count += 1

    def mark_healthy(self, proxy: ProxyDescriptor) -> None:
        proxy.healthy = True
        proxy.failure_count = 0

    async def health_check(self, probe_url: str | None = None) -> list[ProxyDescriptor]:
        probe = probe_url or self.health_url
        results: list[ProxyDescriptor] = []
        for proxy in list(self.descriptors):
            try:
                async with httpx.AsyncClient(
                    proxy=httpx.Proxy(proxy.url),
                    timeout=httpx.Timeout(connect=5, read=10),
                    follow_redirects=False,
                ) as client:
                    r = await client.get(probe)
                    if r.status_code in (204, 200):
                        self.mark_healthy(proxy)
                        results.append(proxy)
                    else:
                        await self.mark_failed(proxy)
            except Exception:
                await self.mark_failed(proxy)
        return results

    def build_auth(self, proxy: ProxyDescriptor | None) -> dict[str, object] | None:
        if proxy is None or (proxy.username is None and proxy.password is None):
            return None
        return {"server": proxy.url.replace(f"{proxy.username}:{proxy.password}@", "") if proxy.password else proxy.url}
