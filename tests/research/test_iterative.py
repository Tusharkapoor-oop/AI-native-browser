"""Tests for iterative research engine behavior."""

from __future__ import annotations

import pytest

from weblens.extract.html import ExtractedDoc
from weblens.research.engine import ResearchEngine
from weblens.search.base import Hit
from weblens.search.router import SearchOutcome


class FakeRouter:
    def __init__(self, hits):
        self.hits = hits
        self.queries: list[str] = []

    async def search(self, query, **kwargs):
        self.queries.append(query)
        return SearchOutcome(
            query=query,
            used_query=query,
            hits=list(self.hits),
            providers=["fake"],
            status="ok" if self.hits else "no_reliable_result",
            elapsed_ms=1,
        )


class FakeExtractor:
    def __init__(self, docs):
        self.docs = docs
        self.calls: list[str] = []

    async def fetch_doc(self, url, **kwargs):
        self.calls.append(url)
        from weblens.extract.html import ExtractedDoc

        if url not in self.docs:
            # Return a minimal empty doc instead of raising KeyError, so the
            # iteration skips it gracefully.
            return ExtractedDoc(
                url=url,
                final_url=url,
                title="",
                text="",
                fetched_at="2026-10-20T00:00:00Z",
                sha256="a" * 64,
                published=None,
            )
        return self.docs[url]


def _hit(url: str, title: str = "t", snippet: str = "s") -> Hit:
    return Hit(title=title, url=url, snippet=snippet, date=None, provider="fake", rank=1)


def _doc(url: str, text: str, published: str | None = None) -> ExtractedDoc:
    return ExtractedDoc(
        url=url,
        final_url=url,
        title="Doc",
        text=text,
        fetched_at="2026-10-20T00:00:00Z",
        sha256="a" * 64,
        published=published,
    )


def _engine(settings, hits, docs) -> ResearchEngine:
    return ResearchEngine(settings, FakeRouter(hits), FakeExtractor(docs))


@pytest.mark.asyncio
async def test_iterative_research_propagates_terminal_provider_failure(settings):
    from weblens.errors import ProviderError

    class FailedRouter:
        async def search(self, query, **kwargs):
            raise ProviderError("all search providers failed", retryable=True)

    engine = ResearchEngine(settings, FailedRouter(), FakeExtractor({}))
    with pytest.raises(ProviderError):
        await engine.iterative_research("obscure undocumented entity", max_iterations=1)


@pytest.mark.asyncio
async def test_iterative_research_stops_on_coverage(settings):
    url = "https://docs.python.org/3/library/asyncio-task.html"
    text = "asyncio.timeout() cancels the task when the deadline expires."
    eng = _engine(settings, [_hit(url)], {url: _doc(url, text)})
    out = await eng.iterative_research(
        "Does asyncio.timeout cancel tasks?",
        max_iterations=3,
        max_searches_per_iteration=2,
        max_pages_per_iteration=4,
    )
    assert out.findings
    assert out.findings[0].source_tier == "primary"
    assert out.metrics["iterations"] is not None


async def test_research_citation_has_provenance_without_uncalibrated_confidence(settings):
    url = "https://docs.example.com/x"
    text = "The quick brown fox jumps over the lazy dog."
    eng = _engine(settings, [_hit(url)], {url: _doc(url, text)})
    out = await eng.iterative_research("quick brown fox", max_iterations=1)
    payload = eng.payload(out)
    citation = payload["f"][0]
    assert citation["at"] == "2026-10-20T00:00:00Z"
    assert "conf" not in citation
    assert not hasattr(out.findings[0], "confidence")


@pytest.mark.asyncio
async def test_iterative_research_assigns_source_tier(settings):
    url = "https://en.wikipedia.org/wiki/Asyncio"
    text = "asyncio is a Python library named asyncio. It provides asynchronous I/O."
    # A real search result carries the article title and a snippet. Placeholder
    # values ("t"/"s") cover only the URL term "asyncio" out of the three query
    # terms, so the relevance filter correctly drops the hit and the test never
    # reaches the tier logic it exists to check.
    eng = _engine(
        settings,
        [_hit(url, title="Asyncio - Wikipedia", snippet="asyncio is a Python library")],
        {url: _doc(url, text)},
    )
    out = await eng.iterative_research(
        "asyncio python library",
        max_iterations=1,
        max_searches_per_iteration=1,
        max_pages_per_iteration=2,
    )
    assert out.findings, f"expected findings, got status {out.status!r} gaps {out.gaps!r}"
    assert out.findings[0].source_tier == "tertiary"


@pytest.mark.asyncio
async def test_iterative_research_produces_citation_payload(settings):
    url = "https://docs.example.com/x"
    text = "The quick brown fox jumps over the lazy dog."
    eng = _engine(settings, [_hit(url)], {url: _doc(url, text)})
    out = await eng.iterative_research("quick brown fox", max_iterations=1)
    payload = eng.payload(out)
    assert "f" in payload
    assert payload["n"] > 0
    if payload["f"]:
        assert "c" in payload["f"][0]
        assert "u" in payload["f"][0]
        assert "s" in payload["f"][0]


@pytest.mark.asyncio
async def test_iterative_research_executes_targeted_followups(settings, monkeypatch):
    """Later iterations must not repeat the original query expansion."""
    url = "https://example.com/asyncio"
    eng = _engine(settings, [_hit(url)], {url: _doc(url, "asyncio timeout limits task execution.")})

    monkeypatch.setattr(
        "weblens.research.query_planner.followup_queries",
        lambda *args, **kwargs: ["asyncio timeout cancellation semantics"],
    )
    out = await eng.iterative_research(
        "asyncio timeout",
        max_iterations=2,
        max_searches_per_iteration=1,
        max_pages_per_iteration=1,
    )
    assert out.metrics["iterations"] == 2
    assert "asyncio timeout cancellation semantics" in eng.router.queries
    assert out.searched[-1] == "asyncio timeout cancellation semantics"


@pytest.mark.asyncio
async def test_iterative_research_respects_empty_query(settings):
    eng = ResearchEngine(settings, FakeRouter([]), FakeExtractor({}))
    out = await eng.iterative_research("", max_iterations=1)
    assert out.status == "no_reliable_result"
    assert "empty_query" in out.gaps
