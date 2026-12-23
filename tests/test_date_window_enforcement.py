"""End-to-end tests that the date window is *enforced*, not merely parsed.

The bug these exist for: ``accept()`` filtered provider hits, but three later
stages built the final list from ``ranked`` or appended curated/supplement hits,
so an out-of-window or undated document could still appear. A live check found a
two-day window in 2020 returning five results.
"""

from __future__ import annotations

from datetime import date

import pytest

from weblens.config import Settings
from weblens.search.base import Hit
from weblens.search.options import SearchOptions
from weblens.search.router import SearchRouter

TODAY = date(2026, 11, 11)


def _hit(title: str, url: str, *, when: str | None = None, provider: str = "fake") -> Hit:
    # The snippet must contain the query token, otherwise the router's relevance
    # filter drops the hit before the date window is ever consulted.
    return Hit(
        title=title,
        url=url,
        snippet=f"kubernetes ingress {title}",
        date=when,
        provider=provider,
        rank=0,
    )


class FakeProvider:
    def __init__(self, name: str, hits: list[Hit]):
        self.name = name
        self.hits = hits
        self.calls = 0

    async def search(self, query: str, **kwargs):
        self.calls += 1
        return list(self.hits)


def _router(tmp_path, providers, **opts) -> SearchRouter:
    settings = Settings(
        cache_dir=tmp_path / "cache",
        cache_enabled=False,
        search_providers="ddg",
        supplement_providers="",
        auto_include_tavily=False,
        tavily_api_key=None,
        **opts,
    )
    router = SearchRouter(settings, fetcher=None)  # type: ignore[arg-type]
    router._providers = providers  # type: ignore[assignment]
    return router


@pytest.mark.asyncio
async def test_window_drops_out_of_range_and_undated_hits(tmp_path):
    """A hit outside the window, or with no date, must not reach the caller."""
    inside = _hit("recent", "https://a.example.com/recent", when="2026-11-10")
    old = _hit("old", "https://b.example.com/old", when="2020-01-01")
    undated = _hit("undated", "https://c.example.com/undated", when=None)
    router = _router(tmp_path, [FakeProvider("fake", [inside, old, undated])])

    options = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    outcome = await router.search("kubernetes ingress", k=5, options=options)

    urls = {h.url for h in outcome.hits}
    assert "https://a.example.com/recent" in urls
    assert "https://b.example.com/old" not in urls, "out-of-window hit leaked through"
    assert "https://c.example.com/undated" not in urls, "undated hit leaked into a recency window"
    # The filter may report at the accept() stage (date_filtered) or at the final
    # authoritative guard (date_window_enforced) depending on which path saw the
    # document first; either way, dropping must be visible, never silent.
    assert any(
        w.startswith(("date_filtered:", "date_window_enforced:")) for w in outcome.warnings
    ), outcome.warnings


@pytest.mark.asyncio
async def test_no_window_keeps_undated_hits(tmp_path):
    """Without a window the filter must be a no-op — undated is normal."""
    undated = _hit("undated", "https://c.example.com/undated", when=None)
    router = _router(tmp_path, [FakeProvider("fake", [undated])])

    outcome = await router.search("kubernetes ingress", k=5, options=SearchOptions.build(today=TODAY))

    assert any(h.url == "https://c.example.com/undated" for h in outcome.hits)
    assert not any(w.startswith("date_window_enforced:") for w in outcome.warnings)


@pytest.mark.asyncio
async def test_fully_out_of_range_pool_yields_no_results_not_a_stale_page(tmp_path):
    """When everything is out of range the answer is empty, and it says why."""
    old = [_hit(f"old{i}", f"https://site{i}.example.com/x", when="2020-01-0{1 + i % 8}") for i in range(6)]
    router = _router(tmp_path, [FakeProvider("fake", old)])

    options = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    outcome = await router.search("kubernetes ingress", k=5, options=options)

    assert outcome.hits == [], "an all-stale pool must not be returned as if it were in-window"
    assert any("no_results" in w for w in outcome.warnings)


