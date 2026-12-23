"""Tests for the Tavily-parity search controls: topic, time_range, date windows.

These cover the validation surface, the *enforcement* of the window (which is the
part that actually matters — a filter that parses but does not filter is worse
than no filter), and the interaction with cache keys and curated hints.
"""

from __future__ import annotations

from datetime import date

import pytest

from weblens.errors import WebLensError
from weblens.search.options import SearchOptions, host_matches, parse_published_date

TODAY = date(2026, 11, 11)


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def test_defaults_are_general_and_unwindowed():
    o = SearchOptions.build(today=TODAY)
    assert o.topic == "general"
    assert o.explicit_window is False
    assert o.start is None and o.end is None


@pytest.mark.parametrize("topic", ["general", "news", "finance"])
def test_known_topics_accepted(topic):
    assert SearchOptions.build(topic=topic, today=TODAY).topic == topic


@pytest.mark.parametrize("topic", ["NEWS", "  news  "])
def test_topic_is_case_and_space_insensitive(topic):
    assert SearchOptions.build(topic=topic, today=TODAY).topic == "news"


@pytest.mark.parametrize("topic", ["bogus", "sports", "", "news finance"])
def test_unknown_topic_rejected(topic):
    if not topic.strip():
        # Empty means "not supplied", which is valid.
        assert SearchOptions.build(topic=topic, today=TODAY).topic == "general"
        return
    with pytest.raises(WebLensError) as exc:
        SearchOptions.build(topic=topic, today=TODAY)
    assert exc.value.code.value == "bad_input"


@pytest.mark.parametrize(
    "value,days",
    [("day", 1), ("d", 1), ("week", 7), ("w", 7), ("month", 30), ("m", 30), ("year", 365), ("y", 365)],
)
def test_time_range_aliases_map_to_expected_span(value, days):
    o = SearchOptions.build(time_range=value, today=TODAY)
    assert o.bucket in {"day", "week", "month", "year"}
    span = (o.end - o.start).days + 1
    assert span == days


@pytest.mark.parametrize("value", ["decade", "hour", "5", "week "])
def test_unknown_time_range_rejected(value):
    if value.strip() in {"day", "week", "month", "year", "d", "w", "m", "y"}:
        pytest.skip("that value is valid once stripped")
    with pytest.raises(WebLensError):
        SearchOptions.build(time_range=value, today=TODAY)


@pytest.mark.parametrize("bad", ["2026-13-01", "2026-02-30", "26-01-01", "not-a-date", "2026/01/01"])
def test_invalid_dates_rejected(bad):
    with pytest.raises(WebLensError) as exc:
        SearchOptions.build(start_date=bad, today=TODAY)
    assert exc.value.code.value == "bad_input"


def test_start_after_end_rejected():
    with pytest.raises(WebLensError, match="after end_date"):
        SearchOptions.build(start_date="2026-06-01", end_date="2026-01-01", today=TODAY)


def test_future_end_date_rejected():
    with pytest.raises(WebLensError, match="future"):
        SearchOptions.build(end_date="2099-01-01", today=TODAY)


def test_today_is_allowed_as_end_date():
    assert SearchOptions.build(end_date="2026-11-11", today=TODAY).end == TODAY


def test_explicit_dates_win_over_time_range_with_a_warning():
    o = SearchOptions.build(time_range="week", start_date="2026-01-01", end_date="2026-01-31", today=TODAY)
    assert o.start == date(2026, 1, 1)
    assert o.end == date(2026, 1, 31)
    assert o.bucket is None and o.freshness is None
    assert "time_range_ignored_in_favour_of_explicit_dates" in o.warnings


# --------------------------------------------------------------------------- #
# enforcement — the part that matters
# --------------------------------------------------------------------------- #
def test_no_window_admits_undated_documents():
    o = SearchOptions.build(today=TODAY)
    assert o.contains(None) is True
    assert o.contains(date(1999, 1, 1)) is True


def test_window_rejects_undated_documents():
    """An undated document must never pad a recency window."""
    o = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    assert o.explicit_window is True
    assert o.contains(None) is False


def test_window_bounds_are_inclusive():
    o = SearchOptions.build(start_date="2026-11-01", end_date="2026-11-11", today=TODAY)
    assert o.contains(date(2026, 11, 1)) is True  # lower bound inclusive
    assert o.contains(date(2026, 11, 11)) is True  # upper bound inclusive
    assert o.contains(date(2026, 10, 31)) is False
    assert o.contains(date(2026, 11, 12)) is False


def test_time_range_alone_enforces_a_window():
    o = SearchOptions.build(time_range="week", today=TODAY)
    assert o.explicit_window is True
    assert o.contains(date(2026, 11, 10)) is True
    assert o.contains(date(2026, 1, 1)) is False
    assert o.contains(None) is False


# --------------------------------------------------------------------------- #
# published-date parsing
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2024-11-05", date(2024, 11, 5)),
        ("2024-11-05T10:00:00Z", date(2024, 11, 5)),
        ("2024-11-05T10:00:00+05:30", date(2024, 11, 5)),
        ("Tue, 05 Nov 2024 10:00:00 GMT", date(2024, 11, 5)),
        ("Tue, 05 Nov 2024 10:00:00 +0000", date(2024, 11, 5)),
        ("Tue, 05 Nov 2024", date(2024, 11, 5)),
        ("2024/11/05", date(2024, 11, 5)),
        ("05 Nov 2024", date(2024, 11, 5)),
        ("Nov 05, 2024", date(2024, 11, 5)),
        ("2024-11", date(2024, 11, 1)),
        ("2024", date(2024, 1, 1)),
    ],
)
def test_parse_published_date_recognises_common_formats(raw, expected):
    assert parse_published_date(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "not a date", "yesterday", "??"])
def test_parse_published_date_returns_none_rather_than_guessing(raw):
    assert parse_published_date(raw) is None


def test_summary_is_json_safe():
    o = SearchOptions.build(topic="news", start_date="2026-01-01", end_date="2026-01-02", today=TODAY)
    s = o.summary()
    assert s == {
        "topic": "news",
        "time_range": None,
        "start_date": "2026-01-01",
        "end_date": "2026-01-02",
    }


# --------------------------------------------------------------------------- #
# host matching used by topic-aware ranking
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "host,expected",
    [
        ("reuters.com", True),
        ("www.reuters.com", True),
        ("edition.reuters.com", True),
        ("notreuters.com", False),
        ("reuters.com.evil.example", False),
        ("example.com", False),
        ("", False),
    ],
)
def test_host_matches_is_subdomain_aware_and_not_fooled_by_suffixes(host, expected):
    assert host_matches(host, ("reuters.com",)) is expected
