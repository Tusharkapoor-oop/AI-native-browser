"""Advanced Deep Research Application.

Autonomous iterative research loop providing:
1. Multi-hop query planning and decomposition.
2. Evidence retrieval with claim-level citations to verbatim source spans.
3. Contradiction and conflict detection across independent domains.
4. Source diversity metrics (primary vs. secondary, distinct domains).
5. Grounded abstention when evidence is insufficient or contradictory.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from ..metrics import METRICS
from ..research.query_planner import coverage_score, domain_tier_balance
from ..research.synthesis import source_tier as synth_source_tier
from ..service import WebLens
from ..urls import registrable_domain

PRIMARY_TLDS = {".gov", ".edu", ".mil"}
PRIMARY_INDICATORS = {"docs.", "documentation.", "github.com", "developer.", "api.", "rfc-editor.org"}


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().strip(".")
    except ValueError:
        return ""


class AdvancedDeepResearch:
    """Multi-hop deep research engine with claim-level evidence spans and diversity analysis."""

    def __init__(self, service: WebLens):
        self.service = service

    async def execute_research(
        self,
        question: str,
        *,
        max_tokens: int = 4000,
        max_searches: int = 4,
        max_pages: int = 6,
        iterations: int | None = None,
    ) -> dict[str, Any]:
        """Execute autonomous research workflow and emit structured evidence dossier."""
        t0 = time.perf_counter()

        # Execute iterative deterministic research engine
        research_outcome = await self.service.research.iterative_research(
            question,
            max_tokens=max_tokens,
            max_iterations=max(1, min(12, iterations or self.service.s.research_max_iterations)),
            max_searches_per_iteration=max_searches,
            max_pages_per_iteration=max_pages,
        )

        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        # Compute source diversity metrics
        domains: set[str] = set()
        tier_counts: dict[str, int] = {"primary": 0, "secondary": 0, "tertiary": 0, "social": 0, "unknown": 0}

        for f in research_outcome.findings:
            dom = registrable_domain(f.url)
            domains.add(dom)
            tier = synth_source_tier(f.url)
            tier_counts[tier] = tier_counts.get(tier, 0) + 1

        total_sources = len(research_outcome.findings)
        diversity_ratio = round(len(domains) / max(1, total_sources), 3)

        # Synthesize executive summary from top verified findings
        summary_sentences = [f.claim for f in research_outcome.findings[:3]]
        executive_summary = " ".join(summary_sentences) if summary_sentences else "No reliable evidence discovered."

        # Compile bibliography
        bibliography = [
            {
                "domain": dom,
                "sample_url": next(f.url for f in research_outcome.findings if registrable_domain(f.url) == dom),
            }
            for dom in sorted(domains)
        ]

        methodology = {
            "subqueries_searched": list(dict.fromkeys(research_outcome.searched)),
            "pages_examined": len(research_outcome.findings),
            "elapsed_ms": elapsed_ms,
            "tokens_returned": research_outcome.tokens,
            "iterations": research_outcome.metrics.get("iterations"),
            "stop_reason": research_outcome.metrics.get("stop_reason"),
        }

        coverage = coverage_score(research_outcome.findings, question)
        divergence = domain_tier_balance(research_outcome.findings)

        key_findings = [
            {
                "claim": f.claim,
                "url": f.url,
                "fetched_at": f.fetched_at,
                "span": f.span,
                "heading": f.heading,
                "published": f.published,
                "title": f.title,
                "tier": f.source_tier,
            }
            for f in research_outcome.findings
        ]

        return {
            "status": research_outcome.status,
            "objective": question,
            "executive_summary": executive_summary,
            "methodology": methodology,
            "key_findings": key_findings,
            "contradictions": research_outcome.conflicts,
            "diversity_metrics": {
                "distinct_domains_count": len(domains),
                "distinct_domains": sorted(domains),
                "primary_sources_count": tier_counts.get("primary", 0),
                "secondary_sources_count": tier_counts.get("secondary", 0),
                "tertiary_sources_count": tier_counts.get("tertiary", 0),
                "diversity_ratio": diversity_ratio,
                "tier_counts": tier_counts,
                "coverage": coverage,
                "divergence": divergence,
            },
            "unresolved_gaps": research_outcome.gaps,
            "warnings": research_outcome.warnings,
            "bibliography": bibliography,
            "metrics": METRICS.as_dict(),
        }


# Export alias for compatibility
DeepResearchAgent = AdvancedDeepResearch