@pytest.mark.asyncio
async def test_window_is_part_of_the_cache_key(tmp_path):
    """Two different windows must not share a cache entry.

    Without the window in the key, a query text that is identical except for its
    dates hits the same cache row and serves the first window's results.
    """
    from weblens.cache import Cache

    settings = Settings(cache_dir=tmp_path / "cache", cache_enabled=True, search_providers="ddg")
    cache = Cache(settings)
    hits = [_hit("recent", "https://a.example.com/recent", when="2026-11-10")]
    router = SearchRouter(settings, fetcher=None)  # type: ignore[arg-type]
    router._providers = [FakeProvider("fake", hits)]  # type: ignore[assignment]
    router.cache = cache

    win_a = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    win_b = SearchOptions.build(start_date="2020-01-01", end_date="2020-01-02", today=TODAY)

    first = await router.search("kubernetes ingress", k=5, options=win_a)
    assert first.hits, "the in-window search should return the recent hit"

    second = await router.search("kubernetes ingress", k=5, options=win_b)
    assert second.hits == [], (
        "the 2020 window served results from the 2026 window: the date window is "
        "missing from the cache key"
    )
    assert any(w == "search_cache_hit" for w in second.warnings) or not second.hits


@pytest.mark.asyncio
async def test_time_range_derives_a_concrete_window(tmp_path):
    """A relative range must filter as precisely as explicit dates."""
    boundary_recent = _hit("in", "https://a.example.com/in", when="2026-11-10")
    boundary_old = _hit("out", "https://b.example.com/out", when="2026-10-01")
    router = _router(tmp_path, [FakeProvider("fake", [boundary_recent, boundary_old])])

    options = SearchOptions.build(time_range="week", today=TODAY)
    outcome = await router.search("kubernetes ingress", k=5, options=options)

    urls = {h.url for h in outcome.hits}
    assert "https://a.example.com/in" in urls
    assert "https://b.example.com/out" not in urls

@pytest.mark.asyncio
async def test_final_guard_catches_hits_injected_after_accept(tmp_path, monkeypatch):
    """Defence in depth: even if a post-accept stage reintroduces stale hits, they are removed.

    ``accept`` filters provider output, but curated primary-source hints and the
    diversity padding both build from ``ranked``/append directly, after that
    check. A live probe found a two-day window in 2020 returning five results,
    which is why the finished list is filtered once more immediately before it is
    handed to the caller. This test forces that situation rather than hoping the
    upstream stages misbehave.
    """
    from weblens.search.rerank import Reranker

    inside = _hit("recent", "https://a.example.com/recent", when="2026-11-10")
    router = _router(tmp_path, [FakeProvider("fake", [inside])])

    stale = _hit("stale", "https://z.example.com/stale", when="2020-01-01")
    undated = _hit("undated", "https://y.example.com/undated", when=None)

    # Simulate a later stage appending out-of-window documents to the finalized
    # list, exactly like a curated hint or a padding top-up would.
    #
    # Patch the method the router ACTUALLY calls. The router used to call a
    # module-level ``rank()``; it now builds a ``Reranker`` and calls
    # ``reranker.rank(...)``, so patching the old function silently stopped
    # intercepting anything and this test became a no-op that could never fail.
    original = Reranker.rank

    def rank_with_stale(self, hits, query, **kwargs):
        return [*original(self, hits, query, **kwargs), stale, undated]

    monkeypatch.setattr(Reranker, "rank", rank_with_stale)

    options = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    outcome = await router.search("kubernetes ingress", k=5, options=options)

    urls = {h.url for h in outcome.hits}
    assert "https://a.example.com/recent" in urls
    assert "https://z.example.com/stale" not in urls, "final guard did not remove an out-of-window hit"
    assert "https://y.example.com/undated" not in urls, "final guard did not remove an undated hit"
    assert any(w.startswith("date_window_enforced:") for w in outcome.warnings), outcome.warnings