"""Tests for per-provider native parameter wiring."""

from __future__ import annotations

import pytest

from weblens.search.options import SearchOptions


def _params(topic: str | None, time_range: str | None) -> dict[str, object]:
    return SearchOptions.build(topic=topic, time_range=time_range).provider_params("unknown")


@pytest.mark.parametrize(
    "provider,time_range,expected",
    [
        ("tavily", "day", "day"),
        ("tavily", "week", "week"),
        ("tavily", "month", "month"),
        ("tavily", "year", "year"),
        ("brave", "day", "pd"),
        ("brave", "week", "pw"),
        ("searxng", "month", "month"),
        ("bing", "day", "+filterui:age-lt1440"),
    ],
)
def test_provider_params_map_time_range(provider, time_range, expected):
    options = SearchOptions.build(time_range=time_range)
    params = options.provider_params(provider)
    assert (
        params.get("time_range") == expected
        or params.get("freshness") == expected
        or params.get("age_filter") == expected
    )


def test_tavily_topic_params():
    assert SearchOptions.build(topic="news").provider_params("tavily")["topic"] == "news"
    assert SearchOptions.build(topic="finance").provider_params("tavily")["topic"] == "finance"
    assert SearchOptions.build(topic="general").provider_params("tavily").get("topic") == "general"


def test_news_topic_supported_by_native_providers():
    news = SearchOptions.build(topic="news")
    assert news.supports_topic("tavily")
    assert news.supports_topic("brave")
    assert news.supports_topic("searxng")
    assert news.supports_topic("bing")


def test_general_topic_supported_everywhere():
    general = SearchOptions.build(topic="general")
    assert all(general.supports_topic(p) for p in ["tavily", "brave", "searxng", "bing", "ddg", "yahoo"])
