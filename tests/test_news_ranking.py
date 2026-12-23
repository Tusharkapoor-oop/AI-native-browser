"""``topic=news`` must actually rank news, not just filter dates.

The news prior is a reranking signal, not a filter: a news host may only be
*preferred* when the caller asked for news, and must never displace relevance or
authority in general mode. These tests pin both halves of that contract on the
deterministic reranker the router now uses for final ordering.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from weblens.search.base import Hit
from weblens.search.options import NEWS_HOST_MARKERS, SearchOptions, host_matches
from weblens.search.rerank import Reranker, RerankWeights

TODAY = date.today()


def _hit(url: str, *, title: str = "chip export controls", snippet: str = "chip export body") -> Hit:
    return Hit(title=title, url=url, snippet=snippet, date=None, provider="fake", rank=0)


def _evergreen() -> Hit:
    return _hit("https://docs.python.org/3/library/asyncio.html")


def _fresh_news() -> Hit:
    return Hit(
        title="chip export controls tightened",
        url="https://www.reuters.com/tech/chip-export",
        snippet="chip export body",
        date=TODAY.isoformat(),
        provider="fake",
        rank=0,
    )


def test_news_host_matching_is_dot_boundary_aware():
    assert host_matches("www.reuters.com", NEWS_HOST_MARKERS)
    assert host_matches("edition.bbc.co.uk", NEWS_HOST_MARKERS)
    assert not host_matches("notreuters.com", NEWS_HOST_MARKERS)
    assert not host_matches("", NEWS_HOST_MARKERS)


def test_general_topic_keeps_authority_order():
    reranker = Reranker(options=SearchOptions.build(topic="general"))

    ordered = reranker.rank([_fresh_news(), _evergreen()], "chip export")

    assert ordered[0].url.startswith("https://docs.python.org"), [h.url for h in ordered]


def test_news_topic_prefers_a_fresh_newsroom_over_an_evergreen_reference():
    reranker = Reranker(options=SearchOptions.build(topic="news"))

    ordered = reranker.rank([_evergreen(), _fresh_news()], "chip export")

    assert ordered[0].url.startswith("https://www.reuters.com"), [h.url for h in ordered]


def test_news_prior_does_not_change_scores_outside_news_mode():
    weights = RerankWeights()
    hit = _fresh_news()
    general = Reranker(weights=weights, options=SearchOptions.build(topic="general"))

    plain = Reranker(weights=RerankWeights(news_host=0.0), options=SearchOptions.build(topic="general"))

    assert general.score(hit, "chip export") == plain.score(hit, "chip export")


def test_news_host_bonus_is_the_configured_weight():
    news = Reranker(options=SearchOptions.build(topic="news"))
    plain = Reranker(options=SearchOptions.build(topic="news"), weights=RerankWeights(news_host=0.0))
    hit = _fresh_news()

    assert news.score(hit, "chip export") - plain.score(hit, "chip export") == pytest.approx(0.10)


def test_news_topic_still_prefers_newer_over_older_wire_copy():
    old_news = Hit(
        title="chip export controls tightened",
        url="https://www.reuters.com/tech/old-story",
        snippet="chip export body",
        date=(TODAY - timedelta(days=400)).isoformat(),
        provider="fake",
        rank=0,
    )
    new_news = Hit(
        title="chip export controls tightened",
        url="https://www.reuters.com/tech/new-story",
        snippet="chip export body",
        date=(TODAY - timedelta(days=1)).isoformat(),
        provider="fake",
        rank=0,
    )
    reranker = Reranker(options=SearchOptions.build(topic="news"))

    ordered = reranker.rank([old_news, new_news], "chip export")

    assert ordered[0].url.endswith("/new-story"), [h.url for h in ordered]


def test_topic_defaults_to_general():
    hits = [_fresh_news(), _evergreen()]

    default = Reranker().rank(hits, "chip export")
    explicit = Reranker(options=SearchOptions.build(topic="general")).rank(hits, "chip export")

    assert [h.url for h in default] == [h.url for h in explicit]
