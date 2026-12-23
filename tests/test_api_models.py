"""Tests for Pydantic API models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from weblens.api_models import Citation, DiversityMetrics, Methodology, ResearchReport, SearchResponse, SearchResult


def test_search_result_requires_url():
    with pytest.raises(ValidationError):
        SearchResult(title="t", url="", snippet="s")


def test_search_response_roundtrip():
    r = SearchResponse(
        status="ok",
        query="q",
        n=1,
        results=[SearchResult(title="t", url="https://example.com", snippet="s")],
        elapsed_ms=10,
        tokens=20,
    )
    d = r.model_dump(by_alias=True)
    assert d["status"] == "ok"
    assert d["res"][0]["u"] == "https://example.com"


def test_citation_confidence_clamped():
    c = Citation(claim="c", url="https://example.com", fetched_at="2026-11-08T00:00:00Z", span=[0, 1], confidence=1.5)
    assert c.confidence == 1.0
    c2 = Citation(claim="c", url="https://example.com", fetched_at="2026-11-08T00:00:00Z", span=[0, 1], confidence=-0.1)
    assert c2.confidence == 0.0
    c3 = Citation(claim="c", url="https://example.com", fetched_at="2026-11-08T00:00:00Z", span=[0, 1], confidence=0.5)
    assert c3.confidence == 0.5


def test_diversity_metrics_clamps_ratio():
    m = DiversityMetrics(
        distinct_domains_count=2,
        distinct_domains=["a", "b"],
        primary_sources_count=1,
        secondary_sources_count=1,
        diversity_ratio=1.5,
    )
    assert m.diversity_ratio == 1.0
    m2 = DiversityMetrics(
        distinct_domains_count=2,
        distinct_domains=["a", "b"],
        primary_sources_count=1,
        secondary_sources_count=1,
        diversity_ratio=-0.5,
    )
    assert m2.diversity_ratio == 0.0


def test_research_report_serializable():
    r = ResearchReport(
        status="ok",
        objective="q",
        executive_summary="summary",
        key_findings=[
            Citation(claim="c", url="https://example.com", fetched_at="2026-11-08T00:00:00Z", span=[0, 1])
        ],
        contradictions=[],
        diversity_metrics={},
        unresolved_gaps=[],
        warnings=[],
        bibliography=[],
        methodology={"iterations": 1},
    )
    assert r.model_dump()["status"] == "ok"


def test_methodology_optional_fields():
    m = Methodology(subqueries_searched=["q"], pages_examined=1, elapsed_ms=10, tokens_returned=20)
    assert m.iterations is None
