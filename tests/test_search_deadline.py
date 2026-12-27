"""The global search deadline must bound the *whole* request, not one pass.

The regression these tests pin: ``fuse_soft_timeout_s`` looked like a hard cap
but was only a soft one, and a thin pool fell through to an unbounded
``await asyncio.wait(pending)``. The query-expansion pass then received a
*fresh* soft timeout, so a slow provider could add its latency twice. A single
wall-clock budget (``search_deadline_s``) now covers both passes.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from weblens.config import Settings
from weblens.errors import ErrCode, ProviderError, WebLensError
from weblens.search.base import Hit
from weblens.search.router import SearchOutcome, SearchRouter


def _hit(url: str, term: str, provider: str = "fake") -> Hit:
    # The router's relevance filter needs the query terms in title or snippet,
    # and the dedupe keeps only one hit per identical (title, snippet) pair.
    return Hit(
        title=f"{term} {url}",
        url=url,
        snippet=f"{term} body",
        date=None,
        provider=provider,
        rank=0,
    )


class DelayedProvider:
    """Provider whose latency per call is scripted, so the budget is observable."""

    def __init__(self, name: str, hits: list[Hit], *, delay: float | list[float] = 0.0):
        self.name = name
        self.hits = hits
        self.delays = [delay] if isinstance(delay, (int, float)) else list(delay)
        self.calls: list[str] = []

    async def search(self, query: str, **kwargs):
        self.calls.append(query)
        index = min(len(self.calls) - 1, len(self.delays) - 1)
        delay = self.delays[index]
        if delay > 0:
            await asyncio.sleep(delay)
        return list(self.hits)


def _router(tmp_path, providers, **overrides) -> SearchRouter:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        search_providers="ddg",
        supplement_providers="",
        auto_include_tavily=False,
        tavily_api_key=None,
        **overrides,
    )
    router = SearchRouter(settings, fetcher=None)  # type: ignore[arg-type]
    router._providers = list(providers)  # type: ignore[assignment]
    return router


class _EarlyTimerAsyncio:
    """Delegate to asyncio but fire ``wait_for`` timers slightly early.

    Windows/Python 3.11 can wake the loop a fraction of a millisecond before
    the wall clock reaches the deadline. This shim makes that race
    deterministic so tests can pin the contract.
    """

    def __init__(self, real, early: float):
        self._real = real
        self._early = early

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def wait_for(self, awaitable, timeout):
        if timeout is not None and timeout > self._early * 2:
            timeout = timeout - self._early
        return await self._real.wait_for(awaitable, timeout)


@pytest.mark.asyncio
async def test_expansion_is_skipped_once_the_primary_pass_spends_the_budget(tmp_path):
    slow_a = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")], delay=0.5)
    slow_b = DelayedProvider("bing", [_hit("https://b.example/x", "kubernetes ingress controller")], delay=0.5)
    router = _router(
        tmp_path,
        [slow_a, slow_b],
        search_deadline_s=0.12,
        fuse_soft_timeout_s=5.0,
        fuse_grace_s=0.0,
    )

    started = time.perf_counter()
    with pytest.raises(ProviderError) as err:
        await router.search("kubernetes ingress controller", k=5)
    elapsed = time.perf_counter() - started

    assert err.value.code == ErrCode.PROVIDER

    assert elapsed < 1.0, elapsed
    # One call each: the primary pass was cut and the recall pass never ran.
    assert len(slow_a.calls) == 1, slow_a.calls
    assert len(slow_b.calls) == 1, slow_b.calls
    assert "timeout" in str(err.value)


@pytest.mark.asyncio
async def test_expansion_inherits_only_the_remaining_budget(tmp_path):
    # First call answers instantly with one hit (thin pool -> recall pass runs).
    # Second call is very slow, so it must be cut by the *remaining* budget.
    provider = DelayedProvider(
        "ddg",
        [_hit("https://a.example/x", "kubernetes ingress controller")],
        delay=[0.0, 5.0],
    )
    router = _router(tmp_path, [provider], search_deadline_s=0.45, fuse_soft_timeout_s=5.0)

    started = time.perf_counter()
    outcome = await router.search("kubernetes ingress controller", k=5)
    elapsed = time.perf_counter() - started

    assert len(provider.calls) == 2, provider.calls
    # 0.45 s budget, not 0.45 + 5 s: the recall pass inherits what is left.
    assert 0.3 <= elapsed < 1.2, elapsed
    # The recall pass records its own failure in a throwaway outcome on purpose;
    # what matters here is that it was cut by the shared budget, not by nothing.
    assert not any(w.startswith("deadline_cut:") for w in outcome.warnings)


@pytest.mark.asyncio
async def test_zero_deadline_restores_per_pass_soft_timeout_behaviour(tmp_path):
    # Budget disabled: the soft timeout is a *soft* target, so a slow provider
    # that eventually answers is still folded into the result set.
    fast = DelayedProvider(
        "ddg",
        [
            _hit("https://a.example/x", "kubernetes ingress controller"),
            _hit("https://c.example/x", "kubernetes ingress controller"),
        ],
        delay=0.0,
    )
    slow = DelayedProvider("bing", [_hit("https://b.example/x", "kubernetes ingress controller")], delay=0.2)
    router = _router(
        tmp_path,
        [fast, slow],
        search_deadline_s=0.0,
        fuse_soft_timeout_s=0.05,
        fuse_grace_s=0.0,
    )

    outcome = await router.search("kubernetes ingress controller", k=5)

    urls = {h.url for h in outcome.hits}
    assert "https://b.example/x" in urls, urls
    assert not any(w.startswith("deadline_cut:") for w in outcome.warnings), outcome.warnings


@pytest.mark.asyncio
async def test_fuse_clamps_provider_timeout_to_pass_cap(tmp_path):
    started_calls = 0
    cancelled = asyncio.Event()

    class HungProvider:
        name = "ddg"
        timeout_s = 30.0

        async def search(self, query, **kwargs):
            nonlocal started_calls
            started_calls += 1
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

    router = _router(tmp_path, [], fuse_soft_timeout_s=0.05)
    outcome = SearchOutcome(query="q", used_query="q", hits=[])
    started_at = time.perf_counter()
    merged = await router._fuse(
        "q",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[HungProvider()],
        soft_timeout=0.05,
    )
    elapsed = time.perf_counter() - started_at

    assert merged == []
    assert started_calls == 1
    assert cancelled.is_set()
    assert elapsed < 0.4
    assert outcome.failures == {"ddg": "timeout"}


@pytest.mark.asyncio
async def test_fuse_cancels_all_children_when_caller_is_cancelled(tmp_path):
    started = asyncio.Event()
    cancelled = 0

    class HungProvider:
        def __init__(self, name):
            self.name = name

        async def search(self, query, **kwargs):
            nonlocal cancelled
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled += 1
                raise

    router = _router(tmp_path, [], fuse_soft_timeout_s=5.0)
    outcome = SearchOutcome(query="q", used_query="q", hits=[])
    task = asyncio.create_task(
        router._fuse(
            "q",
            k=5,
            freshness=None,
            domains=None,
            exclude_domains=None,
            outcome=outcome,
            accept=lambda hits: list(hits),
            providers=[HungProvider("ddg"), HungProvider("bing")],
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert cancelled == 2


@pytest.mark.asyncio
async def test_budget_classes_control_deadlines_and_early_pool_policy(tmp_path):
    fast = _router(tmp_path, [])
    balanced = _router(tmp_path, [])
    thorough = _router(tmp_path, [])

    assert fast._resolve_budget("fast", None) == ("fast", 0.9, 1.2)
    assert balanced._resolve_budget("balanced", None) == ("balanced", 1.5, 2.5)
    assert thorough._resolve_budget("thorough", None) == ("thorough", 2.0, 0.0)

    hits = [
        _hit(f"https://source{i}.example/result", "kubernetes ingress controller", provider="ddg") for i in range(3)
    ]
    assert not fast._early_pool_is_enough(hits, k=3, budget_class="fast")
    assert not balanced._early_pool_is_enough(hits, k=3, budget_class="balanced")
    # Keyless early exit remains disabled pending a per-class relevance gate.
    # A deep/diverse Tavily pool may still stop early in the thorough class.
    assert not thorough._early_pool_is_enough(hits, k=3, budget_class="thorough")
    for h in hits:
        h.provider = "tavily"
    assert thorough._early_pool_is_enough(hits, k=3, budget_class="thorough")


@pytest.mark.asyncio
async def test_explicit_deadline_override_tightens_budget_class(tmp_path):
    router = _router(tmp_path, [])
    provider = DelayedProvider(
        "ddg",
        [_hit("https://a.example/x", "kubernetes ingress controller")],
        delay=0.5,
    )
    router._providers = [provider]  # type: ignore[list-item]

    started_at = time.perf_counter()
    with pytest.raises(WebLensError) as err:
        await router.search("kubernetes ingress controller", k=5, budget_class="thorough", deadline_ms=75)
    elapsed = time.perf_counter() - started_at

    assert err.value.code == ErrCode.TIMEOUT
    assert elapsed < 0.4
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_zero_budget_never_starts_a_pass(tmp_path):
    provider = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")])
    router = _router(tmp_path, [provider], search_deadline_s=0.0)

    outcome = SearchOutcome(query="kubernetes", used_query="kubernetes", hits=[])
    accept = lambda hits: list(hits)  # noqa: E731 - test-local adapter

    fused = await router._fuse(
        "kubernetes",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=accept,
        providers=[provider],
        soft_timeout=0.0,
    )
    fallback = await router._fallback(
        "kubernetes",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=accept,
        providers=[provider],
        soft_timeout=0.0,
    )

    assert fused == [] and fallback == []
    assert provider.calls == [], provider.calls


@pytest.mark.asyncio
async def test_single_provider_fallback_is_capped_by_the_deadline(tmp_path):
    provider = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")], delay=0.6)
    router = _router(tmp_path, [provider], search_deadline_s=0.2, fuse_soft_timeout_s=5.0)

    started = time.perf_counter()
    with pytest.raises(ProviderError, match="all attempted search providers failed"):
        await router.search("kubernetes ingress controller", k=5)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.5, elapsed
    assert len(provider.calls) == 1, provider.calls


@pytest.mark.asyncio
async def test_soft_pass_cap_rescues_an_empty_pool_until_the_hard_deadline(tmp_path):
    # A budget class may set a soft pass cap below the request's hard deadline
    # (fast = 0.9s pass inside 1.2s). When that cap cuts an *empty* pool the
    # request still owns its deadline: the in-flight providers must be allowed
    # to answer instead of the request failing with time left on the clock.
    slow = DelayedProvider(
        "ddg",
        [_hit("https://a.example/x", "kubernetes ingress controller")],
        delay=0.14,
    )
    stalled = DelayedProvider(
        "bing",
        [_hit("https://b.example/x", "kubernetes ingress controller")],
        delay=5.0,
    )
    router = _router(tmp_path, [slow, stalled])
    outcome = SearchOutcome(query="kubernetes ingress controller", used_query="kubernetes ingress controller", hits=[])

    started = time.perf_counter()
    merged = await router._fuse(
        "kubernetes ingress controller",
        k=1,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[slow, stalled],
        soft_timeout=0.24,
        pass_timeout=0.06,
        budget_class="fast",
    )
    elapsed = time.perf_counter() - started

    assert [h.url for h in merged] == ["https://a.example/x"]
    assert elapsed >= 0.12, elapsed
    assert elapsed < 0.5, elapsed
    assert outcome.failures == {"bing": "timeout"}
    assert any(w.startswith("deadline_cut:bing") for w in outcome.warnings)
    # A request-local cut is not provider-health evidence.
    assert router._provider_failures == {}


@pytest.mark.asyncio
async def test_soft_pass_cap_is_honoured_after_a_provider_has_answered(tmp_path):
    quick = DelayedProvider(
        "ddg",
        [_hit("https://a.example/x", "kubernetes ingress controller")],
        delay=0.0,
    )
    slow = DelayedProvider(
        "bing",
        [_hit("https://b.example/x", "kubernetes ingress controller")],
        delay=5.0,
    )
    router = _router(tmp_path, [quick, slow])
    outcome = SearchOutcome(query="kubernetes ingress controller", used_query="kubernetes ingress controller", hits=[])

    started = time.perf_counter()
    merged = await router._fuse(
        "kubernetes ingress controller",
        k=1,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[quick, slow],
        soft_timeout=1.0,
        pass_timeout=0.08,
        budget_class="fast",
    )
    elapsed = time.perf_counter() - started

    assert [h.url for h in merged] == ["https://a.example/x"]
    # The soft cap, not the 1.0s hard deadline, bounds the tail once a usable
    # hit is already in hand.
    assert elapsed < 0.3, elapsed
    assert outcome.failures == {"bing": "timeout"}
    assert any(w.startswith("deadline_cut:bing") for w in outcome.warnings)


@pytest.mark.asyncio
async def test_fast_budget_search_recovers_hits_that_answer_after_the_soft_cap(tmp_path, monkeypatch):
    from weblens.search import router as router_module

    monkeypatch.setitem(router_module.SEARCH_BUDGETS, "fast", (0.08, 0.24))
    slow = DelayedProvider(
        "ddg",
        [_hit("https://a.example/x", "kubernetes ingress controller")],
        delay=0.14,
    )
    stalled = DelayedProvider(
        "bing",
        [_hit("https://b.example/x", "kubernetes ingress controller")],
        delay=5.0,
    )
    router = _router(tmp_path, [slow, stalled])

    started = time.perf_counter()
    outcome = await router.search("kubernetes ingress controller", k=1, budget_class="fast")
    elapsed = time.perf_counter() - started

    assert [h.url for h in outcome.hits] == ["https://a.example/x"]
    assert elapsed >= 0.13, elapsed
    assert elapsed < 0.6, elapsed


@pytest.mark.asyncio
async def test_fuse_merges_providers_in_configuration_order_regardless_of_completion_order(tmp_path):
    # The second provider finishes first, but the fused list must follow the
    # configured provider order so duplicate-keeping and score ties are stable
    # across processes (iterating the completed set made this vary per run).
    slow_first = DelayedProvider(
        "ddg",
        [_hit("https://slow.example/x", "kubernetes ingress controller", provider="ddg")],
        delay=0.03,
    )
    fast_second = DelayedProvider(
        "bing",
        [_hit("https://fast.example/x", "kubernetes ingress controller", provider="bing")],
        delay=0.0,
    )
    router = _router(tmp_path, [slow_first, fast_second], fuse_soft_timeout_s=2.0)
    outcome = SearchOutcome(query="q", used_query="q", hits=[])

    merged = await router._fuse(
        "kubernetes ingress controller",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[slow_first, fast_second],
        soft_timeout=2.0,
    )

    assert [h.url for h in merged] == ["https://slow.example/x", "https://fast.example/x"]
    assert outcome.providers == ["ddg", "bing"]


@pytest.mark.asyncio
async def test_explicit_deadline_stays_timeout_when_the_loop_timer_fires_early(tmp_path, monkeypatch):
    # A deadline cut by the request's own budget must report TIMEOUT even when
    # the loop timer wakes a little before the wall clock reaches the deadline
    # (observed on Windows/Python 3.11). The single-provider fallback path used
    # to fall through to provider_error and also marked the provider unhealthy.
    from weblens.search import router as router_module

    monkeypatch.setattr(router_module, "asyncio", _EarlyTimerAsyncio(asyncio, 0.01))
    provider = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")], delay=0.5)
    router = _router(tmp_path, [])
    router._providers = [provider]  # type: ignore[list-item]

    started_at = time.perf_counter()
    with pytest.raises(WebLensError) as err:
        await router.search("kubernetes ingress controller", k=5, budget_class="thorough", deadline_ms=75)
    elapsed = time.perf_counter() - started_at

    assert err.value.code == ErrCode.TIMEOUT
    assert elapsed < 0.4, elapsed
    assert len(provider.calls) == 1, provider.calls
    assert router._provider_failures == {}


@pytest.mark.asyncio
async def test_fallback_budget_cut_is_recorded_as_deadline_cut_not_a_provider_failure(tmp_path):
    provider = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")], delay=0.5)
    router = _router(tmp_path, [provider])
    outcome = SearchOutcome(query="kubernetes ingress controller", used_query="kubernetes ingress controller", hits=[])

    merged = await router._fallback(
        "kubernetes ingress controller",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[provider],
        soft_timeout=0.05,
    )

    assert merged == []
    assert outcome.failures == {"ddg": "timeout"}
    assert any(w.startswith("deadline_cut:ddg") for w in outcome.warnings)
    assert router._provider_failures == {}
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_fallback_deadline_cut_does_not_start_the_next_provider(tmp_path, monkeypatch):
    from weblens.search import router as router_module

    monkeypatch.setattr(router_module, "asyncio", _EarlyTimerAsyncio(asyncio, 0.01))
    slow = DelayedProvider("ddg", [_hit("https://a.example/x", "kubernetes ingress controller")], delay=0.5)
    spare = DelayedProvider("bing", [_hit("https://b.example/x", "kubernetes ingress controller")], delay=0.0)
    router = _router(tmp_path, [slow, spare])
    outcome = SearchOutcome(query="kubernetes ingress controller", used_query="kubernetes ingress controller", hits=[])

    merged = await router._fallback(
        "kubernetes ingress controller",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[slow, spare],
        soft_timeout=0.05,
    )

    assert merged == []
    assert outcome.failures == {"ddg": "timeout"}
    assert any(w.startswith("deadline_cut:ddg") for w in outcome.warnings)
    assert spare.calls == [], spare.calls
    assert router._provider_failures == {}


@pytest.mark.asyncio
async def test_fallback_provider_raised_timeout_under_budget_cap_is_a_real_failure(tmp_path):
    # The request budget clamps the provider-local wait, but a provider that
    # raises TimeoutError on its own is unhealthy; only cancellation of the
    # inner task proves the deadline cut it.
    class InstantTimeoutProvider(DelayedProvider):
        async def search(self, query: str, **kwargs):
            self.calls.append(query)
            raise TimeoutError("provider-local timeout")

    provider = InstantTimeoutProvider("ddg", [])
    router = _router(tmp_path, [provider])
    outcome = SearchOutcome(query="kubernetes ingress controller", used_query="kubernetes ingress controller", hits=[])

    merged = await router._fallback(
        "kubernetes ingress controller",
        k=5,
        freshness=None,
        domains=None,
        exclude_domains=None,
        outcome=outcome,
        accept=lambda hits: list(hits),
        providers=[provider],
        soft_timeout=1.0,
    )

    assert merged == []
    assert outcome.failures == {"ddg": "timeout"}
    assert not any(w.startswith("deadline_cut:") for w in outcome.warnings)
    assert router._provider_failures.get("ddg") == 1
