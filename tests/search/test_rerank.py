"""Tests for deterministic search reranking."""

from __future__ import annotations

from datetime import date, timedelta

from weblens.search.base import Hit
from weblens.search.options import SearchOptions
from weblens.search.rerank import Reranker, RerankWeights


def _hit(title: str, url: str, snippet: str, *, date: str | None = None, provider: str = "fake", rank: int = 0) -> Hit:
    return Hit(title=title, url=url, snippet=snippet, date=date, provider=provider, rank=rank)


def test_rerank_prefers_official_docs():
    official = _hit("Python asyncio docs", "https://docs.python.org/3/library/asyncio.html", "asyncio reference")
    blog = _hit("Some blog", "https://blog.example.com/asyncio", "asyncio tutorial")
    r = Reranker()
    ranked = r.rank([blog, official], query="python asyncio")
    assert ranked[0].url == official.url


def test_rerank_prefers_recent_results():
    old = _hit("Old", "https://example.com/old", "python asyncio", date="2020-01-01")
    recent = _hit(
        "Recent",
        "https://example.com/recent",
        "python asyncio",
        date=(date.today() - timedelta(days=2)).isoformat(),
    )
    r = Reranker()
    ranked = r.rank([old, recent], query="python asyncio")
    assert ranked[0].url == recent.url


def test_news_mode_boosts_news_hosts():
    news = _hit("Reuters today", "https://www.reuters.com/markets/python", "python news")
    blog = _hit("Random blog", "https://blog.example.com/python", "python opinion")
    options = SearchOptions.build(topic="news")
    r = Reranker(options=options)
    ranked = r.rank([blog, news], query="python news")
    assert ranked[0].url == news.url


def test_query_entity_host_authority_beats_generic_wikipedia():
    google = _hit("Google AI updates", "https://blog.google/technology/ai/updates", "Google Gemini updates")
    wiki = _hit("Google", "https://en.wikipedia.org/wiki/Google", "Google is a company")
    r = Reranker()
    ranked = r.rank([wiki, google], query="What Google Gemini updates were announced?")
    assert ranked[0].url == google.url


def test_official_host_suffix_rejects_lookalikes():
    from weblens.search.relevance import is_official_host

    assert is_official_host("www.irs.gov")
    assert is_official_host("mit.edu")
    assert is_official_host("www.gov.uk")
    assert not is_official_host("foo.gov.attacker.com")
    assert not is_official_host("gov.example.org")
    assert not is_official_host("notedu.com")


def test_query_entity_stems_keep_acronyms_only_for_two_letter_tokens():
    from weblens.search.relevance import host_matches_entities, query_entity_stems

    stems = query_entity_stems("Where did Xi meet EU leaders about OpenAI?")
    assert "eu" in stems
    assert "openai" in stems
    # "Xi" is capitalized but only two letters and not uppercase, so dropped.
    assert "xi" not in stems
    assert host_matches_entities("blog.google", query_entity_stems("Google Gemini updates"))
    assert not host_matches_entities("en.wikipedia.org", query_entity_stems("Google Gemini updates"))


def test_exact_phrase_boost():
    exact = _hit("Exact", "https://example.com/exact", "the quick brown fox jumps")
    generic = _hit("Generic", "https://example.com/generic", "a brown fox was seen")
    r = Reranker(
        weights=RerankWeights(
            exact_phrase=1.0,
            lexical=0.0,
            sparse=0.0,
            authority=0.0,
            recency=0.0,
            news_host=0.0,
        )
    )
    ranked = r.rank([generic, exact], query='"quick brown fox"')
    assert ranked[0].url == exact.url


def test_rank_respects_k():
    hits = [_hit(f"Hit {i}", f"https://example.com/{i}", f"content {i}") for i in range(10)]
    r = Reranker()
    ranked = r.rank(hits, query="content", k=3)
    assert len(ranked) == 3


def test_rank_dedupes_by_url():
    a = _hit("A", "https://example.com/page", "content A")
    b = _hit("B", "https://example.com/page", "content B")
    r = Reranker()
    ranked = r.rank([a, b], query="content", dedupe_url=True)
    assert len(ranked) == 1
