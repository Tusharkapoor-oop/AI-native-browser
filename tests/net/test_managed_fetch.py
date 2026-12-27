from __future__ import annotations

import asyncio
import hashlib
import time

import httpx
import pytest
import respx

from weblens.cache import Cache
from weblens.config import Settings
from weblens.errors import CaptchaError, ErrCode, FetchError
from weblens.net import SafeFetcher
from weblens.net import client as client_module
from weblens.net.captcha import BotBlockDetector
from weblens.net.headers import HeaderRotator
from weblens.net.proxy import ProxyChain, ProxyDescriptor
from weblens.net.ratelimit import BackoffPolicy, CircuitBreaker
from weblens.net.telemetry import TelemetryCollector

URL = "https://example.com/page"


def _settings(tmp_path, **kwargs) -> Settings:
    defaults = {
        "cache_enabled": False,
        "search_providers": "ddg",
        "allow_browser": False,
        "total_timeout_s": 5.0,
        "tls_impersonate": False,
    }
    defaults.update(kwargs)
    return Settings(cache_dir=tmp_path / "cache", **defaults)


def test_header_rotator_per_host_determinism():
    rotator = HeaderRotator()
    profile_a1 = rotator.profile("example.com")
    profile_a2 = rotator.profile("example.com")
    profile_b = rotator.profile("other.example.com")
    profile_a_jitter = rotator.profile("example.com", jitter=1)
    assert profile_a1 == profile_a2
    assert profile_a1 != profile_b
    assert profile_a_jitter != profile_a1

    headers_a = rotator.fetch_headers("example.com")
    headers_b = rotator.fetch_headers("other.example.com")
    assert (
        headers_a["User-Agent"] != headers_b["User-Agent"]
        or headers_a["sec-ch-ua-platform"] != headers_b["sec-ch-ua-platform"]
    )


def test_header_rotator_extra_headers_preserved():
    rotator = HeaderRotator()
    headers = rotator.fetch_headers("example.com", extra={"authorization": "Bearer token", "x-custom": "1"})
    assert headers["Authorization"] == "Bearer token"
    assert headers["X-Custom"] == "1"
    assert "User-Agent" in headers


def test_circuit_breaker_opens_after_threshold():
    cb = CircuitBreaker(failure_threshold=3, recovery_s=60.0)

    async def run():
        for _ in range(2):
            await cb.record_failure("example.com")
        assert await cb.is_open("example.com") is False
        await cb.record_failure("example.com")
        assert await cb.is_open("example.com") is True
        await cb.record_success("example.com")
        assert await cb.is_open("example.com") is False

    asyncio.run(run())


def test_circuit_breaker_recover_after_interval():
    cb = CircuitBreaker(failure_threshold=1, recovery_s=0.01)

    async def run():
        await cb.record_failure("example.com")
        assert await cb.is_open("example.com") is True
        await asyncio.sleep(0.05)
        assert await cb.is_open("example.com") is False

    asyncio.run(run())


def test_backoff_delay_bounds():
    policy = BackoffPolicy(base_s=1.0, cap_s=10.0, max_attempts=5)
    for attempt in range(policy.max_attempts * 2):
        delay = policy.delay(attempt)
        assert 0 <= delay <= policy.cap_s
    assert policy.delay(0) < policy.delay(3)


@pytest.mark.parametrize(
    "status, text, expected_type",
    [
        (403, "<title>Just a moment...</title><span> cloudflare </span>", "cloudflare"),
        (429, "<html><head><title>Checking your browser</title></head></html>", "cloudflare"),
        (403, "Access to this page has been denied Protected by DataDome", "datadome"),
        (429, "please complete the captcha", "generic"),
        (200, "normal page content without bot markers", None),
        (500, "server error", None),
    ],
)
def test_captcha_detection_samples(status, text, expected_type):
    detector = BotBlockDetector(enabled=True)
    response = httpx.Response(status, text=text)
    blocked, block_type = detector.detect(response)
    assert (blocked, block_type) == (expected_type is not None, expected_type)


def test_captcha_detection_disabled_returns_none():
    detector = BotBlockDetector(enabled=False)
    response = httpx.Response(403, text="<title>Just a moment...</title>")
    assert detector.detect(response) == (False, None)


