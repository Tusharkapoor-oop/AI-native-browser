"""Tests for the dependency-free metrics collector."""

from __future__ import annotations

from weblens.metrics import MetricsCollector


def test_metrics_disabled_returns_empty_dict():
    m = MetricsCollector(enabled=False)
    m.record_provider_timing("tavily", 123.0)
    assert m.as_dict() == {"enabled": False}


def test_metrics_records_provider_timing():
    m = MetricsCollector(enabled=True)
    m.record_provider_timing("tavily", 50.0)
    m.record_provider_timing("tavily", 150.0)
    data = m.as_dict()
    assert data["enabled"] is True
    assert data["providers"]["tavily"]["duration_ms"]["count"] == 2
    assert data["providers"]["tavily"]["duration_ms"]["sum"] == 200.0


def test_metrics_records_failures():
    m = MetricsCollector(enabled=True)
    m.record_provider_timing("tavily", 50.0, status="timeout")
    data = m.as_dict()
    assert data["providers"]["tavily"]["failures"] == 1


def test_metrics_prometheus_output_contains_histogram():
    m = MetricsCollector(enabled=True)
    m.record_provider_timing("tavily", 45.0)
    text = m.prometheus()
    assert "weblens_provider_request_duration_ms_bucket" in text
    assert "weblens_provider_request_duration_ms_count" in text
    assert "weblens_provider_request_duration_ms_sum" in text


def test_metrics_research_counters():
    m = MetricsCollector(enabled=True)
    m.record_research_iteration(2)
    m.record_research_search(3)
    data = m.as_dict()
    assert data["research"]["iterations"] == 2
    assert data["research"]["searches"] == 3


def test_metrics_records_tool_timing_and_errors():
    m = MetricsCollector(enabled=True)
    m.record_tool_timing("web_search", 120.0)
    m.record_tool_timing("web_search", 80.0, status="error")
    data = m.as_dict()
    assert data["tools"]["calls"] == 2
    tool = data["tools"]["by_tool"]["web_search"]
    assert tool["duration_ms"]["count"] == 2
    assert tool["duration_ms"]["sum"] == 200.0
    assert tool["errors"] == 1


def test_metrics_records_cancellation_separately_from_errors():
    m = MetricsCollector(enabled=True)
    m.record_tool_timing("web_search", 15.0, status="cancelled")
    tool = m.as_dict()["tools"]["by_tool"]["web_search"]
    assert tool["cancelled"] == 1
    assert tool["errors"] == 0
    assert 'weblens_tool_cancelled_total{tool="web_search"} 1' in m.prometheus()


def test_metrics_prometheus_includes_tool_series():
    m = MetricsCollector(enabled=True)
    m.record_tool_timing("extract_url", 25.0)
    m.record_tool_timing("extract_url", 5.0, status="error")
    text = m.prometheus()
    assert 'weblens_tool_call_duration_ms_bucket{le="10.0",tool="extract_url"}' in text
    assert "weblens_tool_calls_total 2" in text
    assert 'weblens_tool_errors_total{tool="extract_url"} 1' in text
    assert "_total_total" not in text
