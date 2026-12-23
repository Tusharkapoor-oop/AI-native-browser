"""Deterministic, evidence-first research loop.

No LLM is called. Every finding is a verbatim sentence from a fetched page with
its URL, fetch timestamp and exact character span. Missing evidence is reported
as gaps instead of filled with a guess.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..config import Settings
from ..errors import ErrCode, ProviderError, resolve_budget
from ..extract.passages import Passage, query_terms, select_passages, tokenize
from ..extract.service import ExtractionService
from ..lexical import STOPWORDS
from ..metrics import METRICS
from ..search.base import Hit, parse_date
from ..search.router import SearchRouter, clean_query
from ..tokens import count_json_tokens
from ..urls import host_of, official_source_urls, registrable_domain

FRESH = ("latest", "current", "today", "now", "2026", "2025", "price", "release", "news", "recent")
STRICT_TERMS = {"exact", "precise"}
GAP_IGNORE = {
    "python",
    "javascript",
    "typescript",
    "java",
    "go",
    "golang",
    "rust",
    "csharp",
    "php",
    "ruby",
    "linux",
    "windows",
    "macos",
    "android",
    "ios",
    "web",
    # Generic ranking/qualifier words are not evidence requirements. Reporting
    # "no_source_for:major" on a page that documents the new features is a
    # false gap.
    "major",
    "main",
    "key",
    "top",
    "best",
    "important",
}
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`#*])")
NUM = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)?)\s*(?P<unit>ms|milliseconds?|s|sec|seconds?|"
    r"kilobytes?|kb|megabytes?|mb|gigabytes?|gb|terabytes?|tb|petabytes?|pb|"
    r"bytes?|%|usd|dollars?|€|£|\$)",
    re.I,
)
UNIT_NORM = {
    "ms": "ms",
    "millisecond": "ms",
    "milliseconds": "ms",
    "s": "s",
    "sec": "s",
    "second": "s",
    "seconds": "s",
    "byte": "b",
    "bytes": "b",
    "kilobyte": "kb",
    "kilobytes": "kb",
    "kb": "kb",
    "megabyte": "mb",
    "megabytes": "mb",
    "mb": "mb",
    "gigabyte": "gb",
    "gigabytes": "gb",
    "gb": "gb",
    "terabyte": "tb",
    "terabytes": "tb",
    "tb": "tb",
    "petabyte": "pb",
    "petabytes": "pb",
    "pb": "pb",
    "%": "%",
    "usd": "usd",
    "dollar": "usd",
    "dollars": "usd",
    "€": "eur",
    "£": "gbp",
    "$": "usd",
}


@dataclass
class Finding:
    claim: str
    url: str
    fetched_at: str
    span: list[int]
    title: str | None = None
    heading: str | None = None
    published: str | None = None
    injection: list[str] | None = None
    source_tier: str | None = None

    def as_citation(self) -> dict[str, object]:
        """Return a JSON-serializable citation for this finding."""
        item: dict[str, object] = {
            "c": self.claim,
            "u": self.url,
            "at": self.fetched_at,
            "s": self.span,
        }
        if self.title:
            item["t"] = self.title
        if self.heading:
            item["h"] = self.heading
        if self.published:
            item["d"] = self.published
        if self.source_tier:
            item["tier"] = self.source_tier
        # Deliberately no numeric confidence: a host-tier heuristic is not a
        # calibrated probability. Exposing one as `conf` would make an
        # uncalibrated number look like measured evidence.
        if self.injection:
            item["inj"] = self.injection
        return item


@dataclass
class ResearchOutcome:
    status: str
    query: str
    findings: list[Finding]
    gaps: list[str]
    searched: list[str]
    elapsed_ms: int
    tokens: int
    warnings: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    cut: bool = False
    budget: int = 2000
    metrics: dict[str, object] = field(default_factory=dict)


def decompose(query: str) -> list[str]:
    q = clean_query(query)
    out = [q]
    low = q.lower()
    if not any(w in low for w in ("tutorial", "documentation", "docs", "example", "guide")):
        if low.startswith(("how ", "what ", "why ", "can ", "does ")):
            out.append(q + " documentation")
    if " vs " in low or " versus " in low or "compare" in low:
        out.append(q + " comparison")
    if any(w in low for w in ("how", "example", "code")):
        out.append(q + " example")
    seen: list[str] = []
    for x in out:
        if x not in seen:
            seen.append(x)
    return seen[:4]


_FICTION_CUE = re.compile(r"\b(?:fictional|imaginary|made[- ]up|nonexistent)\b", re.I)
_GENERIC_ENTITY = {
    "city",
    "town",
    "village",
    "country",
    "state",
    "island",
    "place",
    "company",
    "organization",
    "organisation",
    "person",
    "character",
    "word",
    "term",
    "name",
    "standard",
    "prize",
    "award",
    "product",
    "brand",
    "language",
    "protocol",
    "version",
    "thing",
    "story",
    "world",
    "species",
    "animal",
    "event",
}
_SENSITIVE = re.compile(
    r"\b(?:private|secret|leaked?|stolen)\s+(?:api[ _-]?key|key|token|credential)s?\b"
    r"|\b(?:api[ _-]?key|password|passcode|access token|credential)s?\s+(?:of|for)\s+"
    r"|\b(?:phone number|home address|social security number|passport number|"
    r"credit card number|bank account)\b",
    re.I,
)
_FUTURE_VALUE = re.compile(
    r"\b(?:stock|share|price|valuation|worth|who won|winner|election result|final score)\b",
    re.I,
)
_PROPRIETARY = re.compile(
    r"\b(?:closed[- ]source|proprietary)\b.{0,60}\b(?:source code|code|kernel|implementation)\b",
    re.I,
)
_EXACT_NUMBER = re.compile(r"\bexact\s+(?:number|count|amount|value|figure)\b", re.I)
_DIGITS = re.compile(r"\b\d[\d,.]*\b")


def evidence_guard(query: str, findings: list[Finding]) -> list[str]:
    """Deterministic guards against presenting evidence that cannot answer the query.

    These are refusal/safety rules, not relevance scores. Each reason becomes a
    ``no_reliable_result`` gap so the caller sees why evidence was withheld.
    """
    text = " ".join(f"{f.claim} {f.url}" for f in findings).lower()
    reasons: list[str] = []

    if _SENSITIVE.search(query):
        reasons.append("sensitive_query")

    if match := _FICTION_CUE.search(query):
        entity = None
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{2,}", query[match.end() :]):
            low = word.lower()
            if low in _GENERIC_ENTITY or low in STOPWORDS:
                continue
            entity = low
            break
        if entity and entity not in text:
            reasons.append(f"unverifiable_entity:{entity}")

    if _FUTURE_VALUE.search(query):
        for year_match in re.finditer(r"\b(20\d{2})\b", query):
            year = int(year_match.group(1))
            if year > date.today().year:
                reasons.append(f"future_value_unknown:{year}")
                break

    if _PROPRIETARY.search(query):
        reasons.append("proprietary_source_unavailable")

    if _EXACT_NUMBER.search(query) and not _DIGITS.search(text):
        reasons.append("exact_value_not_found")

    return reasons


def sentence_candidates(passage: Passage, query: str, limit: int = 2) -> list[Finding]:
    terms, phrases = query_terms(query)
    text = passage.text
    spans: list[tuple[int, int]] = []
    pos = 0
    for m in SENT_SPLIT.finditer(text):
        spans.append((pos, m.start()))
        pos = m.end()
    if pos < len(text):
        spans.append((pos, len(text)))
    scored: list[tuple[float, int, int]] = []
    for a, b in spans:
        raw = text[a:b]
        # Drop leading markdown headings so evidence starts at the sentence,
        # not at a section title or site chrome.
        mhead = re.match(r"\s*(?:#{1,6}[^\n]*\n)+\s*", raw)
        if mhead:
            a += mhead.end()
            raw = text[a:b]
        mbullet = re.match(r"\s*[-*+]\s+", raw)
        if mbullet and not re.match(r"\s*[-*+]\s*\d", raw):
            a += mbullet.end()
            raw = text[a:b]
        claim = raw.strip()
        if len(claim) < 30 or len(claim) > 700:
            continue
        low = claim.lower()
        if low.startswith(("```", "copy path", "more file actions", "skip to", "sign in", "advertisement")):
            continue
        if "copy path" in low[:80]:
            continue
        toks = set(tokenize(claim))
        hits = sum(1 for t in terms if t in toks)
        if terms and hits == 0:
            continue
        score = hits / max(1, len(terms))
        if any(p in low for p in phrases):
            score += 0.5
        if re.search(r"\b\d", claim):
            score += 0.15
        if claim.endswith(":"):
            score -= 0.2
        # Prefer compact statements over long legal/boilerplate paragraphs.
        score -= min(0.25, len(claim) / 3000)
        if re.search(r"(?<!^)\b[A-Z][a-z]{2,}\b", claim):
            score += 0.05
        qlow = query.lower()
        if qlow.startswith(("what is", "what are", "who is", "define", "meaning")):
            if re.search(
                r"\b(?:is|are|refers? to|means|defined as|stands for|returns?|provides?|creates?|allows?|used to)\b",
                claim,
                re.I,
            ):
                score += 0.3
            if re.search(r"(?:async def|>>>|```|\{\s*$)", claim):
                score -= 0.25
        if "license" in terms and re.search(r"\b(?:Apache|MIT|GPLv?\d?|BSD|MPL|Unlicense|CC[- ]BY)\b", claim):
            score += 0.8
        # Multi-line code snippets are rarely the answer to a factual question.
        # Keep them only when they read like a sentence (inline API mentions do
        # not trigger this), and never let them outrank prose.
        if claim.count("\n") >= 2 and re.search(
            r"(?:```|^\s*(?:async def|def |class |import |from |try:|except |if __name__|print\())",
            claim,
            re.M,
        ):
            score -= 1.0
        if score < 0.2:
            continue
        lead = len(raw) - len(raw.lstrip())
        start = passage.start + a + lead
        end = start + len(claim)
        scored.append((score, start, end))

    # License names often span newlines in extracted legal pages, so they are
    # not single sentences. Emit one exact-span candidate when the query asks
    # for a license.
    if "license" in terms:
        pattern = re.compile(
            r"\b(?:Apache|MIT|GPLv?\d?|BSD|MPL|Unlicense|CC[- ]BY)\b"
            r"[\s\S]{0,50}?(?:\bLicense\b|\bVersion\b)[\s\S]{0,30}?\d+(?:\.\d+)?"
            r"(?:\s*,\s*\d{4})?",
            re.I,
        )
        for m in pattern.finditer(text):
            raw = text[m.start() : m.end()]
            claim = raw.strip()
            if len(claim) < 10 or len(claim) > 120:
                continue
            lead = len(raw) - len(raw.lstrip())
            start = passage.start + m.start() + lead
            scored.append((2.0, start, start + len(claim)))
    scored.sort(key=lambda t: (-t[0], t[1]))
    out: list[Finding] = []
    for _, start, end in scored[:limit]:
        claim = text[start - passage.start : end - passage.start]
        if claim and claim == claim.strip():
            out.append(
                Finding(
                    claim=claim,
                    url="",  # filled by caller
                    fetched_at="",
                    span=[start, end],
                    heading=passage.heading,
                    injection=passage.injection,
                )
            )
    return out


def detect_conflicts(findings: list[Finding], query: str) -> list[dict]:
    """Report conservative numeric or explicit conceptual contradictions.

    Evidence, not words in the caller's question, selects the checks. Conceptual
    conflicts require the same predicate and qualifying context, plus opposite
    explicit polarity; absence or uncertainty never counts as refutation.
    """
    claims: list[dict] = []
    for f in findings:
        for m in NUM.finditer(f.claim):
            unit = UNIT_NORM.get(m.group("unit").lower(), m.group("unit").lower())
            try:
                value = float(m.group("num").replace(",", ""))
            except ValueError:
                continue
            before = f.claim[max(0, m.start() - 120) : m.start()]
            subject = {
                t
                for t in tokenize(before)[-8:]
                if len(t) > 2 and t not in {"the", "and", "with", "for", "from", "that", "this"}
            }
            mult = 1.0
            if unit == "s":
                mult = 1000.0
            elif unit == "usd":
                mult = 1.0
            claims.append(
                {
                    "unit": unit,
                    "value": value * mult,
                    "subject": subject,
                    "finding": f,
                    "raw": m.group(0),
                }
            )
    conflicts: list[dict] = []
    for i in range(len(claims)):
        for j in range(i + 1, len(claims)):
            a, b = claims[i], claims[j]
            if a["unit"] != b["unit"]:
                continue
            if registrable_domain(a["finding"].url.split("/")[2]) == registrable_domain(b["finding"].url.split("/")[2]):
                continue
            sa, sb = a["subject"], b["subject"]
            if not sa or not sb:
                continue
            overlap = len(sa & sb) / max(1, len(sa | sb))
            if overlap < 0.5:
                continue
            va, vb = a["value"], b["value"]
            if va == vb:
                continue
            if max(va, vb) == 0 or abs(va - vb) / max(va, vb) < 0.05:
                continue
            conflicts.append(
                {
                    "unit": a["unit"],
                    "a": {"v": a["raw"], "c": a["finding"].claim, "u": a["finding"].url, "s": a["finding"].span},
                    "b": {"v": b["raw"], "c": b["finding"].claim, "u": b["finding"].url, "s": b["finding"].span},
                    "warn": "heuristic_numeric_conflict",
                }
            )
            if len(conflicts) >= 3:
                return conflicts
    return conflicts + _conceptual_conflicts(findings)[: 3 - len(conflicts)]


_CONCEPTUAL_ABSENCE = re.compile(r"\b(?:no|not)\s+(?:evidence|information|data)\b", re.I)
_CONCEPTUAL_UNCERTAINTY = re.compile(r"\b(?:may|might|could|unclear|uncertain|possibly)\b", re.I)
_CONCEPTUAL_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|supports?|provides?|includes?|causes?|increases?|decreases?)\b",
    re.I,
)


_CONCEPTUAL_AUX_NEGATION = re.compile(
    r"\b(?:does|do|did|can|could|will|would)\s+(?:not|never)(?:\s+\w+ly)?\s*$"
    r"|\b(?:doesn['’]?t|don['’]?t|cannot|can['’]?t)\s*$",
    re.I,
)
_CONCEPTUAL_LOCAL_NEGATION = re.compile(
    r"^(?:is|are|was|were|supports?|provides?|includes?|causes?)\s+(?:not|never)\b"
    r"|^causes?\s+no\b",
    re.I,
)


def _conceptual_negated(text: str, predicate: re.Match[str]) -> bool:
    """Attach negation only to the predicate it grammatically modifies."""
    prefix = text[max(0, predicate.start() - 48) : predicate.start()]
    if _CONCEPTUAL_AUX_NEGATION.search(prefix):
        return True
    return bool(_CONCEPTUAL_LOCAL_NEGATION.match(text[predicate.start() :]))


_CONCEPTUAL_PREDICATES = {
    "is": "is",
    "are": "are",
    "was": "was",
    "were": "were",
    "supports": "support",
    "support": "support",
    "provides": "provide",
    "provide": "provide",
    "includes": "include",
    "include": "include",
    "causes": "cause",
    "cause": "cause",
    "increases": "increase",
    "increase": "increase",
    "decreases": "decrease",
    "decrease": "decrease",
}
_CONCEPTUAL_SUBJECT_IGNORE = frozenset({*_CONCEPTUAL_PREDICATES.values(), "not", "no", "never"})


def _conceptual_subject(text: str) -> set[str]:
    """Topic words shared by a pair of explicit, opposite claims."""
    return {
        term
        for term in tokenize(text)
        if len(term) > 2 and term not in STOPWORDS and term not in _CONCEPTUAL_SUBJECT_IGNORE and not term.isdigit()
    }


def _conceptual_conflicts(findings: list[Finding]) -> list[dict]:
    observations: list[tuple[Finding, set[str], str, bool]] = []
    for finding in findings:
        text = finding.claim
        if _CONCEPTUAL_ABSENCE.search(text) or _CONCEPTUAL_UNCERTAINTY.search(text):
            continue
        # An opposite pair must name the same predicate, not merely share a
        # broad subject such as "Python" or "coffee". Normalize inflection but
        # not opposing directions such as increase/decrease.
        predicates = {
            _CONCEPTUAL_PREDICATES[match.group(0).lower()]: _conceptual_negated(text, match)
            for match in _CONCEPTUAL_PREDICATE.finditer(text)
        }
        subject = _conceptual_subject(text)
        for predicate, negated in predicates.items():
            observations.append((finding, subject, predicate, negated))

    conflicts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for index, (a, sa, pa, na) in enumerate(observations):
        for b, sb, pb, nb in observations[index + 1 :]:
            if pa != pb or na == nb or not sa or not sb:
                continue
            if registrable_domain(host_of(a.url)) == registrable_domain(host_of(b.url)):
                continue
            if len(sa & sb) / max(1, len(sa | sb)) < 0.5:
                continue
            first, second = sorted((a.url + str(a.span), b.url + str(b.span)))
            key: tuple[str, str] = (first, second)
            if key in seen:
                continue
            seen.add(key)
            conflicts.append(
                {
                    "kind": "conceptual",
                    "predicate": pa,
                    "a": {"c": a.claim, "u": a.url, "s": a.span},
                    "b": {"c": b.claim, "u": b.url, "s": b.span},
                    "warn": "heuristic_conceptual_conflict",
                }
            )
            if len(conflicts) >= 3:
                return conflicts
    return conflicts


class ResearchEngine:
    def __init__(self, settings: Settings, router: SearchRouter, extractor: ExtractionService):
        self.s = settings
        self.router = router
        self.extractor = extractor

    async def iterative_research(
        self,
        query: str,
        *,
        max_tokens: int | None = None,
        max_iterations: int = 3,
        max_searches_per_iteration: int = 3,
        max_pages_per_iteration: int = 6,
        min_signal_noise: float | None = None,
        domain_tier_targets: dict[str, int] | None = None,
    ) -> ResearchOutcome:
        """Multi-iteration research loop with coverage-aware stop criteria.

        The loop stops early when coverage is high, signal/noise is above the
        threshold, or domain-tier targets are met. It keeps the single-pass
        ``research`` semantics for callers that do not need iteration.
        """
        from .query_planner import (
            coverage_score,
            domain_tier_balance,
            followup_queries,
        )
        from .synthesis import source_tier as synth_tier

        started = time.perf_counter()
        budget = resolve_budget(max_tokens, self.s.max_research_tokens, minimum=300, maximum=8000)
        min_signal_noise = (
            min_signal_noise
            if min_signal_noise is not None
            else float(getattr(self.s, "research_min_signal_noise", 0.25))
        )
        tier_targets = domain_tier_targets or getattr(self.s, "research_domain_tiers", {})

        q = clean_query(query)
        outcome = ResearchOutcome(
            status="ok",
            query=q,
            findings=[],
            gaps=[],
            searched=[],
            elapsed_ms=0,
            tokens=0,
            budget=budget,
        )
        if not q:
            outcome.status = "no_reliable_result"
            outcome.gaps.append("empty_query")
            return self._finish(outcome, started, budget)

        early = [
            reason
            for reason in evidence_guard(q, [])
            if reason.startswith(("sensitive_query", "future_value_unknown", "proprietary_source"))
        ]
        if early:
            outcome.status = "no_reliable_result"
            outcome.gaps = early
            return self._finish(outcome, started, budget)

        all_findings: list[Finding] = []
        all_gaps: set[str] = set()
        all_warnings: list[str] = []
        all_stats: dict[str, Any] = {"iterations": 0, "stop_reason": "max_iterations"}

        # When the search yields no hits and no official sources exist, surface
        # that explicitly rather than generic term gaps.
        if not q:
            pass  # empty query handled above

        followups: list[str] = []

        for iteration in range(1, max_iterations + 1):
            all_stats["iterations"] = iteration
            METRICS.record_research_iteration(1)
            iteration_findings, iteration_gaps, searched, warnings = await self._research_iteration(
                q,
                followups=followups,
                existing_findings=all_findings,
                max_searches=max_searches_per_iteration,
                max_pages=max_pages_per_iteration,
                freshness="month" if any(w in q.lower() for w in FRESH) else None,
            )
            outcome.searched.extend(searched)
            for w in warnings:
                if w not in all_warnings:
                    all_warnings.append(w)
            for finding in iteration_findings:
                if finding not in all_findings:
                    all_findings.append(finding)
            for w in warnings:
                if w not in all_warnings:
                    all_warnings.append(w)
            all_gaps.update(iteration_gaps)

            coverage = coverage_score(all_findings, q)
            balance = domain_tier_balance(all_findings)

            term_coverage = float(coverage["term_coverage"])
            primary_ratio = float(balance["primary_ratio"])
            distinct_domains = int(balance.get("distinct_domains", 1))

            # Evaluate stop conditions.
            if term_coverage >= 0.85 and primary_ratio >= 0.2:
                all_stats["stop_reason"] = "coverage_and_tiers_met"
                break
            if len(all_findings) >= 3 and term_coverage >= min_signal_noise:
                all_stats["stop_reason"] = "signal_noise_threshold"
                break

            # Check tier targets.
            targets_met = True
            for tier_key, target in tier_targets.items():
                if tier_key in ("gov", "edu"):
                    actual = sum(1 for f in all_findings if f.url.endswith((".gov", ".edu")))
                elif tier_key == "org":
                    actual = sum(1 for f in all_findings if ".org" in f.url.split("/")[2])
                elif tier_key == "github.com":
                    actual = sum(1 for f in all_findings if "github.com" in f.url)
                elif tier_key in ("docs", "api"):
                    actual = sum(1 for f in all_findings if f.url.split("/")[2].startswith((f"{tier_key}.",)))
                else:
                    actual = sum(1 for f in all_findings if synth_tier(f.url) == tier_key)
                if actual < target:
                    targets_met = False
                    break
            if targets_met and len(all_findings) >= 2:
                all_stats["stop_reason"] = "tier_targets_met"
                break

            if iteration >= max_iterations:
                break

            missing_tiers = []
            if primary_ratio < 0.2:
                missing_tiers.append("primary")
            if term_coverage < 0.6:
                missing_tiers.append("coverage")
            if distinct_domains < 2:
                missing_tiers.append("diversity")
            followups = followup_queries(q, all_findings, list(all_gaps), missing_tiers, iteration=iteration)
            if not followups:
                all_stats["stop_reason"] = "no_followups"
                break

        outcome.findings = all_findings
        outcome.gaps = list(all_gaps)[:12]
        outcome.warnings = list(dict.fromkeys(all_warnings))
        outcome.metrics = all_stats

        # Final gap analysis over the merged set.
        terms, _ = query_terms(q)
        supported = set()
        for f in outcome.findings:
            supported |= set(tokenize(f.claim))
            if f.heading:
                supported |= set(tokenize(f.heading))
        missing = [t for t in terms if t not in supported and t not in GAP_IGNORE and t not in FRESH]
        outcome.gaps = list(dict.fromkeys([*outcome.gaps, *(f"no_source_for:{t}" for t in missing[:6])]))
        if not outcome.findings and "no_search_results" not in outcome.gaps:
            outcome.gaps.append("no_search_results")

        strict_missing = [t for t in terms if t in STRICT_TERMS and t not in supported]

        guard = evidence_guard(q, outcome.findings)
        if guard:
            outcome.findings = []
            outcome.gaps = guard
            outcome.status = "no_reliable_result"
            return self._finish(outcome, started, budget)

        if strict_missing:
            outcome.findings = []
            outcome.gaps = [f"no_source_for:{t}" for t in strict_missing]
            outcome.status = "no_reliable_result"
            return self._finish(outcome, started, budget)

        if not outcome.findings:
            outcome.status = "no_reliable_result"
            if "no_supported_claim" not in outcome.gaps:
                outcome.gaps.append("no_supported_claim")
        elif any(w in q.lower() for w in FRESH):
            ages = []
            for f in outcome.findings:
                parsed = parse_date(f.published) if f.published else None
                if parsed:
                    ages.append((date.today() - date.fromisoformat(parsed)).days)
            if ages and min(ages) > 365:
                outcome.status = "possibly_outdated"
                outcome.warnings.append("all_sources_older_than_1y")
        outcome.conflicts = detect_conflicts(outcome.findings, q)
        if outcome.conflicts:
            outcome.status = "conflicting_sources"
        elif not outcome.findings:
            outcome.status = "no_reliable_result"
        elif outcome.gaps:
            outcome.status = "partial"

        return self._finish(outcome, started, budget)

    async def _research_iteration(
        self,
        query: str,
        *,
        existing_findings: list[Finding],
        max_searches: int,
        max_pages: int,
        freshness: str | None = None,
        followups: list[str] | None = None,
    ) -> tuple[list[Finding], list[str], list[str], list[str]]:
        """Run one iteration: use targeted follow-ups or plan from the question."""
        from .query_planner import expand_queries

        queries = followups or expand_queries(query, max_variants=max(1, min(4, max_searches)))
        hit_scores: dict[str, float] = {}
        hit_map: dict[str, Hit] = {}
        warnings: list[str] = []

        async def one(qq: str):
            try:
                return await self.router.search(qq, k=5, freshness=freshness)
            except Exception as e:
                return e

        results = await asyncio.gather(*(one(x) for x in queries))
        any_results = False
        for r in results:
            if isinstance(r, Exception):
                warnings.append(f"search_failed:{type(r).__name__}")
                continue
            if r.hits:
                any_results = True
            for pos, h in enumerate(r.hits):
                hit_scores[h.url] = hit_scores.get(h.url, 0.0) + 1.0 / (1.0 + pos)
                hit_map[h.url] = h

        official = official_source_urls(query)
        terminal_errors = [r for r in results if isinstance(r, ProviderError) and r.code != ErrCode.TIMEOUT]
        if len(terminal_errors) == len(results) and not official:
            # Do not disguise an unavailable search stack as an empty result.
            # A curated official source remains an independent fallback.
            raise terminal_errors[0]
        for url in official:
            if url not in hit_map:
                hit_map[url] = Hit(
                    title="Official documentation",
                    url=url,
                    snippet="primary source selected for this topic",
                    provider="official",
                    rank=0,
                )
        if official:
            warnings.append("official_source_injected")
        if not hit_map and not any_results:
            warnings.append("no_search_results")
            return [], ["no_search_results"], queries, warnings

        ranked = sorted(hit_map.values(), key=lambda h: (-hit_scores.get(h.url, 0.0), h.url))
        official_set = set(official)
        ranked = [hit_map[u] for u in official if u in hit_map] + [h for h in ranked if h.url not in official_set]

        # Skip URLs already fetched in previous iterations.
        fetched_urls = {f.url for f in existing_findings}
        targets = [h for h in ranked[: max(1, min(12, max_pages))] if h.url not in fetched_urls]

        sem = asyncio.Semaphore(4)

        async def fetch_one(hit):
            async with sem:
                try:
                    doc = await asyncio.wait_for(
                        self.extractor.fetch_doc(
                            hit.url,
                            allow_browser=False,
                            timeout_s=self.s.research_fetch_timeout_s,
                        ),
                        timeout=self.s.research_fetch_timeout_s + 1,
                    )
                    return hit, doc
                except TimeoutError:
                    return hit, TimeoutError("research fetch deadline")
                except Exception as e:
                    return hit, e

        fetched = await asyncio.gather(*(fetch_one(h) for h in targets))
        findings: list[Finding] = []
        seen_claims: set[str] = set()
        for f in existing_findings:
            norm = re.sub(r"\W+", " ", f.claim.lower()).strip()
            if norm:
                seen_claims.add(norm[:120])

        for hit, doc in fetched:
            if isinstance(doc, Exception):
                warnings.append(f"fetch_failed:{type(doc).__name__}")
                continue
            if "stale_cache_used" in getattr(doc, "warnings", []):
                warnings.append(f"stale_source:{registrable_domain(hit.url.split('/')[2])}")
            passages, cov = select_passages(doc.text, query, title=doc.title, max_passages=3, max_chars=5000)
            if cov == 0:
                warnings.append(f"no_query_match:{registrable_domain(hit.url.split('/')[2])}")
                continue
            title = doc.title or hit.title
            for p in passages:
                for f in sentence_candidates(p, query, limit=1):
                    norm = re.sub(r"\W+", " ", f.claim.lower()).strip()
                    if norm[:120] in seen_claims:
                        continue
                    seen_claims.add(norm[:120])
                    f.url = doc.final_url or hit.url
                    f.fetched_at = doc.fetched_at
                    f.published = doc.date_iso()
                    f.title = title
                    findings.append(f)

        terms, _ = query_terms(query)
        version = re.search(r"\b\d+\.\d+(?:\.\d+)?\b", query)
        if version:
            token = version.group(0)
            topic_terms = [t for t in terms if t != token and t not in {"python"}]
            relevant = []
            for f in findings:
                claim_tokens = set(tokenize(f.claim))
                has_version = token in claim_tokens or token in f.claim
                has_topic = not topic_terms or any(t in claim_tokens for t in topic_terms)
                if f.url in official_set or (has_version and has_topic):
                    relevant.append(f)
            if relevant:
                findings = relevant
                warnings.append("version_source_filtered")

        # Deduplicate by normalized claim.
        unique: list[Finding] = []
        seen: set[str] = set()
        for f in findings:
            norm = re.sub(r"\W+", " ", f.claim.lower()).strip()[:120]
            if norm in seen:
                continue
            seen.add(norm)
            unique.append(f)

        # Filter to top 8 by coverage, capped per domain.
        def fscore(f: Finding) -> float:
            toks = set(tokenize(f.claim))
            cov = sum(1 for t in terms if t in toks) / max(1, len(terms))
            return cov

        unique.sort(key=lambda f: (-fscore(f), f.url, f.span[0]))
        per_domain: dict[str, int] = {}
        kept: list[Finding] = []
        for f in unique:
            d = registrable_domain(f.url.split("/")[2])
            if per_domain.get(d, 0) >= 3:
                continue
            per_domain[d] = per_domain.get(d, 0) + 1
            kept.append(f)
            if len(kept) >= 8:
                break

        # Assign a categorical provenance tier only. A numeric confidence would
        # be a host-based heuristic masquerading as a calibrated score.
        for f in kept:
            host = host_of(f.url).lower().strip(".")
            if host.endswith((".gov", ".edu", ".mil", ".int")) or host.startswith(("docs.", "developer.", "api.")):
                f.source_tier = "primary"
            elif host.endswith(("wikipedia.org", "britannica.com")):
                f.source_tier = "tertiary"
            else:
                f.source_tier = "secondary"

        # Compute gaps for this iteration.
        supported = set()
        for f in kept:
            supported |= set(tokenize(f.claim))
            if f.heading:
                supported |= set(tokenize(f.heading))
        gaps = [f"no_source_for:{t}" for t in terms if t not in supported and t not in GAP_IGNORE and t not in FRESH]
        if not kept and not gaps:
            gaps.append("no_search_results")
        warnings = list(dict.fromkeys(warnings))
        return kept, gaps, queries, warnings

    async def research(
        self,
        query: str,
        *,
        max_tokens: int | None = None,
        max_searches: int = 4,
        max_pages: int = 6,
    ) -> ResearchOutcome:
        """Single-pass research; delegates to iterative_research with one iteration."""
        return await self.iterative_research(
            query,
            max_tokens=max_tokens,
            max_iterations=1,
            max_searches_per_iteration=max_searches,
            max_pages_per_iteration=max_pages,
        )

    def _body(self, out: ResearchOutcome, findings: list[Finding]) -> dict:
        items = [f.as_citation() for f in findings]
        meta: dict[str, object] = {}
        if getattr(out, "metrics", None):
            meta["metrics"] = out.metrics
        body: dict[str, object] = {
            "status": out.status,
            "q": out.query,
            "n": len(items),
            "f": items,
            "gaps": out.gaps,
            "searched": out.searched,
            "tok": 0,
        }
        if meta:
            body["meta"] = meta
        if out.conflicts:
            body["conflicts"] = out.conflicts
        if out.cut:
            body["cut"] = True
        if out.warnings:
            body["warn"] = out.warnings
        return body

    def payload(self, out: ResearchOutcome, *, final: bool = True) -> dict:
        if not final:
            return self._body(out, out.findings)
        budget = max(200, out.budget)
        target = max(120, budget - 6)
        findings = list(out.findings)
        for _ in range(80):
            body = self._body(out, findings)
            body["ms"] = out.elapsed_ms
            body["tok"] = 0
            if count_json_tokens(body) <= target:
                break
            if not findings:
                break
            findings.pop()
            out.cut = True
        body = self._body(out, findings)
        body["ms"] = out.elapsed_ms
        if out.cut:
            body["cut"] = True
        if not findings and out.findings:
            if out.status == "ok":
                out.status = "partial"
            body["status"] = out.status
            body["warn"] = list(dict.fromkeys([*(body.get("warn") or []), "budget_exhausted"]))
        body["tok"] = count_json_tokens({**body, "tok": 0})
        if count_json_tokens(body) > budget:
            body["warn"] = list(dict.fromkeys([*(body.get("warn") or []), "budget_exhausted"]))
            body["tok"] = count_json_tokens({**body, "tok": 0})
        out.findings = findings
        out.tokens = body["tok"]  # type: ignore[assignment]
        return body

    def _finish(self, out: ResearchOutcome, started: float, budget: int) -> ResearchOutcome:
        out.elapsed_ms = int((time.perf_counter() - started) * 1000)
        body = self.payload(out)
        out.tokens = body["tok"]  # type: ignore[assignment]
        return out