async def _build_fetcher(tmp_path, **kwargs):
    settings = _settings(tmp_path, **kwargs)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    return fetcher, cache


@pytest.mark.asyncio
async def test_fetcher_instantiates_managed_components(tmp_path):
    fetcher, cache = await _build_fetcher(tmp_path)
    try:
        assert fetcher.headers is not None
        assert fetcher.proxy_chain is not None
        assert fetcher.rate_limiter is not None
        assert fetcher.breaker is not None
        assert fetcher.backoff is not None
        assert fetcher.adaptive is not None
        assert isinstance(fetcher.telemetry, TelemetryCollector)
        assert fetcher.captcha is not None
        assert fetcher.solver is not None
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_fetch_uses_rotated_headers(tmp_path):
    settings = _settings(tmp_path)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    seen: list[str] = []
    orig = fetcher._request_once

    async def capture_request(url, headers, limit, method="GET", body=None, *, deadline=None):
        seen.append(headers.get("User-Agent", "") or headers.get("user-agent", ""))
        # Return a synthetic 200 with charset header so content-type is safe.
        return await orig(url, headers, limit, method, body, deadline=deadline)

    fetcher._request_once = capture_request  # type: ignore[method-assign]
    # Disable managed retries for a single-shot 200.
    fetcher.s = fetcher.s.model_copy(update={"request_max_attempts": 1})
    try:
        with respx.mock:
            respx.get("https://example.com/page").mock(side_effect=[httpx.Response(200, text="ok")])
            await fetcher.fetch(URL, use_cache=False)
        assert seen
        assert all(u.startswith("Mozilla/5.0") for u in seen)
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_fetch_applies_circuit_breaker(tmp_path):
    settings = _settings(tmp_path, circuit_breaker_threshold=2, request_max_attempts=1)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    # Pre-seed enough failures to open the breaker.  The rate limiter sleeps by
    # default, so give the slot a tiny interval to keep the test fast.
    fetcher.rate_limiter.min_interval_s = 0.0
    await fetcher.breaker.record_failure("example.com")
    await fetcher.breaker.record_failure("example.com")
    assert await fetcher.breaker.is_open("example.com") is True
    try:
        with pytest.raises(FetchError) as exc_info, respx.mock:
            respx.get("https://example.com/page").respond(200, text="ok")
            await fetcher.fetch(URL, use_cache=False)
        assert exc_info.value.code == ErrCode.HTTP
        assert ("circuit open" in str(exc_info.value).lower()) and exc_info.value.retryable
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_fetch_respects_retry_after(tmp_path):
    settings = _settings(tmp_path, request_max_attempts=2, backoff_base_s=0.05)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    try:
        started = time.monotonic()
        with pytest.raises(FetchError), respx.mock:
            respx.get("https://example.com/page").mock(
                side_effect=[
                    httpx.Response(429, headers={"retry-after": "0.1"}, text="throttled"),
                    httpx.Response(429, headers={"retry-after": "0.1"}, text="throttled"),
                ]
            )
            await fetcher.fetch(URL, use_cache=False)
        elapsed = time.monotonic() - started
        assert elapsed >= 0.1
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_backoff_delay_re_sleeps_when_the_timer_fires_early(tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    requested: list[float] = []
    real_sleep = asyncio.sleep

    async def early_sleep(delay, result=None):
        # Simulate an event-loop timer (Windows especially) that fires before
        # the requested delay has actually elapsed.
        requested.append(float(delay))
        return await real_sleep(min(float(delay), 0.005), result)

    # ``weblens.net.client`` imports the ``asyncio`` module itself, so patching
    # its ``sleep`` touches the module attribute; restore it before cleanup.
    monkeypatch.setattr(client_module.asyncio, "sleep", early_sleep)
    try:
        started = time.monotonic()
        await fetcher._backoff_delay(1, 0.05, None)
        elapsed = time.monotonic() - started
    finally:
        monkeypatch.setattr(client_module.asyncio, "sleep", real_sleep)
        await fetcher.close()
    assert elapsed >= 0.05
    assert len(requested) >= 2


@pytest.mark.asyncio
async def test_fetch_detects_cloudflare_block(tmp_path):
    # Make sure 403 is not treated as a retryable HTTP error by the fallback path.
    settings = _settings(
        tmp_path,
        request_max_attempts=1,
        captcha_detection_enabled=True,
    )
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    # Disable the rate-limiter sleep to keep the test fast.
    fetcher.rate_limiter.min_interval_s = 0.0
    try:
        with pytest.raises((FetchError, CaptchaError)) as exc_info, respx.mock:
            respx.get("https://example.com/page").respond(
                403,
                text="<title>Just a moment...</title>",
            )
            await fetcher.fetch(URL, use_cache=False)
        assert str(exc_info.value.code) == ErrCode.CAPTCHA
        assert exc_info.value.block_type == "cloudflare"
    finally:
        await fetcher.close()


@pytest.mark.asyncio
async def test_proxy_chain_health_check_marks_failed(tmp_path, monkeypatch):
    settings = _settings(tmp_path, proxy_list="http://badproxy.example:8080")
    chain = ProxyChain.from_settings(settings)
    assert chain.is_configured()
    assert chain.descriptors[0].healthy is True

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url):
            raise OSError("no route")

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)
    healthy = await chain.health_check()
    assert healthy == []
    assert chain.descriptors[0].healthy is False


