"""Query planning helpers for iterative research.

The planner produces query variants, follow-up questions, and coverage scoring
without calling an LLM. All rules are deterministic so the research loop stays
testable and reproducible.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TypedDict
from urllib.parse import urlsplit

from ..lexical import STOPWORDS, query_terms
from ..search.router import clean_query, recall_query
from .engine import Finding


class CoverageMetrics(TypedDict):
    term_coverage: float
    terms_total: int
    terms_covered: list[str]
    terms_missing: list[str]
    phrase_hits: int
    phrases_total: int


class DomainTierMetrics(TypedDict):
    tier_counts: dict[str, int]
    tier_ratios: dict[str, float]
    domain_counts: dict[str, int]
    distinct_domains: int
    primary_ratio: float


def expand_queries(query: str, max_variants: int = 4) -> list[str]:
    """Create a small set of query variants from the original question.

    Variants include:
    * the cleaned query,
    * a compact entity-first recall query,
    * the query with a documentation/examples qualifier for technical questions,
    * a "news" qualifier for time-sensitive questions.
    """
    seen: list[str] = []
    base = clean_query(query)
    if base:
        seen.append(base)
    recall = recall_query(query)
    if recall and recall.lower() != base.lower() and recall not in seen:
        seen.append(recall)
    low = base.lower()
    if any(t in low for t in ("how", "what", "why", "can", "does", "is")):
        doc = base + " documentation"
        if doc not in seen:
            seen.append(doc)
    if any(t in low for t in ("latest", "recent", "news", "announced", "released", "2025", "2026")):
        news = base + " news"
        if news not in seen:
            seen.append(news)
    if " vs " in low or " versus " in low or "compare" in low or "comparison" in low:
        comp = base + " comparison"
        if comp not in seen:
            seen.append(comp)
    return seen[: max(1, max_variants)]


def followup_queries(
    query: str,
    findings: list[Finding],
    gaps: list[str],
    missing_tiers: list[str] | None = None,
    iteration: int = 1,
    max_queries: int = 3,
) -> list[str]:
    """Generate targeted follow-up queries for the next research iteration.

    The planner uses the original query terms, reported gaps, and requested tier
    targets. It avoids generic words and never invents new claims.
    """
    if iteration <= 0:
        iteration = 1
    base_terms, _ = query_terms(clean_query(query))
    base_terms = [t for t in base_terms if t not in STOPWORDS and len(t) > 2]

    # Extract "no_source_for:X" gaps.
    missing = []
    for g in gaps:
        m = re.match(r"no_source_for:(.+)", g)
        if m:
            missing.append(m.group(1))

    # Extract entity names from findings to avoid repetitive re-querying.
    seen_subjects: set[str] = set()
    finding_terms: Counter[str] = Counter()
    for f in findings:
        toks, _ = query_terms(f.claim)
        for t in toks:
            if len(t) > 2 and t not in STOPWORDS:
                finding_terms[t] += 1
        try:
            host = (urlsplit(f.url).hostname or "").lower().strip(".")
        except ValueError:
            host = ""
        if host:
            seen_subjects.add(host)

    followups: list[str] = []

    # If we are short on primary sources, add a site-constrained variant.
    tiers = set(missing_tiers or [])
    if "primary" in tiers or "gov" in tiers or "edu" in tiers:
        for t in base_terms:
            if not t:
                continue
            variants = [f"{t} site:gov OR site:edu", f"{t} official documentation"]
            for v in variants:
                if v not in followups and len(followups) < max_queries:
                    followups.append(v)

    # If we are short on news coverage, add a news qualifier.
    if "news" in tiers:
        for t in base_terms[:3]:
            v = f"{t} news"
            if v not in followups and len(followups) < max_queries:
                followups.append(v)

    # Fill unmet terms from gaps.
    for term in missing:
        if term in finding_terms:
            continue
        # Build a query that includes the missing term and top base terms.
        parts = " ".join(base_terms[:2] + [term])
        v = f"{parts}"
        if v not in followups and len(followups) < max_queries:
            followups.append(v)

    # Add a recall-style compact variant if we still have budget.
    recall = recall_query(query)
    if recall and recall not in followups and len(followups) < max_queries:
        followups.append(recall)

    return followups[:max_queries]


def coverage_score(findings: list[Finding], query: str) -> CoverageMetrics:
    """Compute coverage of query terms across the collected findings."""
    terms, phrases = query_terms(clean_query(query))
    terms = [t for t in terms if t not in STOPWORDS and len(t) > 1]
    covered: set[str] = set()
    for f in findings:
        ftoks = set(query_terms(f.claim)[0])
        covered |= set(t for t in terms if t in ftoks)
        if f.heading:
            htoks = set(query_terms(f.heading)[0])
            covered |= set(t for t in terms if t in htoks)
    missing = [t for t in terms if t not in covered]
    ratio = len(covered) / len(terms) if terms else 1.0
    phrase_hits = sum(1 for p in phrases if any(p.lower() in f.claim.lower() for f in findings))
    return {
        "term_coverage": round(ratio, 3),
        "terms_total": len(terms),
        "terms_covered": sorted(covered),
        "terms_missing": sorted(missing)[:8],
        "phrase_hits": phrase_hits,
        "phrases_total": len(phrases),
    }


def domain_tier_balance(findings: list[Finding]) -> DomainTierMetrics:
    """Return tier and domain diversity metrics for the current findings."""
    from ..urls import registrable_domain

    tiers: Counter[str] = Counter()
    domains: Counter[str] = Counter()
    for f in findings:
        try:
            host = (urlsplit(f.url).hostname or "").lower().strip(".")
        except ValueError:
            host = ""
        domain = registrable_domain(host) if host else "unknown"
        domains[domain] += 1
        if host.endswith((".gov", ".edu", ".mil", ".int")) or host.startswith(("docs.", "developer.", "api.")):
            tiers["primary"] += 1
        elif host.endswith(("wikipedia.org", "britannica.com", "stackoverflow.com", "stackexchange.com")):
            tiers["secondary"] += 1
        else:
            tiers["other"] += 1

    total = sum(tiers.values()) or 1
    return {
        "tier_counts": dict(tiers),
        "tier_ratios": {tier: round(count / total, 3) for tier, count in tiers.items()},
        "domain_counts": dict(domains.most_common(10)),
        "distinct_domains": len(domains),
        "primary_ratio": round(tiers.get("primary", 0) / total, 3),
    }
