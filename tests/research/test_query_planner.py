"""Tests for the deterministic research query planner."""

from __future__ import annotations

from weblens.research.engine import Finding
from weblens.research.query_planner import (
    coverage_score,
    domain_tier_balance,
    expand_queries,
    followup_queries,
)


def _finding(claim: str, url: str = "https://example.com/x") -> Finding:
    return Finding(claim=claim, url=url, fetched_at="2026-11-08T00:00:00Z", span=[0, len(claim)])


def test_expand_queries_includes_clean_recall_and_variants():
    qs = expand_queries("What industry does Siemens primarily operate in?")
    assert qs
    assert any("Siemens" in q for q in qs)
    assert any("industry" in q.lower() for q in qs)


def test_expand_queries_bounded():
    qs = expand_queries("Python asyncio timeout", max_variants=2)
    assert len(qs) <= 2


def test_followup_queries_use_gaps_and_tiers():
    findings = [_finding("asyncio.timeout cancels tasks.")]
    gaps = ["no_source_for:cancel"]
    followups = followup_queries("Does asyncio.timeout cancel tasks?", findings, gaps, ["primary"])
    assert followups
    assert all(len(q) < 200 for q in followups)


def test_coverage_score_reports_term_coverage():
    findings = [
        _finding("asyncio is a library for concurrent code."),
        _finding("asyncio.timeout cancels tasks when deadlines expire."),
    ]
    score = coverage_score(findings, "asyncio timeout deadline")
    assert score["term_coverage"] >= 0.6
    assert "asyncio" in score["terms_covered"]
    assert "deadline" in score["terms_covered"] or "deadline" in score["terms_missing"]


def test_domain_tier_balance_counts_primary():
    findings = [
        _finding("docs.", "https://docs.python.org/3/library/asyncio"),
        _finding("blog", "https://blog.example.com/asyncio"),
    ]
    balance = domain_tier_balance(findings)
    assert balance["tier_counts"]["primary"] == 1
    assert balance["distinct_domains"] == 2