@pytest.mark.asyncio
async def test_proxy_chain_per_host_persistence():
    desc_a = ProxyDescriptor(url="http://proxy-a.example:8080")
    desc_b = ProxyDescriptor(url="http://proxy-b.example:8080")
    chain = ProxyChain(descriptors=[desc_a, desc_b], strategy="per_host")
    p1 = await chain.pick("example.com")
    p2 = await chain.pick("example.com")
    assert p1 is p2
    p3 = await chain.pick("other.com")
    assert p3 is not None


def test_proxy_descriptor_as_httpx():
    desc = ProxyDescriptor(url="http://user:pass@proxy.example:8080", username="user", password="pass")
    proxy = desc.as_httpx()
    assert "proxy.example:8080" in str(proxy.url)
    assert proxy.auth == ("user", "pass")


@pytest.mark.asyncio
async def test_proxy_chain_round_robin():
    desc_a = ProxyDescriptor(url="http://proxy-a.example:8080")
    desc_b = ProxyDescriptor(url="http://proxy-b.example:8080")
    chain = ProxyChain(descriptors=[desc_a, desc_b], strategy="round_robin")
    values = {await chain.pick() for _ in range(4)}
    assert len(values) == 2


@pytest.mark.asyncio
async def test_telemetry_collector_records_recent():
    collector = TelemetryCollector(emit_json=False)
    span = collector.start(url="https://example.com/page", method="GET", host="example.com")
    span.finish(outcome="success", status=200)
    collector.emit(span)
    recent = collector.recent(host="example.com")
    assert len(recent) == 1
    assert recent[0].status == 200
    assert recent[0].host == "example.com"


@pytest.mark.asyncio
async def test_fetch_conserves_stale_cache(tmp_path):
    from weblens.cache import cache_key
    from weblens.urls import normalize_url

    settings = _settings(tmp_path, cache_enabled=True, cache_stale_grace_s=3600)
    cache = Cache(settings)
    fetcher = SafeFetcher(settings, cache)
    current = normalize_url(URL)
    assert current
    key = cache_key(
        "http",
        hashlib.sha256(b"tenant:default").hexdigest(),
        "GET",
        current,
        "",
        "",
    )
    await cache.set(
        key,
        b"old page",
        {
            "kind": "http",
            "final_url": current,
            "status": 200,
            "headers": {"content-type": "text/html"},
            "fetched_at": "2025-01-01T00:00:00Z",
            "truncated": False,
            "redirects": [],
        },
        ttl=-1,
    )
    try:

        async def timeout(*args, **kwargs):
            raise FetchError("timeout", code=ErrCode.TIMEOUT, retryable=True)

        fetcher._managed_request = timeout  # type: ignore[method-assign]
        resp = await fetcher.fetch(URL, stale_ok=True)
        assert resp.stale is True
        assert resp.body == b"old page"
    finally:
        await fetcher.close()
